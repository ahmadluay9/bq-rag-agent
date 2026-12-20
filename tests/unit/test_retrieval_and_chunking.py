"""Unit tests for Kemenkum SOP hybrid retrieval, filtering, and chunking."""

from __future__ import annotations

from ingestion.chunker import _chunk_text_with_overlap, compute_content_hash
from retrieval.hybrid import compute_rrf_scores, normalize_filter_value


def test_normalize_filter_value_strips_prefix() -> None:
    assert (
        normalize_filter_value("  Kanwil   Kalimantan Barat ", strip_prefixes=("kanwil ",))
        == "Kalimantan Barat"
    )
    assert (
        normalize_filter_value("Kantor Wilayah Sulawesi Utara", strip_prefixes=("kanwil ", "kantor wilayah "))
        == "Sulawesi Utara"
    )
    assert normalize_filter_value("   ") is None
    assert normalize_filter_value(None) is None


def test_compute_rrf_scores_fuses_and_ranks() -> None:
    lexical = [
        {"dokumen_id": "1", "chunk_index": 0, "judul_sop": "A"},
        {"dokumen_id": "2", "chunk_index": 0, "judul_sop": "B"},
    ]
    vector = [
        {"dokumen_id": "2", "chunk_index": 0, "judul_sop": "B", "distance": 0.1},
        {"dokumen_id": "3", "chunk_index": 0, "judul_sop": "C", "distance": 0.2},
    ]
    fused = compute_rrf_scores(lexical, vector, rrf_k=60, top_k=3)
    assert len(fused) == 3
    # Document 2 appears in both lists so it must rank first
    assert fused[0]["dokumen_id"] == "2"
    assert fused[0]["lex_rank"] == 2
    assert fused[0]["vec_rank"] == 1
    assert fused[0]["rrf_score"] > fused[1]["rrf_score"]


def test_chunk_text_with_overlap_preserves_lines() -> None:
    lines = [f"{i}. Langkah prosedur ke-{i} yang cukup panjang untuk pengujian chunk." for i in range(1, 30)]
    text = "\n".join(lines)
    chunks = _chunk_text_with_overlap(text, max_chars=400, overlap_chars=80)
    assert len(chunks) > 2
    # Each chunk must contain full line starts, not empty strings
    for ch in chunks:
        assert len(ch) > 0
    # Overlap means last line of chunk 0 appears in chunk 1
    last_line_c0 = chunks[0].splitlines()[-1]
    assert last_line_c0 in chunks[1]


def test_compute_content_hash_deterministic() -> None:
    h1 = compute_content_hash("SOP Pengujian")
    h2 = compute_content_hash("SOP Pengujian")
    h3 = compute_content_hash("SOP Berbeda")
    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 64


def test_session_state_scope_resolve_and_clear() -> None:
    from types import SimpleNamespace
    from app.tools import _resolve_scope, set_scope

    fake_ctx = SimpleNamespace(state={})
    res = set_scope(kanwil="Kanwil Kalimantan Barat", unit_kerja="Bagian Tata Usaha dan Umum", tool_context=fake_ctx)
    assert res["status"] == "updated"
    assert fake_ctx.state["kanwil"] == "Kanwil Kalimantan Barat"
    assert fake_ctx.state["unit_kerja"] == "Bagian Tata Usaha dan Umum"

    # Follow-up without explicit args inherits from session state
    k, u = _resolve_scope(None, None, fake_ctx)
    assert k == "Kanwil Kalimantan Barat"
    assert u == "Bagian Tata Usaha dan Umum"

    # Clear resets session state
    cleared = set_scope(clear=True, tool_context=fake_ctx)
    assert cleared["status"] == "cleared"
    assert fake_ctx.state["kanwil"] == ""
    assert fake_ctx.state["unit_kerja"] == ""
