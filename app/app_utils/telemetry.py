"""OpenTelemetry OTLP exporter setup for sending google-adk traces to MLflow."""

from __future__ import annotations

import logging
import os
from urllib.parse import unquote

import requests
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logger = logging.getLogger(__name__)

_CONFIGURED = False


def _parse_otlp_headers(raw: str) -> dict[str, str]:
    """Parse W3C/OTEL header string 'k1=v1,k2=v2' into a dict."""
    headers: dict[str, str] = {}
    if not raw:
        return headers
    for pair in raw.split(","):
        item = pair.strip()
        if not item or "=" not in item:
            continue
        key, value = item.split("=", 1)
        headers[key.strip()] = unquote(value.strip())
    return headers


def _resolve_mlflow_experiment_id(
    tracking_uri: str,
    experiment_name: str,
    auth_headers: dict[str, str],
) -> str | None:
    """Resolve (or create) an MLflow experiment by name via REST API."""
    base = tracking_uri.rstrip("/")
    req_headers = {
        k: v for k, v in auth_headers.items() if k.lower() != "x-mlflow-experiment-id"
    }
    try:
        resp = requests.get(
            f"{base}/api/2.0/mlflow/experiments/get-by-name",
            params={"experiment_name": experiment_name},
            headers=req_headers,
            timeout=5,
        )
        if resp.status_code == 200:
            return resp.json().get("experiment", {}).get("experiment_id")

        if resp.status_code == 404 or "RESOURCE_DOES_NOT_EXIST" in resp.text:
            create_resp = requests.post(
                f"{base}/api/2.0/mlflow/experiments/create",
                json={"name": experiment_name},
                headers=req_headers,
                timeout=5,
            )
            if create_resp.status_code == 200:
                return create_resp.json().get("experiment_id")
            logger.warning(
                "Gagal membuat eksperimen MLflow '%s' (HTTP %s): %s",
                experiment_name,
                create_resp.status_code,
                create_resp.text[:200],
            )
        else:
            logger.warning(
                "Gagal mengambil eksperimen MLflow '%s' (HTTP %s): %s",
                experiment_name,
                resp.status_code,
                resp.text[:200],
            )
    except Exception as exc:
        logger.warning(
            "Tidak dapat menghubungi MLflow REST API (%s): %s",
            base,
            exc,
        )
    return None


def setup_mlflow_otlp_tracing(service_name: str = "kemenkum-sop-rag-agent") -> bool:
    """Configure OTLP HTTP span export to MLflow if configured via env vars.

    Returns True if an exporter was attached, False otherwise.
    Safe to call multiple times (idempotent).
    """
    global _CONFIGURED
    if _CONFIGURED:
        return True

    tracking_uri = os.getenv("MLFLOW_TRACKING_URI", "").strip()
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if not endpoint and tracking_uri:
        endpoint = f"{tracking_uri.rstrip('/')}/v1/traces"

    if not endpoint:
        return False

    headers = _parse_otlp_headers(os.getenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", ""))
    experiment_name = os.getenv("MLFLOW_EXPERIMENT_NAME", "kemenkum-sop-rag").strip()

    has_exp_header = any(k.lower() == "x-mlflow-experiment-id" for k in headers)
    if not has_exp_header and tracking_uri and experiment_name:
        exp_id = _resolve_mlflow_experiment_id(tracking_uri, experiment_name, headers)
        if exp_id:
            headers["x-mlflow-experiment-id"] = str(exp_id)
            logger.info(
                "MLflow OTLP tracing diarahkan ke eksperimen '%s' (id=%s).",
                experiment_name,
                exp_id,
            )

    exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers or None)
    processor = BatchSpanProcessor(exporter)

    current_provider = trace.get_tracer_provider()
    if hasattr(current_provider, "add_span_processor"):
        current_provider.add_span_processor(processor)
    else:
        resource = Resource.create({"service.name": service_name})
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(processor)
        trace.set_tracer_provider(provider)

    _CONFIGURED = True
    logger.info("MLflow OTLP tracing aktif -> %s", endpoint)
    return True
