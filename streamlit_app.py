"""Streamlit UI for querying the deployed Kemenkum SOP Hybrid RAG Agent Runtime."""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import google.auth
import requests
import streamlit as st
from dotenv import load_dotenv
from google.auth.transport.requests import Request as GoogleAuthRequest

load_dotenv()

DEFAULT_AGENT_RUNTIME_URL = os.getenv(
    "AGENT_RUNTIME_URL",
    "https://asia-southeast2-aiplatform.googleapis.com/reasoningEngines/v1/projects/158103152291/locations/asia-southeast2/reasoningEngines/3463919024331554816/api",
).rstrip("/")
DEFAULT_APP_NAME = os.getenv("AGENT_APP_NAME", "app")

AUTO_LABEL = "— Otomatis (tanpa filter) —"

# Fallback list mirroring the 10-document Kemenkum SOP corpus if BigQuery is unreachable locally.
FALLBACK_FILTER_OPTIONS: list[dict[str, str]] = [
    {"kanwil": "Kanwil DKI Jakarta", "unit_kerja": "Bagian Tata Usaha dan Umum"},
    {
        "kanwil": "Kanwil DKI Jakarta",
        "unit_kerja": "Divisi Peraturan Perundang-undangan dan Pembinaan Hukum",
    },
    {"kanwil": "Kanwil Jambi", "unit_kerja": "Bagian Tata Usaha dan Umum"},
    {"kanwil": "Kanwil Jawa Tengah", "unit_kerja": "Balai Harta Peninggalan Semarang"},
    {"kanwil": "Kanwil Kalimantan Barat", "unit_kerja": "Bagian Tata Usaha dan Umum"},
    {
        "kanwil": "Kanwil Kalimantan Barat",
        "unit_kerja": "Divisi Peraturan Perundang-undangan dan Pembinaan Hukum",
    },
    {
        "kanwil": "Kanwil Kementerian Hukum Riau",
        "unit_kerja": "Kantor Wilayah Kementerian Hukum Riau",
    },
    {"kanwil": "Kanwil Sulawesi Utara", "unit_kerja": "Balai Pelatihan Hukum Bitung"},
    {
        "kanwil": "Kementerian Hukum (Pusat)",
        "unit_kerja": "Sekretariat Badan Strategi Kebijakan Hukum",
    },
    {
        "kanwil": "Kementerian Hukum (Pusat)",
        "unit_kerja": "Sekretariat Direktorat Jenderal Kekayaan Intelektual",
    },
]

SAMPLE_PROMPTS = [
    "Bagaimana prosedur Penggunaan Aplikasi Peminjaman Ruangan?",
    "Jelaskan tahapan prosedur PENYULUHAN HUKUM TIDAK LANGSUNG.",
    "Apa saja langkah PENYUSUNAN RENCANA STRATEGIS?",
    "Apa itu layanan Kupat Tahu dan bagaimana prosedurnya?",
    "Bagaimana prosedur pengajuan visa wisata ke Jepang melalui aplikasi Kemenkum?",
]


def _get_auth_headers() -> dict[str, str]:
    """Build Authorization header from env bearer token or Google ADC."""
    explicit_token = os.getenv("AGENT_RUNTIME_BEARER_TOKEN", "").strip()
    if explicit_token:
        return {
            "Authorization": f"Bearer {explicit_token}",
            "Content-Type": "application/json",
        }

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    if not credentials.valid or credentials.expired or not credentials.token:
        credentials.refresh(GoogleAuthRequest())
    return {
        "Authorization": f"Bearer {credentials.token}",
        "Content-Type": "application/json",
    }


def _strip_kanwil_prefix(value: str | None) -> str | None:
    """Normalize 'Kanwil Kalimantan Barat' -> 'Kalimantan Barat' for backend matching."""
    if not value:
        return None
    cleaned = value.strip()
    lowered = cleaned.lower()
    for prefix in ("kantor wilayah ", "kanwil "):
        if lowered.startswith(prefix):
            return cleaned[len(prefix) :].strip()
    return cleaned


@st.cache_data(ttl=300, show_spinner=False)
def load_filter_options() -> tuple[list[dict[str, str]], str]:
    """Load available (kanwil, unit_kerja) pairs from BigQuery with static fallback."""
    try:
        from retrieval.hybrid import list_filter_options

        payload = list_filter_options()
        options = [
            {
                "kanwil": str(item.get("kanwil", "")).strip(),
                "unit_kerja": str(item.get("unit_kerja", "")).strip(),
            }
            for item in payload.get("options", [])
            if item.get("kanwil") and item.get("unit_kerja")
        ]
        if options:
            return options, "bigquery"
    except Exception:
        pass
    return FALLBACK_FILTER_OPTIONS, "fallback"


def create_remote_session(
    base_url: str,
    app_name: str,
    user_id: str,
    kanwil: str | None,
    unit_kerja: str | None,
    timeout: int = 30,
) -> str:
    """Create a new ADK session on Agent Runtime with optional initial scope state."""
    url = f"{base_url.rstrip('/')}/apps/{app_name}/users/{user_id}/sessions"
    state: dict[str, Any] = {}
    if kanwil:
        state["kanwil"] = _strip_kanwil_prefix(kanwil) or kanwil
    if unit_kerja:
        state["unit_kerja"] = unit_kerja

    body: dict[str, Any] = {"state": state} if state else {}
    resp = requests.post(url, headers=_get_auth_headers(), json=body, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    session_id = data.get("id") or data.get("sessionId")
    if not session_id:
        raise RuntimeError(f"Respons pembuatan sesi tidak berisi ID: {data}")
    return str(session_id)


def compose_prompt_with_scope(
    user_prompt: str,
    kanwil: str | None,
    unit_kerja: str | None,
    include_scope_in_prompt: bool,
) -> str:
    """Optionally attach selected kanwil/unit_kerja explicitly to the prompt."""
    if not include_scope_in_prompt or (not kanwil and not unit_kerja):
        return user_prompt

    scope_parts: list[str] = []
    if kanwil:
        scope_parts.append(f"Kanwil: {kanwil}")
    if unit_kerja:
        scope_parts.append(f"Unit Kerja: {unit_kerja}")
    scope_text = ", ".join(scope_parts)
    return f"{user_prompt}\n\n[Konteks filter aktif — {scope_text}]"


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    """Parse SSE `data: {...}` lines into a list of event dicts."""
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError:
            continue
    return events


def query_agent_runtime(
    base_url: str,
    app_name: str,
    user_id: str,
    session_id: str,
    message_text: str,
    timeout: int = 120,
) -> dict[str, Any]:
    """Send a user message to Agent Runtime `/run_sse` and collect final answer & traces."""
    url = f"{base_url.rstrip('/')}/run_sse"
    body = {
        "appName": app_name,
        "userId": user_id,
        "sessionId": session_id,
        "newMessage": {
            "role": "user",
            "parts": [{"text": message_text}],
        },
        "streaming": False,
    }
    resp = requests.post(url, headers=_get_auth_headers(), json=body, timeout=timeout)
    resp.raise_for_status()
    events = _parse_sse_events(resp.text)

    answer_chunks: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    tool_responses: list[dict[str, Any]] = []
    scope_extraction: dict[str, Any] | None = None
    authors: list[str] = []

    for event in events:
        author = event.get("author")
        if author and author not in authors:
            authors.append(str(author))

        content = event.get("content") or {}
        parts = content.get("parts") or []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "functionCall" in part:
                tool_calls.append(part["functionCall"])
            if "functionResponse" in part:
                tool_responses.append(part["functionResponse"])
            text = part.get("text")
            if not text:
                continue
            if author == "extract_scope":
                try:
                    scope_extraction = json.loads(text)
                except json.JSONDecodeError:
                    scope_extraction = {"raw": text}
            else:
                answer_chunks.append(text)

    final_answer = "\n\n".join(chunk.strip() for chunk in answer_chunks if chunk.strip())
    return {
        "answer": final_answer or "(Agent tidak mengembalikan teks jawaban.)",
        "authors": authors,
        "scope_extraction": scope_extraction,
        "tool_calls": tool_calls,
        "tool_responses": tool_responses,
        "event_count": len(events),
    }


def _init_state() -> None:
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "remote_session_id" not in st.session_state:
        st.session_state.remote_session_id = None
    if "user_id" not in st.session_state:
        st.session_state.user_id = f"streamlit-{uuid.uuid4().hex[:8]}"
    if "active_scope_key" not in st.session_state:
        st.session_state.active_scope_key = None


def _reset_conversation() -> None:
    st.session_state.messages = []
    st.session_state.remote_session_id = None


def main() -> None:
    st.set_page_config(
        page_title="Kemenkum SOP RAG Agent",
        page_icon="⚖️",
        layout="wide",
    )
    _init_state()

    st.title("⚖️ Kemenkum SOP Hybrid RAG Agent")
    st.caption(
        "Antarmuka Streamlit untuk memanggil endpoint Google Cloud Agent Runtime "
        "(ADK Graph Workflow + Gemini Decision 2 + BigQuery Hybrid Search)."
    )

    options, source = load_filter_options()
    kanwil_list = sorted({item["kanwil"] for item in options})

    with st.sidebar:
        st.header("Filter Ruang Lingkup SOP")
        selected_kanwil_label = st.selectbox(
            "Kanwil / Pusat",
            options=[AUTO_LABEL, *kanwil_list],
            help="Pilih Kantor Wilayah atau biarkan Otomatis untuk menguji guardrail klarifikasi.",
        )
        selected_kanwil = (
            None if selected_kanwil_label == AUTO_LABEL else selected_kanwil_label
        )

        if selected_kanwil:
            unit_list = sorted(
                {
                    item["unit_kerja"]
                    for item in options
                    if item["kanwil"] == selected_kanwil
                }
            )
        else:
            unit_list = sorted({item["unit_kerja"] for item in options})

        selected_unit_label = st.selectbox(
            "Unit Kerja (Divisi / Bagian / UPT)",
            options=[AUTO_LABEL, *unit_list],
            help="Pilih unit kerja spesifik agar prosedur tidak tercampur lintas unit.",
        )
        selected_unit = (
            None if selected_unit_label == AUTO_LABEL else selected_unit_label
        )

        st.caption(
            f"Sumber opsi filter: **{'BigQuery (live)' if source == 'bigquery' else 'Fallback lokal (10 SOP)'}** "
            f"({len(options)} kombinasi)."
        )

        st.divider()
        st.header("Pengaturan Endpoint")
        base_url = st.text_input(
            "Agent Runtime API URL",
            value=DEFAULT_AGENT_RUNTIME_URL,
            help="Base URL Agent Runtime berakhiran /api.",
        ).strip()
        app_name = st.text_input("App Name", value=DEFAULT_APP_NAME).strip() or "app"
        include_scope_in_prompt = st.checkbox(
            "Sertakan filter ke teks prompt",
            value=True,
            help=(
                "Selain menyimpan kanwil & unit_kerja ke session state ADK, "
                "lampirkan konteks filter eksplisit agar node extract_scope ikut terbantu."
            ),
        )
        show_debug = st.checkbox("Tampilkan trace workflow & tool calls", value=True)

        if st.button("🔄 Reset Sesi / Percakapan Baru", use_container_width=True):
            _reset_conversation()
            st.rerun()

        st.caption(f"User ID: `{st.session_state.user_id}`")
        if st.session_state.remote_session_id:
            st.caption(f"Session ID: `{st.session_state.remote_session_id}`")

        st.divider()
        st.subheader("Contoh Pertanyaan")
        for sample in SAMPLE_PROMPTS:
            if st.button(sample, key=f"sample_{sample}", use_container_width=True):
                st.session_state.pending_prompt = sample

    # Auto-reset remote session when selected scope or endpoint changes.
    scope_key = (base_url, app_name, selected_kanwil, selected_unit)
    if st.session_state.active_scope_key is not None and (
        scope_key != st.session_state.active_scope_key
    ):
        st.session_state.remote_session_id = None
    st.session_state.active_scope_key = scope_key

    # Active filter badge
    badge_kanwil = selected_kanwil or "Otomatis"
    badge_unit = selected_unit or "Otomatis"
    st.info(f"**Scope aktif:** Kanwil = `{badge_kanwil}` | Unit Kerja = `{badge_unit}`")

    # Render chat history
    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if show_debug and msg["role"] == "assistant" and msg.get("trace"):
                trace = msg["trace"]
                with st.expander("Detail Workflow & Tool Calls"):
                    st.write("**Node dilewati:**", " → ".join(trace.get("authors") or []))
                    if trace.get("scope_extraction"):
                        st.markdown("**`extract_scope`:**")
                        st.json(trace["scope_extraction"])
                    if trace.get("tool_calls"):
                        st.markdown("**Tool Calls:**")
                        st.json(trace["tool_calls"])
                    if trace.get("tool_responses"):
                        st.markdown("**Tool Responses:**")
                        st.json(trace["tool_responses"])

    prompt = st.chat_input("Tanyakan prosedur SOP Kementerian Hukum...")
    if not prompt and st.session_state.get("pending_prompt"):
        prompt = st.session_state.pop("pending_prompt")

    if not prompt:
        return

    if not base_url:
        st.error("Agent Runtime API URL wajib diisi di sidebar.")
        return

    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Menghubungi Agent Runtime..."):
            try:
                if not st.session_state.remote_session_id:
                    st.session_state.remote_session_id = create_remote_session(
                        base_url=base_url,
                        app_name=app_name,
                        user_id=st.session_state.user_id,
                        kanwil=selected_kanwil,
                        unit_kerja=selected_unit,
                    )

                effective_prompt = compose_prompt_with_scope(
                    user_prompt=prompt,
                    kanwil=selected_kanwil,
                    unit_kerja=selected_unit,
                    include_scope_in_prompt=include_scope_in_prompt,
                )
                result = query_agent_runtime(
                    base_url=base_url,
                    app_name=app_name,
                    user_id=st.session_state.user_id,
                    session_id=st.session_state.remote_session_id,
                    message_text=effective_prompt,
                )
            except requests.HTTPError as exc:
                detail = exc.response.text if exc.response is not None else str(exc)
                err_msg = f"Gagal memanggil Agent Runtime (`HTTP {exc.response.status_code if exc.response is not None else 'ERR'}`): {detail}"
                st.error(err_msg)
                st.session_state.messages.append({"role": "assistant", "content": err_msg})
                return
            except Exception as exc:
                err_msg = f"Terjadi kesalahan saat menghubungi Agent Runtime: {exc}"
                st.error(err_msg)
                st.session_state.messages.append({"role": "assistant", "content": err_msg})
                return

        st.markdown(result["answer"])
        if show_debug:
            with st.expander("Detail Workflow & Tool Calls"):
                st.write("**Node dilewati:**", " → ".join(result.get("authors") or []))
                if result.get("scope_extraction"):
                    st.markdown("**`extract_scope`:**")
                    st.json(result["scope_extraction"])
                if result.get("tool_calls"):
                    st.markdown("**Tool Calls:**")
                    st.json(result["tool_calls"])
                if result.get("tool_responses"):
                    st.markdown("**Tool Responses:**")
                    st.json(result["tool_responses"])

        st.session_state.messages.append(
            {"role": "assistant", "content": result["answer"], "trace": result}
        )


if __name__ == "__main__":
    main()
