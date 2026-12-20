"""End-to-end idempotent ingestion pipeline: crawl -> chunk -> batch embed -> BigQuery MERGE."""

from __future__ import annotations

import argparse
import json
import logging
import os
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.cloud import bigquery
from google.genai import types

from ingestion.chunker import SOPChunk, chunk_sop_document
from ingestion.crawler import DEFAULT_RAW_DIR, MAX_DOCUMENTS, crawl_sop_documents, load_local_manifest
from retrieval.hybrid import DEFAULT_EMBEDDING_MODEL, RETRY_HTTP_OPTIONS, RetrievalConfig

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

EMBED_BATCH_SIZE = 32
CHECKPOINT_FILE = DEFAULT_RAW_DIR / "embeddings_checkpoint.json"


def init_schema(bq_client: bigquery.Client, cfg: RetrievalConfig) -> None:
    """Apply sql/schema.sql to initialize dataset, table, and SEARCH INDEX."""
    schema_path = Path("sql/schema.sql")
    sql = schema_path.read_text(encoding="utf-8")
    sql = (
        sql.replace("{PROJECT_ID}", cfg.project_id)
        .replace("{DATASET}", cfg.dataset)
        .replace("{LOCATION}", cfg.bq_location)
        .replace("{TABLE}", cfg.table_chunks)
    )
    # Split statements ignoring empty/comment-only chunks
    for raw_stmt in sql.split(";"):
        lines = [ln for ln in raw_stmt.splitlines() if not ln.strip().startswith("--")]
        stmt = "\n".join(lines).strip()
        if not stmt:
            continue
        logger.info("Menjalankan DDL: %s...", stmt.splitlines()[0][:80])
        job = bq_client.query(stmt, location=cfg.bq_location)
        job.result()
    logger.info("Skema BigQuery siap: %s", cfg.full_table_id)


def fetch_existing_hashes(bq_client: bigquery.Client, cfg: RetrievalConfig) -> dict[tuple[str, int], str]:
    """Fetch existing (dokumen_id, chunk_index) -> content_hash for incremental indexing."""
    sql = f"""
    SELECT dokumen_id, chunk_index, content_hash
    FROM `{cfg.full_table_id}`
    """
    try:
        job = bq_client.query(sql, location=cfg.bq_location)
        return {(str(r.dokumen_id), int(r.chunk_index)): str(r.content_hash) for r in job.result()}
    except Exception as exc:
        logger.warning("Tidak bisa membaca hash eksisting (mungkin tabel baru): %s", exc)
        return {}


def _load_checkpoint(path: Path = CHECKPOINT_FILE) -> dict[str, list[float]]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_checkpoint(cache: dict[str, list[float]], path: Path = CHECKPOINT_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache), encoding="utf-8")


def batch_embed_chunks(
    chunks: list[SOPChunk],
    cfg: RetrievalConfig,
    batch_size: int = EMBED_BATCH_SIZE,
) -> dict[str, list[float]]:
    """Batch embed chunks with gemini-embedding-001, retry_options, and checkpoint/resume."""
    cache = _load_checkpoint()
    pending: list[SOPChunk] = []
    seen_hashes: set[str] = set()
    for ch in chunks:
        if ch.content_hash not in cache and ch.content_hash not in seen_hashes:
            pending.append(ch)
            seen_hashes.add(ch.content_hash)

    if not pending:
        logger.info("Semua chunk sudah ada di checkpoint embedding.")
        return cache

    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if api_key and os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() not in ("true", "1"):
        client = genai.Client(api_key=api_key, http_options=RETRY_HTTP_OPTIONS)
    else:
        client = genai.Client(
            vertexai=True,
            project=cfg.project_id,
            location=cfg.embedding_location,
            http_options=RETRY_HTTP_OPTIONS,
        )

    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        texts = [c.content for c in batch]
        logger.info(
            "Batch embedding %d-%d dari %d chunk menggunakan %s...",
            start + 1,
            start + len(batch),
            len(pending),
            cfg.embedding_model,
        )
        response = client.models.embed_content(
            model=cfg.embedding_model,
            contents=texts,
            config=types.EmbedContentConfig(task_type="RETRIEVAL_DOCUMENT"),
        )
        if not response.embeddings or len(response.embeddings) != len(batch):
            raise RuntimeError(
                f"Jumlah embedding ({len(response.embeddings or [])}) tidak sesuai batch ({len(batch)})."
            )
        for ch, emb in zip(batch, response.embeddings, strict=True):
            cache[ch.content_hash] = list(emb.values or [])
        _save_checkpoint(cache)

    return cache


def merge_chunks_to_bigquery(
    bq_client: bigquery.Client,
    cfg: RetrievalConfig,
    rows: list[dict[str, Any]],
) -> None:
    """Load rows into a temporary staging table and MERGE idempotently into the target table."""
    if not rows:
        logger.info("Tidak ada chunk baru/berubah untuk di-MERGE ke BigQuery.")
        return

    staging_table_id = f"{cfg.project_id}.{cfg.dataset}._stg_{cfg.table_chunks}_{uuid.uuid4().hex[:8]}"
    target_table = bq_client.get_table(cfg.full_table_id)
    staging_schema = [f for f in target_table.schema if f.name != "updated_at"]

    job_config = bigquery.LoadJobConfig(
        schema=staging_schema,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
    )
    logger.info("Memuat %d baris ke staging table %s...", len(rows), staging_table_id)
    load_job = bq_client.load_table_from_json(rows, staging_table_id, job_config=job_config, location=cfg.bq_location)
    load_job.result()

    merge_sql = f"""
    MERGE `{cfg.full_table_id}` T
    USING `{staging_table_id}` S
    ON T.dokumen_id = S.dokumen_id AND T.chunk_index = S.chunk_index
    WHEN MATCHED AND T.content_hash != S.content_hash THEN
      UPDATE SET
        nomor_sop = S.nomor_sop,
        judul_sop = S.judul_sop,
        kanwil = S.kanwil,
        unit_kerja = S.unit_kerja,
        jenis_layanan = S.jenis_layanan,
        status = S.status,
        versi = S.versi,
        tanggal_efektif = S.tanggal_efektif,
        nama_pengesah = S.nama_pengesah,
        jabatan_pengesah = S.jabatan_pengesah,
        source_url = S.source_url,
        pdf_url = S.pdf_url,
        section_heading = S.section_heading,
        content = S.content,
        content_hash = S.content_hash,
        embedding = S.embedding,
        updated_at = CURRENT_TIMESTAMP()
    WHEN NOT MATCHED THEN
      INSERT (
        dokumen_id, nomor_sop, judul_sop, kanwil, unit_kerja, jenis_layanan,
        status, versi, tanggal_efektif, nama_pengesah, jabatan_pengesah,
        source_url, pdf_url, chunk_index, section_heading, content,
        content_hash, embedding, updated_at
      )
      VALUES (
        S.dokumen_id, S.nomor_sop, S.judul_sop, S.kanwil, S.unit_kerja, S.jenis_layanan,
        S.status, S.versi, S.tanggal_efektif, S.nama_pengesah, S.jabatan_pengesah,
        S.source_url, S.pdf_url, S.chunk_index, S.section_heading, S.content,
        S.content_hash, S.embedding, CURRENT_TIMESTAMP()
      )
    """
    try:
        merge_job = bq_client.query(merge_sql, location=cfg.bq_location)
        merge_job.result()
        logger.info("MERGE selesai: %d baris diproses ke %s.", len(rows), cfg.full_table_id)
    finally:
        bq_client.delete_table(staging_table_id, not_found_ok=True)


def run_pipeline(
    max_docs: int = MAX_DOCUMENTS,
    local_only: bool = False,
    do_init_schema: bool = True,
) -> dict[str, int]:
    cfg = RetrievalConfig.from_env()
    bq_client = bigquery.Client(project=cfg.project_id, location=cfg.bq_location)

    if do_init_schema:
        init_schema(bq_client, cfg)

    docs = load_local_manifest() if local_only else crawl_sop_documents(max_docs=max_docs)
    logger.info("Memproses %d dokumen SOP...", len(docs))

    all_chunks: list[SOPChunk] = []
    for doc in docs:
        doc_chunks = chunk_sop_document(doc)
        all_chunks.extend(doc_chunks)
    logger.info("Total chunk dihasilkan: %d", len(all_chunks))

    existing_hashes = fetch_existing_hashes(bq_client, cfg)
    changed_chunks = [
        ch
        for ch in all_chunks
        if existing_hashes.get((ch.dokumen_id, ch.chunk_index)) != ch.content_hash
    ]
    logger.info("Chunk baru/berubah untuk di-index: %d (skip unchanged: %d)", len(changed_chunks), len(all_chunks) - len(changed_chunks))

    if not changed_chunks:
        return {"documents": len(docs), "total_chunks": len(all_chunks), "merged": 0}

    embeddings = batch_embed_chunks(changed_chunks, cfg)
    rows: list[dict[str, Any]] = []
    for ch in changed_chunks:
        row = asdict(ch)
        row["embedding"] = embeddings[ch.content_hash]
        rows.append(row)

    merge_chunks_to_bigquery(bq_client, cfg, rows)
    return {"documents": len(docs), "total_chunks": len(all_chunks), "merged": len(rows)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Kemenkum SOP Ingestion Pipeline")
    parser.add_argument("--max-docs", type=int, default=MAX_DOCUMENTS, help="Maksimum jumlah dokumen SOP (default: 10)")
    parser.add_argument("--local-only", action="store_true", help="Gunakan manifest dan PDF lokal di data/raw/")
    parser.add_argument("--skip-schema", action="store_true", help="Lewati eksekusi DDL sql/schema.sql")
    args = parser.parse_args()

    stats = run_pipeline(
        max_docs=args.max_docs,
        local_only=args.local_only,
        do_init_schema=not args.skip_schema,
    )
    logger.info("Selesai! Statistik: %s", stats)


if __name__ == "__main__":
    main()
