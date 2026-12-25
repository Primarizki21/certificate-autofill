import logging
import time
from dataclasses import dataclass, field
from typing import Any
from app.config import settings
from app.services.field_extractor import ExtractedValue, extract_certificate_fields
from app.services.form_mapper import map_fields_to_form
from app.services.jev_circuit import JEV_CIRCUIT
from app.services.ocr_fallback import extract_text_with_ocr
from app.services.organizer_boundary import apply_organizer_boundary
from app.services.pdf_fast_path import extract_text_with_pymupdf
from app.services.semantic_review import (
    SemanticReviewAnnotation,
    build_semantic_review,
    merge_semantic_reviews,
)
from app.services.title_boundary import apply_title_boundary

logger = logging.getLogger(__name__)



@dataclass
class PipelineResult:
    parser_engine: str
    raw_text: str
    raw_markdown: str | None
    raw_json: dict[str, Any] | None
    mapped_fields: dict
    review_annotations: dict[str, SemanticReviewAnnotation] = field(
        default_factory=dict
    )
    master_resolution: dict[str, Any] | None = None
    jev_meta: dict[str, Any] | None = None

def _build_semantic_review(
    raw_text: str,
    fields: dict[str, Any],
) -> dict[str, SemanticReviewAnnotation]:
    if settings.enable_khp_master_staging:
        from app.master_data import KHP_TINGKAT_LABELS

        return build_semantic_review(
            raw_text,
            fields,
            valid_tingkat_options=KHP_TINGKAT_LABELS,
        )
    return build_semantic_review(raw_text, fields)

def _disabled_gemini_meta() -> dict[str, Any]:
    return {
        "status": "disabled",
        "gemini_status": "disabled",
        "model": settings.google_gemini_model,
        "fallback_reason": "feature_disabled",
        "error_fallback": True,
        "error": None,
        "error_type": None,
        "latency_s": 0.0,
        "prompt_tokens": 0,
        "candidates_tokens": 0,
        "cached_tokens": 0,
        "thoughts_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "cost_idr": 0.0,
        "calls_count": 0,
        "web_search_queries": [],
        "calls_details": [],
    }


def _complete_gemini_meta(
    meta: dict[str, Any] | None,
    *,
    model: str,
    extracted_available: bool,
) -> dict[str, Any]:
    provided = dict(meta or {})
    completed = _disabled_gemini_meta()
    completed.update(provided)
    status = str(
        provided.get("status")
        or ("success" if extracted_available else "error")
    )
    if status == "success" and not extracted_available:
        status = "error"
    fallback_reason = provided.get("fallback_reason")
    if status != "success" and not fallback_reason:
        fallback_reason = "gemini_error"
    completed.update(
        {
            "status": status,
            "gemini_status": status,
            "model": completed.get("model") or model,
            "fallback_reason": fallback_reason,
            "error_fallback": status != "success",
        }
    )
    if "calls_count" not in provided:
        completed["calls_count"] = 1 if status in {"success", "error"} else 0
    if not isinstance(completed.get("web_search_queries"), list):
        completed["web_search_queries"] = []
    if not isinstance(completed.get("calls_details"), list):
        completed["calls_details"] = []
    return completed


def _log_gemini_fallback(meta: dict[str, Any], offline_engine: str) -> None:
    logger.info(
        (
            "Gemini fallback status=%s model=%s fallback_reason=%s "
            "offline_engine=%s latency_s=%.4f calls_count=%d "
            "prompt_tokens=%d candidates_tokens=%d cached_tokens=%d "
            "thoughts_tokens=%d total_tokens=%d cost_usd=%.6f cost_idr=%.2f"
        ),
        meta.get("status", "unknown"),
        meta.get("model", "unknown"),
        meta.get("fallback_reason"),
        offline_engine,
        float(meta.get("latency_s", 0.0) or 0.0),
        int(meta.get("calls_count", 0) or 0),
        int(meta.get("prompt_tokens", 0) or 0),
        int(meta.get("candidates_tokens", 0) or 0),
        int(meta.get("cached_tokens", 0) or 0),
        int(meta.get("thoughts_tokens", 0) or 0),
        int(meta.get("total_tokens", 0) or 0),
        float(meta.get("cost_usd", 0.0) or 0.0),
        float(meta.get("cost_idr", 0.0) or 0.0),
    )


def _jev_exception_meta(exc: Exception) -> dict[str, Any]:
    return {
        "status": "error",
        "jev_status": "error",
        "fallback_reason": "jev_exception",
        "error": type(exc).__name__,
        "error_type": type(exc).__name__,
    }


def _jev_unavailable_meta(reason: str) -> dict[str, Any]:
    return {
        "status": "skipped",
        "jev_status": "skipped",
        "model": settings.opencode_go_model,
        "fallback_reason": reason,
        "error": None,
        "error_type": None,
        "latency_s": 0.0,
        "calls_count": 0,
        "applied_fields": [],
    }


def _apply_jev_fields(
    extracted: dict[str, ExtractedValue],
    jev_fields: dict[str, ExtractedValue] | None,
) -> list[str]:
    applied: list[str] = []
    for field_name in (
        "tingkat",
        "jenis_penyelenggara",
        "jenis_kegiatan",
        "prestasi_partisipasi_jabatan",
    ):
        value = (jev_fields or {}).get(field_name)
        if value is not None and value.value:
            extracted[field_name] = value
            applied.append(field_name)
    return applied


def _log_jev_shadow(
    jev_fields: dict[str, ExtractedValue] | None,
    jev_meta: dict[str, Any] | None,
    mapped: dict[str, ExtractedValue],
) -> None:
    comparison: dict[str, Any] = {}
    for field_name in (
        "tingkat",
        "jenis_penyelenggara",
        "jenis_kegiatan",
        "prestasi_partisipasi_jabatan",
    ):
        jev = (jev_fields or {}).get(field_name)
        current = mapped.get(field_name)
        current_value = current.value if current is not None else None
        jev_value = jev.value if jev is not None else None
        comparison[field_name] = {
            "jev": jev_value,
            "current": current_value,
            "match": jev_value == current_value,
            "jev_confidence": jev.confidence if jev is not None else None,
        }
    logger.info(
        "Jev shadow status=%s model=%s latency_s=%.4f comparison=%s",
        (jev_meta or {}).get("status"),
        (jev_meta or {}).get("model"),
        float((jev_meta or {}).get("latency_s", 0.0) or 0.0),
        comparison,
    )


def run_extraction_pipeline(
    pdf_bytes: bytes,
    tahun_akademik: str,
    bukti_fisik: str,
) -> PipelineResult:
    t_start = time.perf_counter()
    is_image = (
        pdf_bytes.startswith(b"\xff\xd8\xff")
        or pdf_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(pdf_bytes) >= 12 and pdf_bytes.startswith(b"RIFF") and pdf_bytes[8:12] == b"WEBP")
    )
    t_fast = time.perf_counter()
    fast = extract_text_with_pymupdf(pdf_bytes)
    raw_text = fast.text
    try:
        from app.services.metrics import STAGE_DURATION

        STAGE_DURATION.labels(stage="fast_path", status="success").observe(
            time.perf_counter() - t_fast
        )
    except Exception as exc:
        logger.debug("Prometheus fast_path metric skipped: %s", exc)
    parser_engine = "image_ocr" if is_image else "pymupdf_fast_path"
    raw_markdown = None
    raw_json: dict[str, Any] | None = None
    review_annotations: dict[str, SemanticReviewAnnotation] = {}
    master_resolution: dict[str, Any] | None = None

    extracted = extract_certificate_fields(raw_text)
    date_missing = not (
        extracted.get("waktu_mulai_pelaksanaan")
        and extracted["waktu_mulai_pelaksanaan"].value
        and extracted.get("waktu_selesai_pelaksanaan")
        and extracted["waktu_selesai_pelaksanaan"].value
    )
    sparse_fast_text = sum(1 for line in raw_text.splitlines() if line.strip()) < 5
    should_run_ocr = settings.enable_ocr_fallback and (
        is_image
        or len(raw_text.strip()) < settings.min_text_length
        or sparse_fast_text
        or date_missing
    )
    if should_run_ocr:
        t_ocr = time.perf_counter()
        ocr_text = extract_text_with_ocr(pdf_bytes)
        try:
            from app.services.metrics import STAGE_DURATION

            STAGE_DURATION.labels(
                stage="ocr", status="success" if ocr_text.strip() else "empty"
            ).observe(time.perf_counter() - t_ocr)
        except Exception as exc:
            logger.debug("Prometheus ocr metric skipped: %s", exc)
        if ocr_text.strip():
            raw_text = f"{raw_text}\n{ocr_text}".strip()
            if is_image:
                active_ocr = settings.primary_ocr_engine if settings.enable_indra_ocr else "rapid_tesseract"
                parser_engine = f"image_ocr_{active_ocr}"
            else:
                parser_engine = (
                    "ocr_fallback"
                    if len(raw_text.strip()) < settings.min_text_length
                    else f"{parser_engine}+ocr_date_check"
                )
            extracted = extract_certificate_fields(raw_text)

    jev_mode = settings.jev_classifier_mode.strip().lower()
    if jev_mode not in {"off", "shadow", "primary"}:
        logger.warning(
            "Invalid JEV_CLASSIFIER_MODE=%s; falling back to off",
            settings.jev_classifier_mode,
        )
        jev_mode = "off"
    should_call_gemini = settings.enable_tesseract_gemini
    should_call_jev = jev_mode != "off"
    gemini_extracted = None
    gemini_call_meta: dict[str, Any] | None = None
    jev_fields: dict[str, ExtractedValue] | None = None
    jev_meta: dict[str, Any] | None = None
    gemini_prompt_variant = "8f"
    jev_parallel_allowed = should_call_jev
    if should_call_gemini and jev_mode == "primary":
        jev_parallel_allowed, jev_block_reason = JEV_CIRCUIT.should_attempt(
            key_configured=bool(settings.opencode_go_api_key),
            cooldown_seconds=settings.jev_circuit_cooldown_seconds,
        )
        if not jev_parallel_allowed:
            jev_meta = _jev_unavailable_meta(jev_block_reason or "circuit_open")
            logger.info("Jev unavailable (%s); routing Gemini 8F", jev_block_reason)
    if should_call_gemini and should_call_jev and jev_parallel_allowed:
        from concurrent.futures import ThreadPoolExecutor
        from app.services.gemini_extractor import extract_fields_with_gemini
        from app.services.jev_classifier import classify_fields

        gemini_kwargs: dict[str, Any] = {}
        if jev_mode == "primary":
            gemini_kwargs = {
                "include_jenis_penyelenggara": False,
                "include_tingkat": False,
            }
            gemini_prompt_variant = "6f"
        with ThreadPoolExecutor(max_workers=2) as pool:
            gemini_future = pool.submit(
                extract_fields_with_gemini, raw_text, **gemini_kwargs
            )
            jev_future = pool.submit(classify_fields, raw_text)
            try:
                gemini_extracted, gemini_call_meta = gemini_future.result()
            except Exception as exc:
                logger.exception("Gemini extraction call failed")
                gemini_extracted, gemini_call_meta = None, None
            try:
                jev_fields, jev_meta = jev_future.result()
            except Exception as exc:
                logger.exception("Jev classifier call failed")
                jev_fields, jev_meta = None, _jev_exception_meta(exc)
        if jev_mode == "primary":
            jev_status = str((jev_meta or {}).get("status") or "error")
            if jev_status != "skipped":
                JEV_CIRCUIT.record_result(
                    success=jev_status == "success",
                    failure_threshold=settings.jev_circuit_failure_threshold,
                    cooldown_seconds=settings.jev_circuit_cooldown_seconds,
                )
    elif should_call_gemini:
        from app.services.gemini_extractor import extract_fields_with_gemini

        try:
            gemini_extracted, gemini_call_meta = extract_fields_with_gemini(raw_text)
        except Exception:
            logger.exception("Gemini extraction call failed")
            gemini_extracted, gemini_call_meta = None, None
    elif should_call_jev:
        from app.services.jev_classifier import classify_fields

        try:
            jev_fields, jev_meta = classify_fields(raw_text)
        except Exception as exc:
            logger.exception("Jev classifier call failed")
            jev_fields, jev_meta = None, _jev_exception_meta(exc)

    gemini_used = False
    gemini_meta = _disabled_gemini_meta()
    raw_json = gemini_meta
    if should_call_gemini:
        gemini_meta = _complete_gemini_meta(
            gemini_call_meta,
            model=settings.google_gemini_model,
            extracted_available=gemini_extracted is not None,
        )
        gemini_meta["prompt_variant"] = gemini_prompt_variant
        raw_json = gemini_meta
        if gemini_extracted is not None:
            review_annotations = _build_semantic_review(raw_text, gemini_extracted)
            extracted = gemini_extracted
            parser_engine = f"{parser_engine}+{gemini_meta.get('model', 'gemini')}"
            gemini_used = True

    if not gemini_used:
        offline_engine = "offline_rules"
        if settings.enable_combined_v4_2:
            from app.services.combined_extractor import apply_combined_v4_2

            extracted = apply_combined_v4_2(extracted, raw_text)
            parser_engine = f"{parser_engine}+combined_v4_2"
            offline_engine = "combined_v4_2"
        elif settings.enable_organizer_normalization:
            from app.services.organizer_normalize import normalize_nomor, normalize_organizer
            from app.services.organizer_v2 import extract_organizer_v2

            v2_org = extract_organizer_v2(raw_text)
            if v2_org:
                extracted["penyelenggara_kegiatan"] = ExtractedValue(
                    v2_org, 0.84, "organizer_v2"
                )
            norm_org = normalize_organizer(
                extracted.get("penyelenggara_kegiatan").value, raw_text
            )
            if norm_org:
                extracted["penyelenggara_kegiatan"] = ExtractedValue(
                    norm_org, 0.84, "organizer_v2"
                )
            norm_nomor = normalize_nomor(raw_text)
            if norm_nomor:
                extracted["nomor_bukti_fisik_nomor_sertifikasi"] = ExtractedValue(
                    norm_nomor, 0.95, "regex_certificate_number"
                )

        gemini_meta["fallback_engine"] = offline_engine
        gemini_meta["fallback_used"] = True
        raw_json = gemini_meta
        _log_gemini_fallback(gemini_meta, offline_engine)
    if gemini_used:
        title = extracted.get("nama_kegiatan_sertifikasi")
        if title is not None:
            title_boundary = apply_title_boundary(raw_text, title.value)
            if title_boundary.changed:
                extracted["nama_kegiatan_sertifikasi"] = ExtractedValue(
                    title_boundary.value,
                    title_boundary.confidence,
                    "title_boundary",
                )

        organizer = extracted.get("penyelenggara_kegiatan")
        if organizer is not None:
            organizer_boundary = apply_organizer_boundary(raw_text, organizer.value)
            if organizer_boundary.changed:
                extracted["penyelenggara_kegiatan"] = ExtractedValue(
                    organizer_boundary.value,
                    organizer_boundary.confidence,
                    "organizer_boundary",
                )

    if jev_mode == "primary" and jev_fields:
        applied_jev_fields = _apply_jev_fields(extracted, jev_fields)
        if applied_jev_fields:
            parser_engine = f"{parser_engine}+jev_llm"
            if jev_meta is not None:
                jev_meta["applied_fields"] = applied_jev_fields
    elif jev_mode == "shadow" and jev_meta is not None:
        jev_meta["applied_fields"] = []

    mapped = map_fields_to_form(
        extracted, tahun_akademik=tahun_akademik, bukti_fisik=bukti_fisik
    )

    if settings.enable_khp_master_staging:
        from app.services.khp_master_staging import (
            apply_khp_master_mapping,
            resolve_khp_master_fields,
        )

        staging_fields = dict(extracted)
        staging_fields.update(mapped)
        resolution = resolve_khp_master_fields(raw_text, staging_fields)
        mapped = apply_khp_master_mapping(mapped, resolution)
        master_resolution = resolution.as_dict()
        parser_engine = f"{parser_engine}+khp_master_staging"
        if resolution.status != "resolved":
            existing = review_annotations.get("tingkat")
            existing_reasons = existing.reasons if existing else ()
            review_annotations["tingkat"] = SemanticReviewAnnotation(
                True,
                tuple(
                    dict.fromkeys(
                        (*existing_reasons, "khp_master_resolution_pending")
                    )
                ),
            )

    if jev_mode == "shadow" and jev_meta is not None:
        _log_jev_shadow(jev_fields, jev_meta, mapped)
    if jev_meta is not None:
        jev_meta["mode"] = jev_mode

    review_annotations = merge_semantic_reviews(
        review_annotations,
        _build_semantic_review(raw_text, mapped),
    )
    try:
        from app.services.metrics import EXTRACTION_ROUTE, STAGE_DURATION

        engine_label = "gemini" if gemini_used else (
            offline_engine if "offline_engine" in locals() else "offline_rules"
        )
        EXTRACTION_ROUTE.labels(engine=engine_label, status="success").inc()
        STAGE_DURATION.labels(stage="pipeline_total", status="success").observe(
            time.perf_counter() - t_start
        )
    except Exception as exc:
        logger.debug("Prometheus pipeline_total metric skipped: %s", exc)
    return PipelineResult(
        parser_engine=parser_engine,
        raw_text=raw_text,
        raw_markdown=raw_markdown,
        raw_json=raw_json,
        mapped_fields=mapped,
        review_annotations=review_annotations,
        master_resolution=master_resolution,
        jev_meta=jev_meta,
    )
