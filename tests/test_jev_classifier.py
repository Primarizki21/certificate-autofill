from __future__ import annotations

import dataclasses
import io
import json
import urllib.error
import urllib.request

from app.config import settings
from app.services import jev_classifier as jc
from app.services.jev_questions import JEV_QUESTIONS_COMPACT_V2


class _Response:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


def _settings(**overrides):
    values = {
        "opencode_go_api_key": "test-secret-key",
        "opencode_go_base_url": "https://example.test/jev",
        "opencode_go_model": "jev-1.16",
        "jev_timeout_seconds": 2.0,
        "jev_max_retries": 0,
    }
    values.update(overrides)
    return dataclasses.replace(settings, **values)


def _payload(**answers) -> dict:
    return {
        "answers": {
            key: {"choice": value, "confidence": 0.91}
            for key, value in answers.items()
        },
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "opencode": {"list_cost": 0.0001},
        },
    }


def test_benchmark_compact_v2_uses_shared_question_contract() -> None:
    from tests.benchmark_jev_classifier import VARIANTS

    assert VARIANTS["strict_v8_aucc_compact_v2"] == JEV_QUESTIONS_COMPACT_V2
    assert set(JEV_QUESTIONS_COMPACT_V2) == {
        "tingkat",
        "jenis_penyelenggara",
        "jenis_kegiatan",
        "prestasi_partisipasi_jabatan",
    }


def test_classify_fields_success(monkeypatch) -> None:
    monkeypatch.setattr(jc, "settings", _settings())
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout: _Response(
            _payload(
                tingkat="Nasional",
                jenis_penyelenggara="Kementerian Negara",
                jenis_kegiatan="Mengikuti kegiatan/forum ilmiah (seminar, lokakarya, workshop, pameran)",
                prestasi_partisipasi_jabatan="Peserta",
            )
        ),
    )

    results, meta = jc.classify_fields("SERTIFIKAT SEMINAR NASIONAL")

    assert results is not None
    assert results["tingkat"].value == "Nasional"
    assert results["tingkat"].source == "jev_llm"
    assert results["jenis_kegiatan"].value.startswith("Mengikuti kegiatan/forum ilmiah")
    assert meta["status"] == "success"
    assert meta["prompt_tokens"] == 100
    assert meta["candidates_tokens"] == 20
    assert meta["predictions"]["tingkat"]["confidence"] == 0.91
    assert "test-secret-key" not in json.dumps(meta)


def test_classify_fields_missing_key_skips_without_network(monkeypatch) -> None:
    monkeypatch.setattr(jc, "settings", _settings(opencode_go_api_key=None))
    called = {"value": False}

    def fail(*args, **kwargs):
        called["value"] = True
        raise AssertionError("urlopen should not be called")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    results, meta = jc.classify_fields("SERTIFIKAT")

    assert results is None
    assert meta["status"] == "skipped"
    assert meta["fallback_reason"] == "missing_api_key"
    assert called["value"] is False


def test_classify_fields_invalid_choice_is_partial(monkeypatch) -> None:
    monkeypatch.setattr(jc, "settings", _settings())
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout: _Response(
            _payload(
                tingkat="Nasional",
                jenis_penyelenggara="Kementerian Negara",
                jenis_kegiatan="Label tidak dikenal",
                prestasi_partisipasi_jabatan="Peserta",
            )
        ),
    )

    results, meta = jc.classify_fields("SERTIFIKAT")

    assert results is not None
    assert "jenis_kegiatan" not in results
    assert meta["status"] == "partial"
    assert meta["missing_fields"] == ["jenis_kegiatan"]


def test_classify_fields_error_redacts_api_key(monkeypatch) -> None:
    secret = "test-secret-key"
    monkeypatch.setattr(jc, "settings", _settings(opencode_go_api_key=secret))
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout: (_ for _ in ()).throw(
            RuntimeError(f"network failed with {secret}")
        ),
    )

    results, meta = jc.classify_fields("SERTIFIKAT")

    assert results is None
    assert meta["status"] == "error"
    assert secret not in json.dumps(meta)
    assert "[REDACTED_API_KEY]" in meta["error"]


def test_classify_fields_retries_retryable_error(monkeypatch) -> None:
    monkeypatch.setattr(jc, "settings", _settings(jev_max_retries=1))
    monkeypatch.setattr(jc.time, "sleep", lambda seconds: None)
    calls = {"count": 0}

    def fake_urlopen(request, timeout):
        calls["count"] += 1
        if calls["count"] == 1:
            raise urllib.error.HTTPError(
                "https://example.test/jev",
                429,
                "Too Many Requests",
                hdrs=None,
                fp=io.BytesIO(b"rate limit"),
            )
        return _Response(
            _payload(
                tingkat="Nasional",
                jenis_penyelenggara="Kementerian Negara",
                jenis_kegiatan="Mengikuti Kegiatan Lomba Ilmiah",
                prestasi_partisipasi_jabatan="Peserta",
            )
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    results, meta = jc.classify_fields("SERTIFIKAT")

    assert results is not None
    assert meta["status"] == "success"
    assert meta["attempts"] == 2
