"""Jev 1.16 decision classifier client for KHP enum fields.

This service only posts raw OCR text and the fixed choice questions to the
OpenCode Go System One endpoint. It never logs raw certificate text or API keys.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from app.config import settings
from app.master_data import (
    FORM_OPTIONS,
    KHP_ACTIVITY_MASTER,
    KHP_ROLE_MASTER,
)
from app.services.field_extractor import ExtractedValue
from app.services.jev_questions import (
    JEV_QUESTIONS_COMPACT_V2,
    JEV_TINGKAT_LABELS,
)

logger = logging.getLogger(__name__)

JEV_FIELDS = (
    "tingkat",
    "jenis_penyelenggara",
    "jenis_kegiatan",
    "prestasi_partisipasi_jabatan",
)
_ALLOWED_LABELS: dict[str, tuple[str, ...]] = {
    "tingkat": JEV_TINGKAT_LABELS,
    "jenis_penyelenggara": tuple(FORM_OPTIONS["jenis_penyelenggara"]),
    "jenis_kegiatan": tuple(label for _, label, _ in KHP_ACTIVITY_MASTER),
    "prestasi_partisipasi_jabatan": tuple(label for _, label in KHP_ROLE_MASTER),
}
_DEFAULT_EXCHANGE_RATE_IDR = 17758.0
_USER_AGENT = "certificate-autofill-backend/1.0"


def _exchange_rate_idr() -> float:
    try:
        return float(
            os.getenv("EXCHANGE_RATE_IDR_PER_USD", str(_DEFAULT_EXCHANGE_RATE_IDR))
        )
    except ValueError:
        return _DEFAULT_EXCHANGE_RATE_IDR


def _redact(text: str, secret: str | None) -> str:
    if secret:
        return text.replace(secret, "[REDACTED_API_KEY]")
    return text


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _base_meta(*, model: str, status: str, **overrides: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "status": status,
        "jev_status": status,
        "model": model,
        "fallback_reason": None,
        "error": None,
        "error_type": None,
        "latency_s": 0.0,
        "prompt_tokens": 0,
        "candidates_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "cost_idr": 0.0,
        "calls_count": 0,
        "attempts": 0,
        "missing_fields": [],
        "predictions": {},
    }
    meta.update(overrides)
    return meta


def _log_telemetry(meta: dict[str, Any], level: int = logging.INFO) -> None:
    logger.log(
        level,
        (
            "Jev classifier status=%s model=%s fallback_reason=%s "
            "latency_s=%.4f attempts=%d prompt_tokens=%d candidates_tokens=%d "
            "total_tokens=%d cost_usd=%.6f cost_idr=%.2f missing_fields=%s"
        ),
        meta.get("status", "unknown"),
        meta.get("model", "unknown"),
        meta.get("fallback_reason"),
        float(meta.get("latency_s", 0.0) or 0.0),
        int(meta.get("attempts", 0) or 0),
        int(meta.get("prompt_tokens", 0) or 0),
        int(meta.get("candidates_tokens", 0) or 0),
        int(meta.get("total_tokens", 0) or 0),
        float(meta.get("cost_usd", 0.0) or 0.0),
        float(meta.get("cost_idr", 0.0) or 0.0),
        ",".join(meta.get("missing_fields") or []) or "-",
    )
    try:
        from app.services.metrics import LLM_COST_USD, LLM_TOKENS, STAGE_DURATION

        model_name = str(meta.get("model") or "unknown")
        status_name = str(meta.get("status") or "unknown")
        if int(meta.get("calls_count", 0) or 0) > 0:
            for token_type in ("prompt", "candidates"):
                count = int(meta.get(f"{token_type}_tokens", 0) or 0)
                if count > 0:
                    LLM_TOKENS.labels(model=model_name, token_type=token_type).inc(count)
            cost_usd = float(meta.get("cost_usd", 0.0) or 0.0)
            if cost_usd > 0:
                LLM_COST_USD.labels(model=model_name).inc(cost_usd)
        latency = float(meta.get("latency_s", 0.0) or 0.0)
        if latency > 0:
            STAGE_DURATION.labels(stage="llm_jev", status=status_name).observe(latency)
    except Exception as exc:
        logger.debug("Prometheus Jev metric skipped: %s", exc)


def _parse_response(
    body: Any,
) -> tuple[dict[str, ExtractedValue], dict[str, Any], list[str], dict[str, Any]]:
    answers = body.get("answers") if isinstance(body, dict) else None
    results: dict[str, ExtractedValue] = {}
    predictions: dict[str, Any] = {}
    missing: list[str] = []
    for field, labels in _ALLOWED_LABELS.items():
        item = answers.get(field) if isinstance(answers, dict) else None
        if not isinstance(item, dict):
            missing.append(field)
            continue
        choice = item.get("choice")
        if choice not in labels:
            missing.append(field)
            continue
        confidence = min(1.0, _safe_float(item.get("confidence")))
        results[field] = ExtractedValue(str(choice), confidence, "jev_llm")
        predictions[field] = {
            "choice": str(choice),
            "confidence": confidence,
        }

    usage = body.get("usage") if isinstance(body, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    opencode = usage.get("opencode") if isinstance(usage.get("opencode"), dict) else {}
    prompt_tokens = _safe_int(usage.get("input_tokens"))
    candidates_tokens = _safe_int(usage.get("output_tokens"))
    cost_usd = _safe_float(opencode.get("list_cost") or usage.get("cost"))
    meta_usage = {
        "prompt_tokens": prompt_tokens,
        "candidates_tokens": candidates_tokens,
        "total_tokens": prompt_tokens + candidates_tokens,
        "cost_usd": round(cost_usd, 6),
        "cost_idr": round(cost_usd * _exchange_rate_idr(), 2),
    }
    return results, meta_usage, missing, predictions


def classify_fields(
    raw_text: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    timeout_s: float | None = None,
) -> tuple[dict[str, ExtractedValue] | None, dict[str, Any]]:
    """Classify four KHP enum fields using Jev; never raises on transport errors."""
    target_model = model or settings.opencode_go_model
    effective_key = api_key or settings.opencode_go_api_key
    started = time.perf_counter()
    if not effective_key:
        meta = _base_meta(
            model=target_model,
            status="skipped",
            fallback_reason="missing_api_key",
            error="OPENCODE_GO_API_KEY tidak dikonfigurasi",
            error_type="MissingApiKey",
        )
        _log_telemetry(meta, logging.WARNING)
        return None, meta
    if not raw_text or not raw_text.strip():
        meta = _base_meta(
            model=target_model,
            status="skipped",
            fallback_reason="empty_input",
            error_type="EmptyInput",
        )
        _log_telemetry(meta, logging.WARNING)
        return None, meta

    payload = {
        "model": target_model,
        "state": raw_text,
        "questions": JEV_QUESTIONS_COMPACT_V2,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    effective_timeout = settings.jev_timeout_seconds if timeout_s is None else timeout_s
    max_retries = max(0, int(settings.jev_max_retries))
    session_id = str(uuid.uuid4())
    deadline = started + effective_timeout
    attempts = 0
    body: Any = None
    last_error: str | None = None
    error_type: str | None = None

    for attempt in range(max_retries + 1):
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            error_type = error_type or "timeout"
            break
        attempts += 1
        request = urllib.request.Request(
            settings.opencode_go_base_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {effective_key}",
                "User-Agent": _USER_AGENT,
                "x-opencode-session": session_id,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=remaining) as response:
                response_body = response.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(response_body)
            except json.JSONDecodeError as exc:
                last_error = _redact(
                    f"invalid_json: {exc}", effective_key
                )
                error_type = "invalid_json"
                break
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            last_error = _redact(f"HTTP {exc.code}: {detail}", effective_key)
            error_type = "rate_limited" if exc.code == 429 else "http_error"
            if exc.code not in (429, 500, 502, 503, 504) or attempt >= max_retries:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = _redact(f"{type(exc).__name__}: {exc}", effective_key)
            error_type = (
                "timeout"
                if isinstance(exc, (TimeoutError, socket.timeout))
                else "network_error"
            )
            if attempt >= max_retries:
                break
        if attempt < max_retries:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            time.sleep(min(0.5 * (attempt + 1), remaining))

    latency_s = time.perf_counter() - started
    if body is None:
        meta = _base_meta(
            model=target_model,
            status="error",
            fallback_reason=error_type or "jev_error",
            error=last_error,
            error_type=error_type or "JevError",
            latency_s=round(latency_s, 4),
            calls_count=attempts,
            attempts=attempts,
        )
        _log_telemetry(meta, logging.WARNING)
        return None, meta

    results, usage_meta, missing, predictions = _parse_response(body)
    status = "success" if len(results) == len(JEV_FIELDS) else (
        "partial" if results else "error"
    )
    fallback_reason = None if status == "success" else (
        "missing_answers" if not results else "partial_answers"
    )
    meta = _base_meta(
        model=target_model,
        status=status,
        fallback_reason=fallback_reason,
        error=None if results else "Jev returned no valid answers",
        error_type=None if results else "InvalidResponse",
        latency_s=round(latency_s, 4),
        calls_count=attempts,
        attempts=attempts,
        missing_fields=missing,
        predictions=predictions,
        **usage_meta,
    )
    _log_telemetry(meta, logging.INFO if results else logging.WARNING)
    return (results or None), meta
