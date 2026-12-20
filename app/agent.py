"""Kemenkum SOP RAG Agent implemented as a deterministic ADK graph Workflow with hard guardrails."""

from __future__ import annotations

import json
import logging
from typing import Any

from dotenv import load_dotenv
from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.models import Gemini
from google.adk.workflow import START, Workflow
from google.genai import types
from pydantic import BaseModel, Field

from app.decision_guardrail import evaluate_grounding_check, evaluate_request_guardrail
from app.tools import STATE_KANWIL, STATE_UNIT_KERJA
from retrieval.hybrid import (
    get_sop_by_id as _get_sop_by_id,
    list_filter_options as _list_filter_options,
    normalize_filter_value,
    search_sop as _search_sop,
)

load_dotenv()

logger = logging.getLogger(__name__)

MODEL = "gemini-3.5-flash-lite"


def _make_model() -> Gemini:
    return Gemini(
        model=MODEL,
        retry_options=types.HttpRetryOptions(
            attempts=5,
            initial_delay=1.0,
            max_delay=16.0,
            exp_base=2.0,
            jitter=0.5,
            http_status_codes=[429, 500, 503, 504],
        ),
    )


class ScopeTarget(BaseModel):
    """Single Kanwil/Unit Kerja scope for multi-SOP comparison queries."""

    kanwil: str | None = Field(default=None, description="Nama Kanwil/Pusat target.")
    unit_kerja: str | None = Field(default=None, description="Nama Divisi/Bagian/UPT target.")


class ScopeExtraction(BaseModel):
    """Structured output extracted from the user request before hitting BigQuery."""

    query: str = Field(description="Inti pertanyaan atau kata kunci SOP yang dicari pengguna.")
    kanwil: str | None = Field(
        default=None,
        description=(
            "Nama Kantor Wilayah jika disebutkan eksplisit oleh pengguna "
            "(contoh: 'Kalimantan Barat', 'Sulawesi Utara', 'DKI Jakarta'). Null jika tidak disebutkan."
        ),
    )
    unit_kerja: str | None = Field(
        default=None,
        description=(
            "Nama Divisi, Bagian, atau UPT jika disebutkan eksplisit oleh pengguna "
            "(contoh: 'Bagian Tata Usaha dan Umum', 'Balai Pelatihan Hukum Bitung', "
            "'Divisi Peraturan Perundang-undangan dan Pembinaan Hukum'). Null jika tidak disebutkan."
        ),
    )
    compare_targets: list[ScopeTarget] = Field(
        default_factory=list,
        description=(
            "Isi HANYA jika pengguna secara eksplisit meminta perbandingan prosedur SOP "
            "antar 2 atau lebih Kanwil/Unit Kerja (contoh: bandingkan Renstra Kanwil DKI Jakarta dan Kanwil Jambi)."
        ),
    )
    is_out_of_scope: bool = Field(
        default=False,
        description=(
            "True hanya jika pertanyaan jelas berada di luar cakupan SOP internal Kementerian Hukum RI "
            "(contoh: pengajuan visa wisata ke luar negeri, cuaca, resep masakan, dll.)."
        ),
    )
    reset_scope: bool = Field(
        default=False,
        description="True jika pengguna secara eksplisit meminta menghapus atau mereset konteks wilayah/bagian.",
    )


extract_scope_node = LlmAgent(
    name="extract_scope",
    model=_make_model(),
    output_schema=ScopeExtraction,
    include_contents="none",
    instruction="""Ekstrak informasi filter SOP Kemenkum dari permintaan pengguna dalam bentuk JSON terstruktur.

Konteks sesi saat ini (opsional):
- kanwil aktif: {kanwil?}
- unit_kerja aktif: {unit_kerja?}

Aturan:
1. Isi `kanwil` dan `unit_kerja` HANYA jika tertulis jelas oleh pengguna pada pesan ini (jangan mengarang atau menebak wilayah).
   - Contoh: "di Kanwil Kalimantan Barat pada Bagian Tata Usaha dan Umum" -> kanwil="Kalimantan Barat", unit_kerja="Bagian Tata Usaha dan Umum".
   - Contoh: "di Balai Pelatihan Hukum Bitung, Kanwil Sulawesi Utara" -> kanwil="Sulawesi Utara", unit_kerja="Balai Pelatihan Hukum Bitung".
   - Contoh: "Bagaimana prosedur peminjaman ruangan?" -> kanwil=null, unit_kerja=null.
2. Set `is_out_of_scope=true` HANYA jika pertanyaan jelas tidak berkaitan dengan SOP internal Kemenkum (misalnya pengajuan visa wisata ke Jepang, tiket pesawat, resep makanan).
3. Set `reset_scope=true` jika pengguna meminta mereset/menghapus filter wilayah atau bagian sebelumnya.
4. Isi `compare_targets` HANYA jika pengguna secara eksplisit membandingkan prosedur di 2+ Kanwil atau Unit Kerja. Kosongkan (`[]`) untuk pertanyaan tunggal biasa.
5. Isi `query` dengan topik/judul/kata kunci SOP yang dicari.
""",
)


async def guardrail_and_route(ctx: Context, node_input: Any) -> Event:
    """Hard deterministic guardrail combining ADK GeminiDecisionsClassifier and scope extraction."""
    data = node_input if isinstance(node_input, dict) else {}
    if hasattr(node_input, "model_dump"):
        data = node_input.model_dump()

    query = str(data.get("query") or "").strip()

    # Fast calibrated Decisions API guardrail via google.adk.labs.classifiers (0 output tokens)
    raw_decision = data.get("_decision_result")
    if raw_decision is not None:
        decision = raw_decision
    else:
        decision = await evaluate_request_guardrail(query)

    is_out_of_scope = bool(data.get("is_out_of_scope", False)) or bool(decision.is_out_of_scope)
    reset_scope = bool(data.get("reset_scope", False)) or bool(decision.reset_scope)

    explicit_kanwil = normalize_filter_value(
        data.get("kanwil"),
        strip_prefixes=("kanwil ", "kantor wilayah "),
    )
    explicit_unit = normalize_filter_value(data.get("unit_kerja"))

    if reset_scope:
        eff_kanwil = explicit_kanwil
        eff_unit = explicit_unit
    else:
        stored_k = normalize_filter_value(
            ctx.state.get(STATE_KANWIL),
            strip_prefixes=("kanwil ", "kantor wilayah "),
        )
        stored_u = normalize_filter_value(ctx.state.get(STATE_UNIT_KERJA))
        eff_kanwil = explicit_kanwil or stored_k
        eff_unit = explicit_unit or (stored_u if explicit_kanwil is None else None)

    state_delta: dict[str, Any] = {
        STATE_KANWIL: eff_kanwil or "",
        STATE_UNIT_KERJA: eff_unit or "",
    }
    decision_meta = {
        "model": "gemini-decision-2",
        "is_out_of_scope_prob": round(float(decision.is_out_of_scope_prob), 4),
        "has_scope_prob": round(float(decision.has_scope_prob), 4),
        "reset_scope_prob": round(float(decision.reset_scope_prob), 4),
    }

    # Guardrail 1: Hard stop for clearly out-of-scope questions
    if is_out_of_scope:
        return Event(
            output={"query": query, "reason": "out_of_scope", "decision": decision_meta},
            route="out_of_scope",
            state=state_delta if reset_scope else None,
        )

    # Support explicit multi-SOP comparison queries (decompose_query)
    raw_compare = data.get("compare_targets") or []
    compare_targets: list[dict[str, str | None]] = []
    for item in raw_compare:
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if isinstance(item, dict):
            ck = normalize_filter_value(item.get("kanwil"), strip_prefixes=("kanwil ", "kantor wilayah "))
            cu = normalize_filter_value(item.get("unit_kerja"))
            if ck or cu:
                compare_targets.append({"kanwil": ck, "unit_kerja": cu})

    if len(compare_targets) >= 2:
        return Event(
            output={
                "query": query,
                "kanwil": compare_targets[0]["kanwil"],
                "unit_kerja": compare_targets[0]["unit_kerja"],
                "compare_targets": compare_targets,
                "decision": decision_meta,
            },
            route="retrieve",
            state=state_delta if reset_scope else None,
        )

    # Guardrail 2: Hard block ambiguous queries missing BOTH kanwil and unit_kerja
    if not eff_kanwil and not eff_unit:
        return Event(
            output={"query": query, "reason": "missing_scope", "decision": decision_meta},
            route="clarify",
            state=state_delta if reset_scope else None,
        )

    # Valid scoped query -> persist active session state & proceed to retrieval
    return Event(
        output={
            "query": query,
            "kanwil": eff_kanwil,
            "unit_kerja": eff_unit,
            "decision": decision_meta,
        },
        route="retrieve",
        state=state_delta,
    )


def _tool_trace_events(tool_name: str, args: dict[str, Any], response: dict[str, Any]) -> list[Event]:
    """Emit standard ADK function_call / function_response events for tracing and evaluation."""
    return [
        Event(
            content=types.Content(
                role="model",
                parts=[types.Part.from_function_call(name=tool_name, args=args)],
            )
        ),
        Event(
            content=types.Content(
                role="user",
                parts=[types.Part.from_function_response(name=tool_name, response=response)],
            )
        ),
    ]


def clarify_response(node_input: Any):
    """Deterministically list available Kanwil/Unit Kerja options and ask for clarification."""
    try:
        opts = _list_filter_options()
        for ev in _tool_trace_events("list_filter_options", {}, opts):
            yield ev
        grouped: dict[str, list[str]] = {}
        for row in opts.get("options", []):
            k = str(row.get("kanwil", "")).strip()
            u = str(row.get("unit_kerja", "")).strip()
            if k:
                grouped.setdefault(k, [])
                if u and u not in grouped[k]:
                    grouped[k].append(u)
    except Exception as exc:
        logger.warning("Gagal mengambil opsi filter saat klarifikasi: %s", exc)
        grouped = {}

    lines = [
        "Pertanyaan Anda belum menyebutkan **Kanwil** atau **Unit Kerja**.",
        "Karena prosedur SOP yang sama dapat berbeda antar wilayah/unit, mohon tentukan wilayah dan unit kerja yang Anda maksud agar saya tidak mencampur prosedur.",
    ]
    if grouped:
        lines.append("")
        lines.append("Pilihan **Kanwil** dan **Unit Kerja** yang tersedia saat ini:")
        for kanwil_name in sorted(grouped.keys()):
            units = ", ".join(grouped[kanwil_name])
            lines.append(f"- **{kanwil_name}**: {units}")
    else:
        lines.append("")
        lines.append("Silakan sebutkan nama **Kanwil** dan **Unit Kerja/UPT** yang ingin Anda tuju.")

    text = "\n".join(lines)
    yield Event(message=text)
    yield Event(output=text)


def out_of_scope_response(node_input: Any):
    """Deterministic safe refusal for out-of-scope queries."""
    text = (
        "Mohon maaf, informasi atau Standar Operasional Prosedur (SOP) terkait pertanyaan tersebut "
        "tidak ditemukan dalam basis data SOP Kementerian Hukum RI yang tersedia."
    )
    yield Event(message=text)
    yield Event(output=text)


def retrieve_sop_node(node_input: Any):
    """Deterministic Hybrid Search + automatic full document fetch (supports single or multi-SOP compare)."""
    data = node_input if isinstance(node_input, dict) else {}
    query = str(data.get("query") or "").strip()
    kanwil = data.get("kanwil")
    unit_kerja = data.get("unit_kerja")
    compare_targets = data.get("compare_targets") or []

    # Multi-SOP comparison mode: fetch each target scope deterministically
    if isinstance(compare_targets, list) and len(compare_targets) >= 2:
        compared_docs: list[dict[str, Any]] = []
        for target in compare_targets[:4]:
            tk = target.get("kanwil")
            tu = target.get("unit_kerja")
            search_args = {"query": query, "kanwil": tk, "unit_kerja": tu, "top_k": 3}
            try:
                s_res = _search_sop(query=query, kanwil=tk, unit_kerja=tu, status="Berlaku", top_k=3)
                for ev in _tool_trace_events("search_sop", search_args, s_res):
                    yield ev
                hits = s_res.get("results") or []
                if hits:
                    doc_id = str(hits[0]["dokumen_id"])
                    full_doc = _get_sop_by_id(doc_id)
                    for ev in _tool_trace_events("get_sop_by_id", {"dokumen_id": doc_id}, full_doc):
                        yield ev
                    compared_docs.append({"scope": {"kanwil": tk, "unit_kerja": tu}, "dokumen": full_doc})
            except Exception as exc:
                logger.warning("Error compare retrieval (%s / %s): %s", tk, tu, exc)

        if not compared_docs:
            yield Event(
                output={"query": query, "kanwil": kanwil, "unit_kerja": unit_kerja},
                route="not_found",
            )
            return

        payload = {
            "query": query,
            "mode": "comparison",
            "perbandingan_dokumen": compared_docs,
        }
        serialized = json.dumps(payload, ensure_ascii=False)
        yield Event(
            output=serialized,
            state={"_last_retrieved_context": serialized[:12000]},
            route="synthesize",
        )
        return

    search_args = {
        "query": query,
        "kanwil": kanwil,
        "unit_kerja": unit_kerja,
        "top_k": 5,
    }
    try:
        search_res = _search_sop(
            query=query,
            kanwil=kanwil,
            unit_kerja=unit_kerja,
            status="Berlaku",
            top_k=5,
        )
        for ev in _tool_trace_events("search_sop", search_args, search_res):
            yield ev
    except Exception as exc:
        logger.exception("Error saat hybrid search di workflow")
        yield Event(
            output={"query": query, "kanwil": kanwil, "unit_kerja": unit_kerja, "error": str(exc)},
            route="not_found",
        )
        return

    results = search_res.get("results") or []
    if not results:
        yield Event(
            output={"query": query, "kanwil": kanwil, "unit_kerja": unit_kerja},
            route="not_found",
        )
        return

    top_doc_id = str(results[0]["dokumen_id"])
    full_doc = _get_sop_by_id(top_doc_id)
    for ev in _tool_trace_events("get_sop_by_id", {"dokumen_id": top_doc_id}, full_doc):
        yield ev

    payload = {
        "query": query,
        "filters_applied": search_res.get("filters_applied"),
        "dokumen": full_doc,
        "related_hits": [
            {
                "dokumen_id": r["dokumen_id"],
                "judul_sop": r["judul_sop"],
                "kanwil": r["kanwil"],
                "unit_kerja": r["unit_kerja"],
                "source_url": r["source_url"],
                "rrf_score": r.get("rrf_score"),
            }
            for r in results[:3]
        ],
    }
    serialized = json.dumps(payload, ensure_ascii=False)
    yield Event(
        output=serialized,
        state={"_last_retrieved_context": serialized[:12000]},
        route="synthesize",
    )


def not_found_response(node_input: Any):
    """Deterministic honest response when no SOP matches the strict filter."""
    data = node_input if isinstance(node_input, dict) else {}
    kanwil = data.get("kanwil") or "-"
    unit_kerja = data.get("unit_kerja") or "-"
    query = data.get("query") or "permintaan Anda"
    text = (
        f"Mohon maaf, SOP terkait **{query}** untuk filter **Kanwil: {kanwil}** dan "
        f"**Unit Kerja: {unit_kerja}** tidak ditemukan dalam basis data SOP Kementerian Hukum RI yang tersedia.\n\n"
        "Silakan periksa kembali ejaan judul/unit kerja atau sebutkan Kanwil/Unit Kerja lain."
    )
    yield Event(message=text)
    yield Event(output=text)


synthesize_answer_node = LlmAgent(
    name="synthesize_answer",
    model=_make_model(),
    include_contents="none",
    instruction="""Anda adalah Asisten Informasi Standar Operasional Prosedur (SOP) Kementerian Hukum Republik Indonesia (Kemenkum).
Anda menerima data JSON hasil retrieval BigQuery yang sudah melalui guardrail filter ketat.
Susun jawaban dalam **Bahasa Indonesia** yang ringkas, akurat, jelas, dan terstruktur.

Aturan Ketat (Wajib):
1. **Hanya Berdasarkan Data Masukan:** Jawab semata-mata berdasarkan teks pada field `dokumen` yang diberikan. DILARANG mengarang atau menambahkan langkah, pejabat, SLA/waktu, formulir, nama aplikasi, dasar hukum, atau URL yang tidak ada di data.
2. **Daftar Pelaksana Terpisah (Anti-Halusinasi Kolom PDF):** Karena ekstraksi tabel PDF sering meletakkan daftar pelaksana hanya di baris header tanpa penanda kolom per baris, **tulis daftar pelaksana secara terpisah di bagian "Daftar Pelaksana"** di atas tahapan. **JANGAN menulis label `Pelaksana:` pada masing-masing langkah** kecuali peran tersebut tertulis secara eksplisit di dalam kalimat langkah itu sendiri.
3. **Tahapan Prosedur:** Sajikan langkah-langkah dalam daftar bernomor yang rapi. Sertakan kelengkapan, waktu/SLA, atau output hanya jika tertulis jelas di teks dokumen.
4. **Sitasi Wajib:** Di akhir jawaban, selalu cantumkan sitasi lengkap:
   - **Judul SOP:** ...
   - **Nomor SOP:** ... (jika ada)
   - **Kanwil:** ...
   - **Unit Kerja:** ...
   - **Sumber (URL):** ... (`source_url`)
""",
)


async def verify_grounding_node(ctx: Context, node_input: Any) -> Event:
    """Post-synthesis grounding verifier using GeminiDecisionsClassifier (0 output tokens)."""
    draft_answer = str(node_input or "").strip()
    source_context = str(ctx.state.get("_last_retrieved_context") or "").strip()
    check = await evaluate_grounding_check(source_context, draft_answer)
    if not check.is_grounded and check.error is None:
        logger.warning("Grounding verifier rendah: is_grounded_prob=%.4f", check.is_grounded_prob)
        warning_note = (
            f"\n\n> **Catatan Verifikasi:** Skor kesesuaian otomatis terhadap dokumen sumber rendah "
            f"({check.is_grounded_prob:.2f}). Mohon konfirmasi detail langsung melalui tautan sumber resmi di atas."
        )
        return Event(
            message=warning_note,
            output={"grounded": False, "is_grounded_prob": round(check.is_grounded_prob, 4)},
        )
    return Event(
        output={
            "grounded": True,
            "is_grounded_prob": round(check.is_grounded_prob, 4),
            "error": check.error,
        }
    )


root_agent = Workflow(
    # Keep in sync with create_params.root_agent_name in agents-cli-manifest.yaml
    name="bq_rag_agent",
    edges=[
        (START, extract_scope_node),
        (extract_scope_node, guardrail_and_route),
        (
            guardrail_and_route,
            {
                "out_of_scope": out_of_scope_response,
                "clarify": clarify_response,
                "retrieve": retrieve_sop_node,
            },
        ),
        (
            retrieve_sop_node,
            {
                "not_found": not_found_response,
                "synthesize": synthesize_answer_node,
            },
        ),
        (synthesize_answer_node, verify_grounding_node),
    ],
)

app = App(
    root_agent=root_agent,
    name="app",
)
