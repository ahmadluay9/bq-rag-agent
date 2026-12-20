"""BigQuery Hybrid RAG (SEARCH + VECTOR_SEARCH + RRF) with strict metadata filtering."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.cloud import bigquery
from google.genai import types

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_MAX_BYTES_BILLED = 200 * 1024 * 1024  # 200 MB cost guard per query
DEFAULT_RRF_K = 60

RETRY_HTTP_OPTIONS = types.HttpOptions(
    retry_options=types.HttpRetryOptions(
        attempts=5,
        initial_delay=1.0,
        max_delay=16.0,
        exp_base=2.0,
        jitter=0.5,
        http_status_codes=[429, 500, 503, 504],
    )
)


@dataclass(frozen=True)
class RetrievalConfig:
    project_id: str
    location: str
    embedding_location: str
    dataset: str
    bq_location: str
    table_chunks: str
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    max_bytes_billed: int = DEFAULT_MAX_BYTES_BILLED

    @property
    def full_table_id(self) -> str:
        return f"{self.project_id}.{self.dataset}.{self.table_chunks}"

    @classmethod
    def from_env(cls) -> RetrievalConfig:
        project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        location = os.getenv("GOOGLE_CLOUD_LOCATION", "global").strip() or "global"
        embedding_location = os.getenv("EMBEDDING_LOCATION", "us-central1").strip() or "us-central1"
        dataset = os.getenv("BIGQUERY_DATASET", "kemenkum_sop_rag").strip()
        bq_location = os.getenv("BIGQUERY_LOCATION", "asia-southeast2").strip()
        table = os.getenv("BIGQUERY_TABLE_CHUNKS", "sop_chunks").strip()
        embedding_model = (
            os.getenv("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL).strip()
            or DEFAULT_EMBEDDING_MODEL
        )
        if not project:
            raise ValueError("GOOGLE_CLOUD_PROJECT belum diatur di environment/.env.")
        return cls(
            project_id=project,
            location=location,
            embedding_location=embedding_location,
            dataset=dataset,
            bq_location=bq_location,
            table_chunks=table,
            embedding_model=embedding_model,
        )


def normalize_filter_value(value: str | None, strip_prefixes: tuple[str, ...] = ()) -> str | None:
    """Normalize optional metadata filter strings safely."""
    if value is None:
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    for prefix in strip_prefixes:
        if lower.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            lower = cleaned.lower()
    return cleaned or None


def compute_rrf_scores(
    lexical_rows: list[dict[str, Any]],
    vector_rows: list[dict[str, Any]],
    rrf_k: int = DEFAULT_RRF_K,
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """Fuse lexical and vector ranked lists using Reciprocal Rank Fusion (RRF)."""
    merged: dict[tuple[str, int], dict[str, Any]] = {}

    for rank, row in enumerate(lexical_rows, start=1):
        key = (str(row["dokumen_id"]), int(row["chunk_index"]))
        entry = merged.setdefault(key, {**row, "lex_rank": None, "vec_rank": None, "distance": None, "rrf_score": 0.0})
        entry["lex_rank"] = rank
        entry["rrf_score"] += 1.0 / (rrf_k + rank)

    for rank, row in enumerate(vector_rows, start=1):
        key = (str(row["dokumen_id"]), int(row["chunk_index"]))
        entry = merged.setdefault(key, {**row, "lex_rank": None, "vec_rank": None, "distance": None, "rrf_score": 0.0})
        entry["vec_rank"] = rank
        entry["distance"] = row.get("distance")
        entry["rrf_score"] += 1.0 / (rrf_k + rank)

    ranked = sorted(
        merged.values(),
        key=lambda r: (-float(r["rrf_score"]), int(r.get("chunk_index", 0))),
    )
    return ranked[: max(1, top_k)]


_genai_client: genai.Client | None = None
_bq_client: bigquery.Client | None = None


def _get_genai_client(config: RetrievalConfig) -> genai.Client:
    global _genai_client
    if _genai_client is None:
        api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if api_key and os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() not in ("true", "1"):
            _genai_client = genai.Client(api_key=api_key, http_options=RETRY_HTTP_OPTIONS)
        else:
            _genai_client = genai.Client(
                vertexai=True,
                project=config.project_id,
                location=config.embedding_location,
                http_options=RETRY_HTTP_OPTIONS,
            )
    return _genai_client


def _get_bq_client(config: RetrievalConfig) -> bigquery.Client:
    global _bq_client
    if _bq_client is None:
        _bq_client = bigquery.Client(project=config.project_id, location=config.bq_location)
    return _bq_client


def embed_query(query: str, config: RetrievalConfig | None = None) -> list[float]:
    """Generate a single query embedding using gemini-embedding-001 with retry_options."""
    cfg = config or RetrievalConfig.from_env()
    client = _get_genai_client(cfg)
    response = client.models.embed_content(
        model=cfg.embedding_model,
        contents=[query],
        config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY"),
    )
    if not response.embeddings or not response.embeddings[0].values:
        raise RuntimeError("Respons embedding kosong dari gemini-embedding-001.")
    return list(response.embeddings[0].values)


def _base_where_clause() -> str:
    return """
      (@status IS NULL OR LOWER(COALESCE(status, '')) = LOWER(@status))
      AND (@kanwil IS NULL OR CONTAINS_SUBSTR(LOWER(kanwil), LOWER(@kanwil)))
      AND (@unit_kerja IS NULL OR CONTAINS_SUBSTR(LOWER(unit_kerja), LOWER(@unit_kerja)))
    """


def search_sop(
    query: str,
    kanwil: str | None = None,
    unit_kerja: str | None = None,
    status: str | None = "Berlaku",
    top_k: int = 5,
    config: RetrievalConfig | None = None,
    bq_client: bigquery.Client | None = None,
    query_embedding: list[float] | None = None,
) -> dict[str, Any]:
    """Run parameterized Hybrid Search (BigQuery SEARCH + VECTOR_SEARCH + RRF)."""
    clean_query = (query or "").strip()
    if not clean_query:
        return {"results": [], "total": 0, "error": "Query pencarian tidak boleh kosong."}

    cfg = config or RetrievalConfig.from_env()
    client = bq_client or _get_bq_client(cfg)

    norm_kanwil = normalize_filter_value(kanwil, strip_prefixes=("kanwil ", "kantor wilayah "))
    norm_unit = normalize_filter_value(unit_kerja)
    norm_status = normalize_filter_value(status)
    safe_top_k = max(1, min(int(top_k), 20))
    candidate_k = max(15, safe_top_k * 4)

    common_params = [
        bigquery.ScalarQueryParameter("status", "STRING", norm_status),
        bigquery.ScalarQueryParameter("kanwil", "STRING", norm_kanwil),
        bigquery.ScalarQueryParameter("unit_kerja", "STRING", norm_unit),
    ]

    select_cols = """
      dokumen_id, nomor_sop, judul_sop, kanwil, unit_kerja, jenis_layanan,
      status, versi, tanggal_efektif, nama_pengesah, jabatan_pengesah,
      source_url, pdf_url, chunk_index, section_heading, content
    """

    # 1. Lexical search via BigQuery SEARCH
    lexical_sql = f"""
    SELECT {select_cols}
    FROM `{cfg.full_table_id}`
    WHERE {_base_where_clause()}
      AND SEARCH((judul_sop, nomor_sop, content, section_heading), @query)
    ORDER BY chunk_index ASC
    LIMIT @candidate_k
    """
    lexical_params = common_params + [
        bigquery.ScalarQueryParameter("query", "STRING", clean_query),
        bigquery.ScalarQueryParameter("candidate_k", "INT64", candidate_k),
    ]
    lexical_rows: list[dict[str, Any]] = []
    try:
        lex_job = client.query(
            lexical_sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=lexical_params,
                maximum_bytes_billed=cfg.max_bytes_billed,
            ),
            location=cfg.bq_location,
        )
        lexical_rows = [dict(row.items()) for row in lex_job.result()]
    except Exception as exc:
        logger.warning("Lexical SEARCH gagal, fallback dilewati: %s", exc)

    # 2. Semantic vector search via BigQuery VECTOR_SEARCH (brute-force fallback for small tables)
    vector_rows: list[dict[str, Any]] = []
    try:
        q_emb = query_embedding if query_embedding is not None else embed_query(clean_query, cfg)
        vector_sql = f"""
        SELECT
          base.dokumen_id, base.nomor_sop, base.judul_sop, base.kanwil, base.unit_kerja,
          base.jenis_layanan, base.status, base.versi, base.tanggal_efektif,
          base.nama_pengesah, base.jabatan_pengesah, base.source_url, base.pdf_url,
          base.chunk_index, base.section_heading, base.content,
          distance
        FROM VECTOR_SEARCH(
          (
            SELECT {select_cols}, embedding
            FROM `{cfg.full_table_id}`
            WHERE {_base_where_clause()}
              AND ARRAY_LENGTH(embedding) > 0
          ),
          'embedding',
          (SELECT @query_embedding AS embedding),
          top_k => @candidate_k,
          distance_type => 'COSINE',
          options => '{{"use_brute_force": true}}'
        )
        ORDER BY distance ASC
        """
        vector_params = common_params + [
            bigquery.ArrayQueryParameter("query_embedding", "FLOAT64", q_emb),
            bigquery.ScalarQueryParameter("candidate_k", "INT64", candidate_k),
        ]
        vec_job = client.query(
            vector_sql,
            job_config=bigquery.QueryJobConfig(
                query_parameters=vector_params,
                maximum_bytes_billed=cfg.max_bytes_billed,
            ),
            location=cfg.bq_location,
        )
        vector_rows = [dict(row.items()) for row in vec_job.result()]
    except Exception as exc:
        logger.warning("VECTOR_SEARCH gagal: %s", exc)

    fused = compute_rrf_scores(lexical_rows, vector_rows, rrf_k=DEFAULT_RRF_K, top_k=safe_top_k)

    # Round float scores for cleaner LLM context
    for item in fused:
        item["rrf_score"] = round(float(item["rrf_score"]), 6)
        if item.get("distance") is not None:
            item["distance"] = round(float(item["distance"]), 6)

    return {
        "filters_applied": {
            "kanwil": norm_kanwil,
            "unit_kerja": norm_unit,
            "status": norm_status,
        },
        "total": len(fused),
        "lexical_count": len(lexical_rows),
        "vector_count": len(vector_rows),
        "results": fused,
    }


def get_sop_by_id(
    dokumen_id: str,
    config: RetrievalConfig | None = None,
    bq_client: bigquery.Client | None = None,
) -> dict[str, Any]:
    """Retrieve metadata and ordered chunks for a specific SOP document."""
    clean_id = (dokumen_id or "").strip()
    if not clean_id:
        return {"found": False, "error": "dokumen_id tidak boleh kosong."}

    cfg = config or RetrievalConfig.from_env()
    client = bq_client or _get_bq_client(cfg)

    sql = f"""
    SELECT
      dokumen_id, nomor_sop, judul_sop, kanwil, unit_kerja, jenis_layanan,
      status, versi, tanggal_efektif, nama_pengesah, jabatan_pengesah,
      source_url, pdf_url, chunk_index, section_heading, content
    FROM `{cfg.full_table_id}`
    WHERE dokumen_id = @dokumen_id
    ORDER BY chunk_index ASC
    LIMIT 100
    """
    job = client.query(
        sql,
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("dokumen_id", "STRING", clean_id)],
            maximum_bytes_billed=cfg.max_bytes_billed,
        ),
        location=cfg.bq_location,
    )
    rows = [dict(row.items()) for row in job.result()]
    if not rows:
        return {"found": False, "dokumen_id": clean_id, "message": "Dokumen SOP tidak ditemukan."}

    first = rows[0]
    return {
        "found": True,
        "dokumen_id": first["dokumen_id"],
        "nomor_sop": first.get("nomor_sop"),
        "judul_sop": first["judul_sop"],
        "kanwil": first["kanwil"],
        "unit_kerja": first["unit_kerja"],
        "jenis_layanan": first.get("jenis_layanan"),
        "status": first.get("status"),
        "versi": first.get("versi"),
        "tanggal_efektif": first.get("tanggal_efektif"),
        "nama_pengesah": first.get("nama_pengesah"),
        "jabatan_pengesah": first.get("jabatan_pengesah"),
        "source_url": first["source_url"],
        "pdf_url": first.get("pdf_url"),
        "sections": [
            {
                "chunk_index": r["chunk_index"],
                "section_heading": r.get("section_heading"),
                "content": r["content"],
            }
            for r in rows
        ],
    }


def list_filter_options(
    kanwil: str | None = None,
    config: RetrievalConfig | None = None,
    bq_client: bigquery.Client | None = None,
) -> dict[str, Any]:
    """List distinct available kanwil and unit_kerja combinations in BigQuery."""
    cfg = config or RetrievalConfig.from_env()
    client = bq_client or _get_bq_client(cfg)
    norm_kanwil = normalize_filter_value(kanwil, strip_prefixes=("kanwil ", "kantor wilayah "))

    sql = f"""
    SELECT DISTINCT
      kanwil,
      unit_kerja,
      status,
      COUNT(DISTINCT dokumen_id) AS jumlah_dokumen
    FROM `{cfg.full_table_id}`
    WHERE (@kanwil IS NULL OR CONTAINS_SUBSTR(LOWER(kanwil), LOWER(@kanwil)))
    GROUP BY kanwil, unit_kerja, status
    ORDER BY kanwil ASC, unit_kerja ASC
    LIMIT 200
    """
    job = client.query(
        sql,
        job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("kanwil", "STRING", norm_kanwil)],
            maximum_bytes_billed=cfg.max_bytes_billed,
        ),
        location=cfg.bq_location,
    )
    rows = [dict(row.items()) for row in job.result()]
    kanwil_list = sorted({r["kanwil"] for r in rows})
    return {
        "kanwil_filter": norm_kanwil,
        "total_kombinasi": len(rows),
        "kanwil_list": kanwil_list,
        "options": rows,
    }
