"""Unit tests for deterministic ADK Workflow guardrails and GeminiDecisionsClassifier."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.agent import guardrail_and_route
from app.decision_guardrail import DecisionGuardrailResult


def _neutral_decision() -> DecisionGuardrailResult:
    return DecisionGuardrailResult(0.05, 0.90, 0.02)


def test_guardrail_routes_out_of_scope() -> None:
    ctx = SimpleNamespace(state={})
    ev = asyncio.run(
        guardrail_and_route(
            ctx,
            {
                "query": "visa wisata ke Jepang",
                "is_out_of_scope": False,
                "_decision_result": DecisionGuardrailResult(0.98, 0.05, 0.01),
            },
        )
    )
    assert ev.actions.route == "out_of_scope"
    assert ev.output["decision"]["is_out_of_scope_prob"] == 0.98


def test_guardrail_blocks_ambiguous_missing_scope() -> None:
    ctx = SimpleNamespace(state={})
    ev = asyncio.run(
        guardrail_and_route(
            ctx,
            {
                "query": "peminjaman ruangan",
                "kanwil": None,
                "unit_kerja": None,
                "_decision_result": DecisionGuardrailResult(0.05, 0.05, 0.01),
            },
        )
    )
    assert ev.actions.route == "clarify"


def test_guardrail_persists_scope_and_routes_to_retrieve() -> None:
    ctx = SimpleNamespace(state={})
    ev = asyncio.run(
        guardrail_and_route(
            ctx,
            {
                "query": "Penggunaan Aplikasi Peminjaman Ruangan",
                "kanwil": "Kanwil Kalimantan Barat",
                "unit_kerja": "Bagian Tata Usaha dan Umum",
                "_decision_result": _neutral_decision(),
            },
        )
    )
    assert ev.actions.route == "retrieve"
    assert ev.actions.state_delta == {
        "kanwil": "Kalimantan Barat",
        "unit_kerja": "Bagian Tata Usaha dan Umum",
    }
    assert ev.output["kanwil"] == "Kalimantan Barat"


def test_guardrail_inherits_session_state_on_followup() -> None:
    ctx = SimpleNamespace(
        state={
            "kanwil": "Sulawesi Utara",
            "unit_kerja": "Balai Pelatihan Hukum Bitung",
        }
    )
    ev = asyncio.run(
        guardrail_and_route(
            ctx,
            {
                "query": "berapa lama SLA penyusunan renstra?",
                "kanwil": None,
                "unit_kerja": None,
                "_decision_result": _neutral_decision(),
            },
        )
    )
    assert ev.actions.route == "retrieve"
    assert ev.output["kanwil"] == "Sulawesi Utara"
    assert ev.output["unit_kerja"] == "Balai Pelatihan Hukum Bitung"


def test_guardrail_reset_scope_forces_clarify() -> None:
    ctx = SimpleNamespace(
        state={
            "kanwil": "Sulawesi Utara",
            "unit_kerja": "Balai Pelatihan Hukum Bitung",
        }
    )
    ev = asyncio.run(
        guardrail_and_route(
            ctx,
            {
                "query": "peminjaman ruangan",
                "reset_scope": False,
                "_decision_result": DecisionGuardrailResult(0.02, 0.02, 0.92),
            },
        )
    )
    assert ev.actions.route == "clarify"
    assert ev.actions.state_delta == {"kanwil": "", "unit_kerja": ""}
