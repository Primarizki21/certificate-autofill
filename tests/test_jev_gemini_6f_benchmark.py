from __future__ import annotations

from app.services.field_extractor import ExtractedValue
from tests import benchmark_jev_gemini_6f as bench
from tests import benchmark_jev_lazy_fallback as lazy_bench


def test_production_6f_prompt_matches_benchmark_candidate() -> None:
    from app.services.gemini_extractor import (
        SYSTEM_INSTRUCTION_6F,
        USER_PROMPT_TEMPLATE_6F,
    )

    assert SYSTEM_INSTRUCTION_6F == bench.GEMINI_6F_SYSTEM
    assert USER_PROMPT_TEMPLATE_6F == bench.GEMINI_6F_USER


def test_6f_candidate_prompt_excludes_classification_fields() -> None:
    assert "tingkat" not in bench.GEMINI_6F_USER
    assert "jenis_penyelenggara" not in bench.GEMINI_6F_USER
    for field in bench.GEMINI_FACTUAL_FIELDS:
        assert field in bench.GEMINI_6F_USER
    assert "tingkat" in bench.USER_PROMPT_TEMPLATE_8F
    assert "jenis_penyelenggara" in bench.USER_PROMPT_TEMPLATE_8F


def test_apply_jev_fields_only_overrides_valid_fields() -> None:
    extracted = {
        "nama_kegiatan_sertifikasi": ExtractedValue("Seminar", 0.9, "gemini_llm"),
        "tingkat": ExtractedValue("Fakultas", 0.9, "gemini_llm"),
    }
    jev = {
        "tingkat": ExtractedValue("Nasional", 0.8, "jev_llm"),
        "jenis_penyelenggara": ExtractedValue("PTN di Indonesia", 0.9, "jev_llm"),
        "jenis_kegiatan": ExtractedValue(None, 0.0, "jev_llm"),
        "unknown": ExtractedValue("ignored", 1.0, "jev_llm"),
    }

    applied = bench.apply_jev_fields(extracted, jev)

    assert applied == ["tingkat", "jenis_penyelenggara"]
    assert extracted["tingkat"].value == "Nasional"
    assert extracted["tingkat"].source == "jev_llm"
    assert extracted["nama_kegiatan_sertifikasi"].value == "Seminar"
    assert "unknown" not in extracted


def test_build_lazy_uses_jev_when_available_and_8f_for_missing() -> None:
    extracted_6f = {
        "nama_kegiatan_sertifikasi": ExtractedValue("Seminar", 0.9, "gemini_llm"),
        "raw_role": ExtractedValue("Peserta", 0.9, "gemini_llm"),
    }
    extracted_8f = {
        **extracted_6f,
        "tingkat": ExtractedValue("Fakultas", 0.9, "gemini_llm"),
        "jenis_penyelenggara": ExtractedValue("PTN di Indonesia", 0.9, "gemini_llm"),
    }
    jev = {
        "tingkat": ExtractedValue("Nasional", 0.8, "jev_llm"),
    }

    out, applied, fallback_used = bench.build_lazy_extracted(
        extracted_6f, extracted_8f, jev
    )

    assert applied == ["tingkat"]
    assert fallback_used == ["jenis_penyelenggara"]
    assert out["tingkat"].value == "Nasional"
    assert out["jenis_penyelenggara"].value == "PTN di Indonesia"


def test_evaluate_fields_handles_literal_and_categorical_matches() -> None:
    mapped = {
        "nama_kegiatan_sertifikasi": ExtractedValue("Seminar Nasional AI", 0.9, "x"),
        "nomor_bukti_fisik_nomor_sertifikasi": ExtractedValue("123/UN3/2024", 0.9, "x"),
        "penyelenggara_kegiatan": ExtractedValue("BEM FTMM", 0.9, "x"),
        "waktu_mulai_pelaksanaan": ExtractedValue("29/09/2024", 0.9, "x"),
        "waktu_selesai_pelaksanaan": ExtractedValue("29/09/2024", 0.9, "x"),
        "tingkat": ExtractedValue("Nasional", 0.9, "x"),
        "jenis_penyelenggara": ExtractedValue("PTN di Indonesia", 0.9, "x"),
        "jenis_kegiatan": ExtractedValue("PKKMB", 0.9, "x"),
        "prestasi_partisipasi_jabatan": ExtractedValue("Peserta", 0.9, "x"),
        "kelompok_kegiatan": ExtractedValue("Kegiatan Wajib Universitas", 0.9, "x"),
    }
    gt = {
        "Nama Kegiatan Sertifikasi": "Seminar Nasional AI",
        "Nomor Bukti Fisik Nomor Sertifikasi": "123/UN3/2024",
        "Penyelenggara Kegiatan": "BEM FTMM",
        "Waktu Mulai Pelaksanaan": "29 September 2024",
        "Waktu Selesai Pelaksanaan": "29 September 2024",
        "Tingkat": "Fakultas",
        "Jenis Penyelenggara": "PTN di Indonesia",
        "Jenis Kegiatan": "PKKMB",
        "Prestasi / Partisipasi / Jabatan": "Peserta",
        "Kelompok Kegiatan": "Kegiatan Wajib Universitas",
    }

    result = bench.evaluate_fields(mapped, gt)

    assert result["nama_kegiatan_sertifikasi"]["exact"] is True
    assert result["nomor_bukti_fisik_nomor_sertifikasi"]["exact"] is True
    assert result["waktu_mulai_pelaksanaan"]["exact"] is True
    assert result["tingkat"]["exact"] is False
    assert result["jenis_penyelenggara"]["exact"] is True
    assert result["kelompok_kegiatan"]["exact"] is True

    field_keyed_gt = {
        "tingkat": "Nasional",
        "jenis_penyelenggara": "PTN di Indonesia",
    }
    result_again = bench.evaluate_predictions(
        {"tingkat": "Nasional", "jenis_penyelenggara": "PTS di Indonesia"},
        field_keyed_gt,
    )
    assert result_again["tingkat"]["exact"] is True
    assert result_again["jenis_penyelenggara"]["exact"] is False


def _factual_norm() -> dict[str, str]:
    return {
        "nama_kegiatan_sertifikasi": "Seminar Nasional",
        "nomor_bukti_fisik_nomor_sertifikasi": "123/UN3/2024",
        "penyelenggara_kegiatan": "BEM FTMM",
        "waktu_mulai_pelaksanaan": "29/09/2024",
        "waktu_selesai_pelaksanaan": "29/09/2024",
        "raw_role": "Peserta",
    }


def _classification_norm() -> dict[str, str]:
    return {
        "tingkat": "Fakultas",
        "jenis_penyelenggara": "PTN di Indonesia",
    }


def _success_meta() -> dict[str, object]:
    return {"status": "success", "prompt_tokens": 100, "candidates_tokens": 20, "latency_s": 0.1}


def test_lazy_fallback_skips_8f_when_jev_complete() -> None:
    calls = {"primary": 0, "fallback": 0, "jev": 0}
    jev = {
        field: ExtractedValue(label, 0.9, "jev_llm")
        for field, label in {
            "tingkat": "Fakultas",
            "jenis_penyelenggara": "PTN di Indonesia",
            "jenis_kegiatan": "PKKMB",
            "prestasi_partisipasi_jabatan": "Peserta",
        }.items()
    }

    result = lazy_bench.execute_lazy_fallback(
        "raw",
        primary_call=lambda raw: (calls.update(primary=calls["primary"] + 1) or _factual_norm(), _success_meta()),
        fallback_call=lambda raw: (calls.update(fallback=calls["fallback"] + 1) or _classification_norm(), _success_meta()),
        jev_call=lambda raw: (calls.update(jev=calls["jev"] + 1) or (jev, _success_meta())),
        force_jev_failure=False,
    )

    assert calls == {"primary": 1, "fallback": 0, "jev": 1}
    assert result["fallback_called"] is False
    assert result["extracted"]["tingkat"].value == "Fakultas"
    assert result["lazy_fallback_used"] == []


def test_lazy_fallback_calls_8f_once_when_jev_forced_down() -> None:
    calls = {"primary": 0, "fallback": 0, "jev": 0}

    result = lazy_bench.execute_lazy_fallback(
        "raw",
        primary_call=lambda raw: (calls.update(primary=calls["primary"] + 1) or _factual_norm(), _success_meta()),
        fallback_call=lambda raw: (calls.update(fallback=calls["fallback"] + 1) or _classification_norm(), _success_meta()),
        jev_call=lambda raw: calls.update(jev=calls["jev"] + 1),
        force_jev_failure=True,
    )

    assert calls == {"primary": 1, "fallback": 1, "jev": 0}
    assert result["fallback_called"] is True
    assert result["jev"]["status"] == "error"
    assert result["extracted"]["tingkat"].value == "Fakultas"
    assert result["extracted"]["jenis_penyelenggara"].value == "PTN di Indonesia"
    assert "jenis_kegiatan" not in result["lazy_fallback_used"]


def test_lazy_fallback_calls_8f_when_jev_partial() -> None:
    calls = {"fallback": 0}
    partial_jev = {
        "tingkat": ExtractedValue("Fakultas", 0.9, "jev_llm"),
    }

    result = lazy_bench.execute_lazy_fallback(
        "raw",
        primary_call=lambda raw: (_factual_norm(), _success_meta()),
        fallback_call=lambda raw: (calls.update(fallback=calls["fallback"] + 1) or _classification_norm(), _success_meta()),
        jev_call=lambda raw: (partial_jev, _success_meta()),
        force_jev_failure=False,
    )

    assert calls["fallback"] == 1
    assert result["fallback_called"] is True
    assert result["extracted"]["tingkat"].source == "jev_llm"
