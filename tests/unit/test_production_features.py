"""Unit tests for production sync lifecycle, circuit breaker, OCR detection, compare routing, grounding verifier, and alert policy."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agent import guardrail_and_route, verify_grounding_node
from app.decision_guardrail import DecisionGuardrailResult, GroundingCheckResult
from ingestion.chunker import is_scanned_pdf
from ingestion.pipeline import evaluate_circuit_breaker


def test_circuit_breaker_triggers_on_zero_when_active_exists():
    tripped, reason = evaluate_circuit_breaker(crawled_count=0, active_count=10)
    assert tripped is True
    assert "0 dokumen" in reason


def test_circuit_breaker_triggers_on_sharp_drop():
    tripped, reason = evaluate_circuit_breaker(crawled_count=3, active_count=10, min_ratio=0.5)
    assert tripped is True
    assert "turun drastis" in reason


def test_circuit_breaker_allows_normal_sync():
    tripped, reason = evaluate_circuit_breaker(crawled_count=9, active_count=10, min_ratio=0.5)
    assert tripped is False
    assert reason == ""


def test_is_scanned_pdf_detection():
    assert is_scanned_pdf([]) is True
    assert is_scanned_pdf([(1, "Halaman kosong")]) is True
    assert is_scanned_pdf([(1, "A" * 120)]) is False


def test_guardrail_routes_multi_sop_comparison():
    ctx = SimpleNamespace(state={})
    node_input = {
        "query": "Penyusunan Rencana Strategis",
        "compare_targets": [
            {"kanwil": "Kanwil DKI Jakarta", "unit_kerja": "Bagian Tata Usaha dan Umum"},
            {"kanwil": "Kanwil Jambi", "unit_kerja": "Bagian Tata Usaha dan Umum"},
        ],
        "_decision_result": DecisionGuardrailResult(0.02, 0.95, 0.01),
    }
    event = asyncio.run(guardrail_and_route(ctx, node_input))
    assert event.actions.route == "retrieve"
    assert len(event.output["compare_targets"]) == 2
    assert event.output["compare_targets"][0]["kanwil"] == "DKI Jakarta"
    assert event.output["compare_targets"][1]["kanwil"] == "Jambi"


def test_verify_grounding_node_warns_when_low_score():
    ctx = SimpleNamespace(state={"_last_retrieved_context": '{"dokumen": {"judul_sop": "SOP Uji"}}'})
    with patch(
        "app.agent.evaluate_grounding_check",
        new=AsyncMock(return_value=GroundingCheckResult(is_grounded_prob=0.25)),
    ):
        event = asyncio.run(verify_grounding_node(ctx, "Klaim yang tidak ada di sumber."))
    assert event.output["grounded"] is False
    assert event.message is not None
    assert "Catatan Verifikasi" in str(event.message)


def test_verify_grounding_node_silent_when_grounded():
    ctx = SimpleNamespace(state={"_last_retrieved_context": '{"dokumen": {"judul_sop": "SOP Uji"}}'})
    with patch(
        "app.agent.evaluate_grounding_check",
        new=AsyncMock(return_value=GroundingCheckResult(is_grounded_prob=0.94)),
    ):
        event = asyncio.run(verify_grounding_node(ctx, "Jawaban sesuai sumber."))
    assert event.output["grounded"] is True


def test_alert_policy_json_valid():
    failure_policy = json.loads(Path("infra/alert_policy.json").read_text(encoding="utf-8"))
    assert failure_policy["enabled"] is True
    assert len(failure_policy["conditions"]) == 1
    assert "conditionThreshold" in failure_policy["conditions"][0]
    assert failure_policy["combiner"] == "OR"

    cb_policy = json.loads(Path("infra/alert_policy_circuit_breaker.json").read_text(encoding="utf-8"))
    assert cb_policy["enabled"] is True
    assert len(cb_policy["conditions"]) == 1
    assert "conditionMatchedLog" in cb_policy["conditions"][0]
    assert cb_policy["combiner"] == "OR"
