"""Calibrated guardrail classifier using google.adk.labs.classifiers (GeminiDecisionsClassifier)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from dotenv import load_dotenv
from google.adk.labs.classifiers import Binary, BinaryAnswer, GeminiDecisionsClassifier

load_dotenv()

logger = logging.getLogger(__name__)

DECISION_MODEL = "gemini-decision-2"
OUT_OF_SCOPE_THRESHOLD = 0.70
RESET_SCOPE_THRESHOLD = 0.75
GROUNDING_THRESHOLD = 0.50

GUARDRAIL_QUESTIONS = {
    "is_out_of_scope": Binary(
        instructions=(
            "Apakah pertanyaan ini jelas berada di luar cakupan SOP internal "
            "Kementerian Hukum RI (misalnya pengajuan visa wisata ke luar negeri, "
            "cuaca, pemesanan tiket, resep makanan, atau topik umum non-SOP)?"
        )
    ),
    "has_kanwil_or_unit": Binary(
        instructions=(
            "Apakah pertanyaan ini menyebutkan secara eksplisit nama Kantor Wilayah "
            "(Kanwil), Divisi, Bagian, atau Unit Pelaksana Teknis (UPT)?"
        )
    ),
    "reset_scope": Binary(
        instructions=(
            "Apakah pengguna secara eksplisit meminta menghapus, mereset, atau "
            "mengosongkan pilihan Kanwil/unit kerja dari percakapan sebelumnya?"
        )
    ),
}

GROUNDING_QUESTIONS = {
    "is_grounded": Binary(
        instructions=(
            "Apakah seluruh klaim prosedural, nomor SOP, SLA, dan sitasi pada "
            "draf jawaban didukung oleh dokumen sumber SOP yang diberikan tanpa mengarang fakta?"
        )
    ),
}


@dataclass(frozen=True)
class GroundingCheckResult:
    is_grounded_prob: float
    error: str | None = None

    @property
    def is_grounded(self) -> bool:
        return self.is_grounded_prob >= GROUNDING_THRESHOLD


@dataclass(frozen=True)
class DecisionGuardrailResult:
    is_out_of_scope_prob: float
    has_scope_prob: float
    reset_scope_prob: float
    error: str | None = None

    @property
    def is_out_of_scope(self) -> bool:
        return self.is_out_of_scope_prob >= OUT_OF_SCOPE_THRESHOLD

    @property
    def reset_scope(self) -> bool:
        return self.reset_scope_prob >= RESET_SCOPE_THRESHOLD


_classifier: GeminiDecisionsClassifier | None = None


def _get_classifier() -> GeminiDecisionsClassifier:
    global _classifier
    if _classifier is None:
        project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        location = os.getenv("GOOGLE_CLOUD_LOCATION", "global").strip() or "global"
        api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if api_key and os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() not in ("true", "1"):
            _classifier = GeminiDecisionsClassifier(
                model=DECISION_MODEL,
                api_key=api_key,
            )
        else:
            _classifier = GeminiDecisionsClassifier(
                model=DECISION_MODEL,
                vertexai=True,
                project=project,
                location=location,
            )
    return _classifier


def _extract_binary_prob(answer: Any) -> float:
    if isinstance(answer, BinaryAnswer):
        return float(answer.probability)
    if isinstance(answer, dict):
        return float(answer.get("probability", answer.get("confidence", 0.0)) or 0.0)
    return float(getattr(answer, "probability", getattr(answer, "confidence", 0.0)) or 0.0)


async def evaluate_request_guardrail(
    text: str,
    classifier: GeminiDecisionsClassifier | None = None,
) -> DecisionGuardrailResult:
    """Evaluate guardrail questions using ADK GeminiDecisionsClassifier (0 output tokens)."""
    clean_text = (text or "").strip()
    if not clean_text:
        return DecisionGuardrailResult(0.0, 0.0, 0.0)

    try:
        clf = classifier or _get_classifier()
        response = await clf.classify(
            input=clean_text,
            questions=GUARDRAIL_QUESTIONS,
        )
        answers = response.answers or {}
        return DecisionGuardrailResult(
            is_out_of_scope_prob=_extract_binary_prob(answers.get("is_out_of_scope")),
            has_scope_prob=_extract_binary_prob(answers.get("has_kanwil_or_unit")),
            reset_scope_prob=_extract_binary_prob(answers.get("reset_scope")),
        )
    except Exception as exc:
        logger.warning("GeminiDecisionsClassifier gagal (fallback ke ekstraksi terstruktur): %s", exc)
        return DecisionGuardrailResult(0.0, 0.0, 0.0, error=str(exc))


async def evaluate_grounding_check(
    source_context: str,
    draft_answer: str,
    classifier: GeminiDecisionsClassifier | None = None,
) -> GroundingCheckResult:
    """Verify answer grounding against retrieved SOP context with GeminiDecisionsClassifier (0 output tokens)."""
    ctx_clean = (source_context or "").strip()
    ans_clean = (draft_answer or "").strip()
    if not ctx_clean or not ans_clean:
        return GroundingCheckResult(0.0)

    combined = f"=== SUMBER DOKUMEN SOP ===\n{ctx_clean[:12000]}\n\n=== DRAF JAWABAN ===\n{ans_clean[:4000]}"
    try:
        clf = classifier or _get_classifier()
        response = await clf.classify(
            input=combined,
            questions=GROUNDING_QUESTIONS,
        )
        answers = response.answers or {}
        return GroundingCheckResult(
            is_grounded_prob=_extract_binary_prob(answers.get("is_grounded")),
        )
    except Exception as exc:
        logger.warning("Verifikasi grounding GeminiDecisionsClassifier gagal (dilewati): %s", exc)
        return GroundingCheckResult(1.0, error=str(exc))
