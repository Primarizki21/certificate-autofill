from __future__ import annotations

import dataclasses

import pytest

from app.config import settings
from app.services.extraction_pipeline import run_extraction_pipeline
from app.services.field_extractor import ExtractedValue
from app.services.form_mapper import map_fields_to_form
from app.services.jev_circuit import JEV_CIRCUIT, JevCircuitBreaker
from app.services.khp_master_staging import apply_khp_master_mapping, resolve_khp_master_fields


@pytest.fixture(autouse=True)
def _reset_jev_circuit():
    JEV_CIRCUIT.reset()
    yield
    JEV_CIRCUIT.reset()


class _FastPath:
    def __init__(self, text: str) -> None:
        self.text = text


def _settings(**overrides):
    values = {
        "enable_ocr_fallback": False,
        "enable_tesseract_gemini": False,
        "enable_khp_master_staging": False,
        "enable_combined_v4_2": False,
        "jev_classifier_mode": "off",
        "opencode_go_api_key": "test-key",
    }
    values.update(overrides)
    return dataclasses.replace(settings, **values)


def _jev_fields():
    return {
        "tingkat": ExtractedValue("Internasional", 0.91, "jev_llm"),
        "jenis_penyelenggara": ExtractedValue("Kementerian Negara", 0.91, "jev_llm"),
        "jenis_kegiatan": ExtractedValue("PKKMB", 0.91, "jev_llm"),
        "prestasi_partisipasi_jabatan": ExtractedValue("Peserta", 0.91, "jev_llm"),
    }


def _patch_fast_path(monkeypatch, text: str) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.extract_text_with_pymupdf",
        lambda pdf_bytes: _FastPath(text),
    )


def test_pipeline_off_does_not_call_jev(monkeypatch) -> None:
    monkeypatch.setattr("app.services.extraction_pipeline.settings", _settings())
    _patch_fast_path(monkeypatch, "SERTIFIKAT SEMINAR NASIONAL 2024")
    called = {"count": 0}

    def fake_classify(raw_text):
        called["count"] += 1
        return _jev_fields(), {"status": "success"}

    monkeypatch.setattr("app.services.jev_classifier.classify_fields", fake_classify)

    result = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert called["count"] == 0
    assert result.jev_meta is None


def test_pipeline_shadow_keeps_output_identical(monkeypatch) -> None:
    text = "SERTIFIKAT PANITIA NASIONAL 2024"
    _patch_fast_path(monkeypatch, text)

    monkeypatch.setattr("app.services.extraction_pipeline.settings", _settings())
    baseline = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")
    baseline_values = {
        key: (value.value, value.source, value.confidence)
        for key, value in baseline.mapped_fields.items()
    }

    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(jev_classifier_mode="shadow"),
    )
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields",
        lambda raw_text: (_jev_fields(), {"status": "success", "model": "jev-1.16", "latency_s": 0.01}),
    )
    shadow = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    shadow_values = {
        key: (value.value, value.source, value.confidence)
        for key, value in shadow.mapped_fields.items()
    }
    assert shadow_values == baseline_values
    assert shadow.jev_meta is not None
    assert shadow.jev_meta["mode"] == "shadow"
    assert shadow.jev_meta["applied_fields"] == []
    assert "jev_llm" not in shadow.parser_engine


def test_pipeline_primary_applies_four_jev_fields(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(jev_classifier_mode="primary"),
    )
    _patch_fast_path(monkeypatch, "SERTIFIKAT PANITIA NASIONAL 2024")
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields",
        lambda raw_text: (_jev_fields(), {"status": "success", "model": "jev-1.16"}),
    )

    result = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert result.mapped_fields["tingkat"].value == "Internasional"
    assert result.mapped_fields["jenis_penyelenggara"].value == "Kementerian Negara"
    assert result.mapped_fields["jenis_kegiatan"].value == "PKKMB"
    assert result.mapped_fields["prestasi_partisipasi_jabatan"].value == "Peserta"
    assert result.mapped_fields["kelompok_kegiatan"].value == "Kegiatan Wajib Universitas"
    assert result.mapped_fields["jenis_kegiatan"].source == "jev_llm"
    assert "+jev_llm" in result.parser_engine
    assert result.jev_meta is not None
    assert set(result.jev_meta["applied_fields"]) == {
        "tingkat",
        "jenis_penyelenggara",
        "jenis_kegiatan",
        "prestasi_partisipasi_jabatan",
    }


def test_pipeline_primary_parallel_with_gemini_preserves_factual(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(enable_tesseract_gemini=True, jev_classifier_mode="primary"),
    )
    _patch_fast_path(monkeypatch, "SERTIFIKAT SEMINAR NASIONAL 2024")
    gemini_fields = {
        "full_text": ExtractedValue("SERTIFIKAT SEMINAR NASIONAL 2024", 1.0, "gemini_llm"),
        "nama_kegiatan_sertifikasi": ExtractedValue("Seminar Nasional", 0.90, "gemini_llm"),
        "nomor_bukti_fisik_nomor_sertifikasi": ExtractedValue("123/UN3/2024", 0.90, "gemini_llm"),
        "penyelenggara_kegiatan": ExtractedValue("BEM FTMM", 0.90, "gemini_llm"),
        "tingkat": ExtractedValue("Nasional", 0.90, "gemini_llm"),
        "jenis_penyelenggara": ExtractedValue("PTN di Indonesia", 0.90, "gemini_llm"),
        "raw_role": ExtractedValue("Peserta", 0.90, "gemini_llm"),
    }
    gemini_calls: list[dict[str, object]] = []

    def fake_gemini(raw_text, **kwargs):
        gemini_calls.append(kwargs)
        return (
            gemini_fields,
            {"status": "success", "model": "gemini-3.1-flash-lite", "latency_s": 0.01},
        )

    monkeypatch.setattr(
        "app.services.gemini_extractor.extract_fields_with_gemini",
        fake_gemini,
    )
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields",
        lambda raw_text: (_jev_fields(), {"status": "success", "model": "jev-1.16"}),
    )

    result = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert result.mapped_fields["nama_kegiatan_sertifikasi"].value == "Seminar Nasional"
    assert result.mapped_fields["penyelenggara_kegiatan"].value == "BEM FTMM"
    assert result.mapped_fields["tingkat"].value == "Internasional"
    assert result.mapped_fields["jenis_kegiatan"].value == "PKKMB"
    assert "gemini-3.1-flash-lite" in result.parser_engine
    assert "+jev_llm" in result.parser_engine
    assert gemini_calls == [
        {"include_jenis_penyelenggara": False, "include_tingkat": False}
    ]
    assert result.raw_json is not None
    assert result.raw_json["prompt_variant"] == "6f"
    assert result.jev_meta is not None
    assert result.jev_meta["status"] == "success"


def test_pipeline_primary_falls_back_when_jev_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(jev_classifier_mode="primary"),
    )
    _patch_fast_path(monkeypatch, "SERTIFIKAT PANITIA NASIONAL 2024")
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields",
        lambda raw_text: (None, {"status": "error", "fallback_reason": "http_error"}),
    )

    result = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert result.jev_meta is not None
    assert result.jev_meta["status"] == "error"
    assert "+jev_llm" not in result.parser_engine
    assert result.mapped_fields["tingkat"].value is not None


def test_pipeline_primary_opens_circuit_and_routes_8f_after_failures(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(
            enable_tesseract_gemini=True,
            jev_classifier_mode="primary",
            jev_circuit_failure_threshold=2,
            jev_circuit_cooldown_seconds=60.0,
        ),
    )
    _patch_fast_path(monkeypatch, "SERTIFIKAT PANITIA NASIONAL 2024")
    gemini_calls: list[dict[str, object]] = []
    jev_calls = {"count": 0}

    def fake_gemini(raw_text, **kwargs):
        gemini_calls.append(kwargs)
        return (
            {
                "full_text": ExtractedValue(raw_text, 1.0, "gemini_llm"),
                "nama_kegiatan_sertifikasi": ExtractedValue(
                    "Seminar Nasional", 0.90, "gemini_llm"
                ),
                "nomor_bukti_fisik_nomor_sertifikasi": ExtractedValue(
                    "123/UN3/2024", 0.90, "gemini_llm"
                ),
                "penyelenggara_kegiatan": ExtractedValue(
                    "BEM FTMM", 0.90, "gemini_llm"
                ),
                "waktu_mulai_pelaksanaan": ExtractedValue(
                    "01/01/2025", 0.90, "gemini_llm"
                ),
                "waktu_selesai_pelaksanaan": ExtractedValue(
                    "01/01/2025", 0.90, "gemini_llm"
                ),
                "raw_role": ExtractedValue("Peserta", 0.90, "gemini_llm"),
            },
            {"status": "success", "model": "gemini-test"},
        )

    def failing_jev(raw_text):
        jev_calls["count"] += 1
        return None, {"status": "error", "fallback_reason": "http_error"}

    monkeypatch.setattr(
        "app.services.gemini_extractor.extract_fields_with_gemini", fake_gemini
    )
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields", failing_jev
    )

    first = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")
    second = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")
    third = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert jev_calls["count"] == 2
    assert gemini_calls[:2] == [
        {"include_jenis_penyelenggara": False, "include_tingkat": False},
        {"include_jenis_penyelenggara": False, "include_tingkat": False},
    ]
    assert gemini_calls[2] == {}
    assert first.jev_meta is not None and first.jev_meta["status"] == "error"
    assert second.jev_meta is not None and second.jev_meta["status"] == "error"
    assert third.jev_meta is not None
    assert third.jev_meta["status"] == "skipped"
    assert third.jev_meta["fallback_reason"] == "circuit_open"
    assert third.raw_json is not None
    assert third.raw_json["prompt_variant"] == "8f"
    assert third.mapped_fields["tingkat"].value is not None


def test_pipeline_primary_missing_jev_key_routes_8f(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(
            enable_tesseract_gemini=True,
            jev_classifier_mode="primary",
            opencode_go_api_key=None,
        ),
    )
    _patch_fast_path(monkeypatch, "SERTIFIKAT PANITIA NASIONAL 2024")
    gemini_calls: list[dict[str, object]] = []
    jev_calls = {"count": 0}

    def fake_gemini(raw_text, **kwargs):
        gemini_calls.append(kwargs)
        return (
            {"full_text": ExtractedValue(raw_text, 1.0, "gemini_llm")},
            {"status": "success", "model": "gemini-test"},
        )

    def fake_jev(raw_text):
        jev_calls["count"] += 1
        return _jev_fields(), {"status": "success"}

    monkeypatch.setattr(
        "app.services.gemini_extractor.extract_fields_with_gemini", fake_gemini
    )
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields", fake_jev
    )

    result = run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert gemini_calls == [{}]
    assert jev_calls["count"] == 0
    assert result.jev_meta is not None
    assert result.jev_meta["fallback_reason"] == "missing_api_key"
    assert result.raw_json is not None
    assert result.raw_json["prompt_variant"] == "8f"


def test_pipeline_primary_skipped_jev_does_not_open_circuit(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.extraction_pipeline.settings",
        _settings(
            enable_tesseract_gemini=True,
            jev_classifier_mode="primary",
            jev_circuit_failure_threshold=2,
        ),
    )
    _patch_fast_path(monkeypatch, "SERTIFIKAT PANITIA NASIONAL 2024")
    gemini_calls: list[dict[str, object]] = []
    jev_calls = {"count": 0}

    def fake_gemini(raw_text, **kwargs):
        gemini_calls.append(kwargs)
        return (
            {"full_text": ExtractedValue(raw_text, 1.0, "gemini_llm")},
            {"status": "success", "model": "gemini-test"},
        )

    def skipped_jev(raw_text):
        jev_calls["count"] += 1
        return None, {"status": "skipped", "fallback_reason": "empty_input"}

    monkeypatch.setattr(
        "app.services.gemini_extractor.extract_fields_with_gemini", fake_gemini
    )
    monkeypatch.setattr(
        "app.services.jev_classifier.classify_fields", skipped_jev
    )

    for _ in range(3):
        run_extraction_pipeline(b"dummy", "2025/2026 - Genap", "Sertifikat")

    assert jev_calls["count"] == 3
    assert gemini_calls == [
        {"include_jenis_penyelenggara": False, "include_tingkat": False}
    ] * 3


def test_jev_circuit_breaker_probes_once_after_cooldown_and_recovers() -> None:
    breaker = JevCircuitBreaker()
    cooldown = 30.0

    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=100.0
    ) == (True, None)
    breaker.record_result(
        success=False, failure_threshold=2, cooldown_seconds=cooldown, now=100.0
    )
    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=101.0
    ) == (True, None)
    breaker.record_result(
        success=False, failure_threshold=2, cooldown_seconds=cooldown, now=101.0
    )

    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=110.0
    ) == (False, "circuit_open")
    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=131.0
    ) == (True, None)
    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=132.0
    ) == (False, "circuit_open")

    breaker.record_result(
        success=False, failure_threshold=2, cooldown_seconds=cooldown, now=132.0
    )
    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=150.0
    ) == (False, "circuit_open")
    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=163.0
    ) == (True, None)
    breaker.record_result(
        success=True, failure_threshold=2, cooldown_seconds=cooldown, now=163.0
    )
    assert breaker.should_attempt(
        key_configured=True, cooldown_seconds=cooldown, now=164.0
    ) == (True, None)
    assert breaker.should_attempt(
        key_configured=False, cooldown_seconds=cooldown, now=164.0
    ) == (False, "missing_api_key")


def test_staging_preserves_low_confidence_jev_source(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.khp_master_staging.get_default_aucc_catalog",
        lambda: None,
    )
    extracted = {
        "full_text": ExtractedValue("SERTIFIKAT PKKMB UNIVERSITAS", 1.0, "test"),
        "jenis_kegiatan": ExtractedValue("PKKMB", 0.60, "jev_llm"),
        "prestasi_partisipasi_jabatan": ExtractedValue("Peserta", 0.60, "jev_llm"),
        "tingkat": ExtractedValue("Universitas", 0.60, "jev_llm"),
        "jenis_penyelenggara": ExtractedValue("PTN di Indonesia", 0.60, "jev_llm"),
    }
    mapped = map_fields_to_form(
        extracted,
        tahun_akademik="2025/2026 - Genap",
        bukti_fisik="Sertifikat",
    )
    resolution = resolve_khp_master_fields("SERTIFIKAT PKKMB UNIVERSITAS", mapped)
    result = apply_khp_master_mapping(mapped, resolution)

    for field_name in (
        "tingkat",
        "jenis_kegiatan",
        "prestasi_partisipasi_jabatan",
        "kelompok_kegiatan",
    ):
        assert result[field_name].source == "jev_llm"
        assert result[field_name].confidence == 0.60
