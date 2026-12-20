"""Focused ADK function tools for Kemenkum SOP Hybrid RAG with session state."""

from __future__ import annotations

import logging
from typing import Any

from google.adk.tools import ToolContext

from retrieval.hybrid import (
    get_sop_by_id as _get_sop_by_id,
    list_filter_options as _list_filter_options,
    normalize_filter_value,
    search_sop as _search_sop,
)

logger = logging.getLogger(__name__)

STATE_KANWIL = "kanwil"
STATE_UNIT_KERJA = "unit_kerja"


def _resolve_scope(
    kanwil: str | None,
    unit_kerja: str | None,
    tool_context: ToolContext | None,
) -> tuple[str | None, str | None]:
    """Resolve active (kanwil, unit_kerja) from explicit args or session state."""
    eff_kanwil = normalize_filter_value(kanwil)
    eff_unit = normalize_filter_value(unit_kerja)

    if tool_context is not None:
        if eff_kanwil is not None:
            tool_context.state[STATE_KANWIL] = eff_kanwil
        else:
            stored_k = tool_context.state.get(STATE_KANWIL)
            if stored_k:
                eff_kanwil = str(stored_k)

        if eff_unit is not None:
            tool_context.state[STATE_UNIT_KERJA] = eff_unit
        else:
            stored_u = tool_context.state.get(STATE_UNIT_KERJA)
            if stored_u:
                eff_unit = str(stored_u)

    return eff_kanwil, eff_unit


def set_scope(
    kanwil: str | None = None,
    unit_kerja: str | None = None,
    clear: bool = False,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Simpan atau reset wilayah (`kanwil`) dan bagian (`unit_kerja`) di session state.

    Args:
        kanwil: Nama Kantor Wilayah yang ingin dijadikan konteks aktif sesi.
        unit_kerja: Nama Divisi / Bagian / UPT yang ingin dijadikan konteks aktif sesi.
        clear: Set True untuk menghapus wilayah dan bagian dari session state.

    Returns:
        Dictionary berisi status `kanwil` dan `unit_kerja` aktif pada sesi saat ini.
    """
    if tool_context is None:
        return {
            "status": "ok",
            "kanwil": None if clear else normalize_filter_value(kanwil),
            "unit_kerja": None if clear else normalize_filter_value(unit_kerja),
        }

    if clear:
        tool_context.state[STATE_KANWIL] = ""
        tool_context.state[STATE_UNIT_KERJA] = ""
        return {"status": "cleared", "kanwil": None, "unit_kerja": None}

    if kanwil is not None:
        tool_context.state[STATE_KANWIL] = normalize_filter_value(kanwil) or ""
    if unit_kerja is not None:
        tool_context.state[STATE_UNIT_KERJA] = normalize_filter_value(unit_kerja) or ""

    return {
        "status": "updated",
        "kanwil": tool_context.state.get(STATE_KANWIL) or None,
        "unit_kerja": tool_context.state.get(STATE_UNIT_KERJA) or None,
    }


def search_sop(
    query: str,
    kanwil: str | None = None,
    unit_kerja: str | None = None,
    top_k: int = 5,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Cari dokumen SOP Kemenkum menggunakan Hybrid Search (BigQuery SEARCH + VECTOR_SEARCH + RRF).

    Gunakan filter `kanwil` dan `unit_kerja` secara ketat bila pengguna menyebutkannya agar
    prosedur lintas Kanwil/UPT tidak tercampur. Nilai yang diberikan juga disimpan ke session
    state untuk menjaga konsistensi pada giliran percakapan berikutnya.

    Args:
        query: Kata kunci atau pertanyaan prosedural (kode SOP, nama aplikasi, formulir, regulasi, atau langkah).
        kanwil: Nama Kantor Wilayah (mis. "Kalimantan Barat", "Sulawesi Utara"). Kosongkan bila mengikuti session state atau memang belum disebutkan.
        unit_kerja: Nama Divisi / Bagian / UPT (mis. "Bagian Tata Usaha dan Umum", "Balai Pelatihan Hukum Bitung").
        top_k: Jumlah maksimum chunk hasil pencarian (1-20, default 5).

    Returns:
        Dictionary berisi hasil pencarian terurut berdasarkan skor RRF beserta metadata sitasi.
    """
    try:
        eff_kanwil, eff_unit = _resolve_scope(kanwil, unit_kerja, tool_context)
        result = _search_sop(
            query=query,
            kanwil=eff_kanwil,
            unit_kerja=eff_unit,
            status="Berlaku",
            top_k=top_k,
        )
        result["session_state"] = {
            STATE_KANWIL: eff_kanwil,
            STATE_UNIT_KERJA: eff_unit,
        }
        return result
    except Exception as exc:
        logger.exception("Error saat menjalankan search_sop")
        return {
            "results": [],
            "total": 0,
            "error": f"Gagal mencari SOP di BigQuery: {exc}",
        }


def get_sop_by_id(dokumen_id: str) -> dict[str, Any]:
    """Ambil metadata lengkap dan seluruh bagian/chunk dari satu dokumen SOP berdasarkan dokumen_id.

    Gunakan tool ini untuk menindaklanjuti referensi silang (cross-SOP reference) atau membaca
    tahapan lengkap suatu SOP yang sudah ditemukan.

    Args:
        dokumen_id: ID unik dokumen SOP (contoh: "10974").

    Returns:
        Dictionary berisi metadata SOP dan daftar section/chunk secara berurutan.
    """
    try:
        return _get_sop_by_id(dokumen_id=dokumen_id)
    except Exception as exc:
        logger.exception("Error saat menjalankan get_sop_by_id")
        return {
            "found": False,
            "dokumen_id": dokumen_id,
            "error": f"Gagal mengambil dokumen SOP dari BigQuery: {exc}",
        }


def list_filter_options(kanwil: str | None = None) -> dict[str, Any]:
    """Daftar kombinasi `kanwil` dan `unit_kerja` yang tersedia di indeks SOP BigQuery.

    Gunakan tool ini saat pertanyaan pengguna ambigu (tidak menyebut Kanwil atau unit kerja)
    untuk menawarkan pilihan yang relevan kepada pengguna.

    Args:
        kanwil: Opsional. Filter daftar unit kerja untuk satu Kanwil tertentu.

    Returns:
        Dictionary berisi daftar `kanwil_list` dan kombinasi `kanwil`, `unit_kerja`, `status`.
    """
    try:
        return _list_filter_options(kanwil=kanwil)
    except Exception as exc:
        logger.exception("Error saat menjalankan list_filter_options")
        return {
            "kanwil_filter": kanwil,
            "total_kombinasi": 0,
            "kanwil_list": [],
            "options": [],
            "error": f"Gagal mengambil opsi filter dari BigQuery: {exc}",
        }
