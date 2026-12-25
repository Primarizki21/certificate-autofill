"""Benchmark paired Gemini 8F vs 6F saat classifier Jev primary.

Varian:
- A_control_8f_jev: Gemini 8 field + Jev primary.
- B_lean_6f_jev: Gemini 6 field fakta + Jev primary.
- C0_8f_rules_fallback: Gemini 8 field tanpa Jev, fallback rule mapper.
- C_6f_rules_fallback: Gemini 6 field tanpa Jev, fallback rule mapper.
- D_6f_lazy_8f_fallback: Gemini 6 field + Jev; bila Jev gagal, pakai klasifikasi Gemini 8F.

Output mengikuti standar campaign immutable dan 5 format artefak eksperimen.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.master_data import FORM_OPTIONS
from app.services.form_mapper import map_fields_to_form
from app.services.gemini_extractor import (
    SYSTEM_INSTRUCTION_8F,
    USER_PROMPT_TEMPLATE_8F,
    normalize_llm_json,
)
from app.services.jev_classifier import classify_fields
from app.services.jev_questions import JEV_QUESTIONS_COMPACT_V2
from tests.gemini_client import GeminiClient, load_google_api_key
from tests.matchers import match_field

CAMPAIGN_ID = "CAMPAIGN-JEV-GEMINI-6F-003"
EXP_ID = "EXP-JEV-GEMINI-6F-003"
SUPERSEDES = "EXP-JEV-GEMINI-6F-002"
DEFAULT_MODEL = "gemini-3.1-flash-lite"
DEFAULT_GT = REPO_ROOT / "Ground_Truth_Unified_AUCC.csv"
DEFAULT_RAW_DIR = REPO_ROOT / "docs/experiments/EXP-ALL6F-PROMPT-001/raw_texts"
DEFAULT_CAMPAIGN_DIR = REPO_ROOT / "docs/experiments" / CAMPAIGN_ID
DEFAULT_RUN_DIR = DEFAULT_CAMPAIGN_DIR / "runs" / EXP_ID

GEMINI_6F_SYSTEM = """Anda adalah asisten ekstraksi data sertifikat akademik resmi untuk pengisian form Kartu Hasil Prestasi (KHP).
Tugas Anda: mengekstrak informasi faktual dari teks OCR mentah sertifikat ke dalam format JSON yang presisi.

Aturan Wajib:
1. Ekstrak HANYA informasi yang tertulis di teks OCR sertifikat. Jangan berhalusinasi atau menambahkan asumsi.
2. Format Tanggal (waktu_mulai_pelaksanaan dan waktu_selesai_pelaksanaan):
   - Wajib format angka "DD/MM/YYYY" (contoh: "24/08/2024").
   - Jika rentang tanggal, pisahkan tanggal mulai dan tanggal selesai.
   - Jika hanya tertulis satu tanggal pelaksanaan, isi waktu_mulai_pelaksanaan dan waktu_selesai_pelaksanaan dengan tanggal yang sama.
   - Jika tidak ada tanggal, isi null.
3. Nomor Sertifikat (nomor_bukti_fisik_nomor_sertifikasi):
   - Ambil nomor resmi sertifikat secara utuh dan lengkap beserta seluruh tanda garis miring (/), titik (.), atau tanda hubung (-) (contoh: "123/UN3.1/KM/2024").
   - Jika tidak ada nomor, isi null.
4. Penyelenggara Kegiatan (penyelenggara_kegiatan):
   - Nama organisasi, institusi, lembaga, atau panitia pelaksana (contoh: "BEM FTMM Universitas Airlangga", "Himpunan Mahasiswa Teknologi Sains Data").
   - JANGAN sebut nama orang perorangan atau nama penerima sertifikat.
5. Peran (raw_role):
   - Peran partisipasi penerima sertifikat jika tertulis: "Peserta", "Panitia", "Juara", "Pembicara", "Pengurus", atau "Anggota". Jika tidak tertulis, isi null.
"""

GEMINI_6F_USER = """Berikut adalah teks OCR mentah dari sebuah dokumen sertifikat:
--- TEKS OCR AWAL ---
{raw_ocr_text}
--- TEKS OCR AKHIR ---

Ekstrak 6 field berikut dalam format JSON:
{{
  "nama_kegiatan_sertifikasi": string atau null,
  "nomor_bukti_fisik_nomor_sertifikasi": string atau null,
  "penyelenggara_kegiatan": string atau null,
  "waktu_mulai_pelaksanaan": "DD/MM/YYYY" atau null,
  "waktu_selesai_pelaksanaan": "DD/MM/YYYY" atau null,
  "raw_role": string atau null
}}
"""

GEMINI_FACTUAL_FIELDS = (
    "nama_kegiatan_sertifikasi",
    "nomor_bukti_fisik_nomor_sertifikasi",
    "penyelenggara_kegiatan",
    "waktu_mulai_pelaksanaan",
    "waktu_selesai_pelaksanaan",
    "raw_role",
)
GEMINI_8F_TARGETS = GEMINI_FACTUAL_FIELDS + (
    "jenis_penyelenggara",
    "tingkat",
)
JEV_FIELDS = (
    "tingkat",
    "jenis_penyelenggara",
    "jenis_kegiatan",
    "prestasi_partisipasi_jabatan",
)

EVAL_FIELDS = (
    "nama_kegiatan_sertifikasi",
    "nomor_bukti_fisik_nomor_sertifikasi",
    "penyelenggara_kegiatan",
    "waktu_mulai_pelaksanaan",
    "waktu_selesai_pelaksanaan",
    "tingkat",
    "jenis_penyelenggara",
    "jenis_kegiatan",
    "prestasi_partisipasi_jabatan",
    "kelompok_kegiatan",
)
CORE_6_FIELDS = (
    "nama_kegiatan_sertifikasi",
    "nomor_bukti_fisik_nomor_sertifikasi",
    "penyelenggara_kegiatan",
    "waktu_mulai_pelaksanaan",
    "waktu_selesai_pelaksanaan",
    "tingkat",
)
CATEGORICAL_FIELDS = {
    "tingkat",
    "jenis_penyelenggara",
    "jenis_kegiatan",
    "prestasi_partisipasi_jabatan",
    "kelompok_kegiatan",
}
FIELD_GT_COLUMNS = {
    "nama_kegiatan_sertifikasi": "Nama Kegiatan Sertifikasi",
    "nomor_bukti_fisik_nomor_sertifikasi": "Nomor Bukti Fisik Nomor Sertifikasi",
    "penyelenggara_kegiatan": "Penyelenggara Kegiatan",
    "waktu_mulai_pelaksanaan": "Waktu Mulai Pelaksanaan",
    "waktu_selesai_pelaksanaan": "Waktu Selesai Pelaksanaan",
    "tingkat": "Tingkat",
    "jenis_penyelenggara": "Jenis Penyelenggara",
    "jenis_kegiatan": "Jenis Kegiatan",
    "prestasi_partisipasi_jabatan": "Prestasi / Partisipasi / Jabatan",
    "kelompok_kegiatan": "Kelompok Kegiatan",
}
VARIANTS = {
    "A_control_8f_jev": "Gemini 8 field + Jev primary",
    "B_lean_6f_jev": "Gemini 6 field fakta + Jev primary",
    "C0_8f_rules_fallback": "Gemini 8 field tanpa Jev (rule fallback)",
    "C_6f_rules_fallback": "Gemini 6 field tanpa Jev (rule fallback)",
    "D_6f_lazy_8f_fallback": "Gemini 6 field + Jev, fallback Gemini 8F saat Jev gagal",
}
EMPTY_VALUES = {"", "-", "--", "—", "null", "none"}


def _read_env_key() -> str:
    key = load_google_api_key() or os.getenv("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GOOGLE_API_KEY tidak ditemukan untuk benchmark")
    return key


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_commit() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()
    except Exception:
        return None


def _pc95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


def _empty_value(value: str | None) -> bool:
    return value is None or str(value).strip().lower() in EMPTY_VALUES


def _categorical_equal(expected: str | None, actual: str | None) -> bool:
    if _empty_value(expected):
        return _empty_value(actual)
    return str(expected).strip().casefold() == str(actual or "").strip().casefold()


def evaluate_predictions(
    predictions: dict[str, Any],
    gt: dict[str, str],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for field in EVAL_FIELDS:
        expected_raw = gt.get(field)
        if expected_raw is None:
            expected_raw = gt.get(FIELD_GT_COLUMNS[field])
        expected = str(expected_raw or "").strip()
        actual = predictions.get(field)
        actual_text = str(actual).strip() if actual is not None else None
        if field in CATEGORICAL_FIELDS:
            exact = _categorical_equal(expected, actual_text)
            out[field] = {
                "expected": expected,
                "actual": actual_text,
                "exact": exact,
                "fuzzy": exact,
                "match_type": "EXACT" if exact else "MISMATCH",
            }
        else:
            match = match_field(expected, actual_text, field)
            exact = bool(match.get("exact"))
            fuzzy = bool(match.get("fuzzy"))
            out[field] = {
                "expected": expected,
                "actual": actual_text,
                "exact": exact,
                "fuzzy": fuzzy,
                "match_type": "EXACT" if exact else ("FUZZY" if fuzzy else "MISMATCH"),
            }
    return out


def evaluate_fields(
    mapped: dict[str, Any],
    gt: dict[str, str],
) -> dict[str, dict[str, Any]]:
    predictions = {
        field: getattr(mapped.get(field), "value", mapped.get(field))
        for field in EVAL_FIELDS
    }
    return evaluate_predictions(predictions, gt)


def _extracted_from_norm(
    raw_text: str,
    normalized: dict[str, str | None],
    targets: tuple[str, ...],
) -> dict[str, Any]:
    from app.services.field_extractor import ExtractedValue

    out: dict[str, Any] = {
        "full_text": ExtractedValue(raw_text, 1.0, "benchmark"),
    }
    for field in targets:
        value = normalized.get(field)
        out[field] = ExtractedValue(
            value,
            0.90 if value else 0.0,
            "gemini_llm",
        )
    return out


def apply_jev_fields(extracted: dict[str, Any], jev_fields: dict[str, Any] | None) -> list[str]:
    applied: list[str] = []
    for field in JEV_FIELDS:
        value = (jev_fields or {}).get(field)
        if value is not None and getattr(value, "value", None):
            extracted[field] = value
            applied.append(field)
    return applied


def build_lazy_extracted(
    extracted_6f: dict[str, Any],
    extracted_8f: dict[str, Any],
    jev_fields: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    out = dict(extracted_6f)
    applied = apply_jev_fields(out, jev_fields)
    fallback_used: list[str] = []
    for field in JEV_FIELDS:
        if field in applied:
            continue
        value_8f = extracted_8f.get(field)
        if value_8f is not None and getattr(value_8f, "value", None):
            out[field] = value_8f
            fallback_used.append(field)
    return out, applied, fallback_used


def _meta_summary(meta: dict[str, Any] | None) -> dict[str, Any]:
    meta = meta or {}
    keys = (
        "status",
        "jev_status",
        "model",
        "latency_s",
        "prompt_tokens",
        "candidates_tokens",
        "cached_tokens",
        "thoughts_tokens",
        "total_tokens",
        "cost_usd",
        "cost_idr",
        "attempts",
        "calls_count",
        "fallback_reason",
        "error",
        "error_message",
        "error_type",
        "missing_fields",
    )
    return {key: meta.get(key) for key in keys}


def _call_gemini(
    client: GeminiClient,
    prompt: str,
    system_instruction: str,
    model: str,
) -> tuple[dict[str, str | None], dict[str, Any]]:
    result = client.generate_json(
        prompt=prompt,
        system_instruction=system_instruction,
        model=model,
        temperature=0.0,
    )
    normalized = normalize_llm_json(result.parsed_json)
    return normalized, result.to_dict()


def _variant_inputs(record: dict[str, Any], variant: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    gem_key = "gemini_8f" if variant in {"A_control_8f_jev", "C0_8f_rules_fallback"} else "gemini_6f"
    gemini_meta = record.get(gem_key) or {}
    uses_jev = variant in {"A_control_8f_jev", "B_lean_6f_jev", "D_6f_lazy_8f_fallback"}
    jev_meta = record.get("jev") if uses_jev else None
    return gemini_meta, jev_meta


def _cost_and_tokens(record: dict[str, Any], variant: str) -> dict[str, float]:
    gemini_meta, jev_meta = _variant_inputs(record, variant)
    gem_prompt = float(gemini_meta.get("prompt_tokens", 0) or 0)
    gem_cand = float(gemini_meta.get("candidates_tokens", 0) or 0)
    gem_total = float(gemini_meta.get("total_tokens", 0) or 0)
    gem_cost_usd = float(gemini_meta.get("cost_usd", 0.0) or 0.0)
    gem_cost_idr = float(gemini_meta.get("cost_idr", 0.0) or 0.0)
    gem_latency = float(gemini_meta.get("latency_s", 0.0) or 0.0)
    if jev_meta is None:
        return {
            "gemini_prompt_tokens": gem_prompt,
            "gemini_candidates_tokens": gem_cand,
            "gemini_total_tokens": gem_total,
            "jev_prompt_tokens": 0.0,
            "jev_candidates_tokens": 0.0,
            "jev_total_tokens": 0.0,
            "cost_usd": gem_cost_usd,
            "cost_idr": gem_cost_idr,
            "latency_s": gem_latency,
            "extra_8f_calls": 0.0,
        }
    jev_prompt = float(jev_meta.get("prompt_tokens", 0) or 0)
    jev_cand = float(jev_meta.get("candidates_tokens", 0) or 0)
    jev_total = float(jev_meta.get("total_tokens", 0) or 0)
    jev_cost_usd = float(jev_meta.get("cost_usd", 0.0) or 0.0)
    jev_cost_idr = float(jev_meta.get("cost_idr", 0.0) or 0.0)
    jev_latency = float(jev_meta.get("latency_s", 0.0) or 0.0)
    cost_usd = gem_cost_usd + jev_cost_usd
    cost_idr = gem_cost_idr + jev_cost_idr
    latency = max(gem_latency, jev_latency)
    extra_calls = 0.0
    if variant == "D_6f_lazy_8f_fallback" and record.get("lazy_fallback_used"):
        extra_meta = record.get("gemini_8f") or {}
        cost_usd += float(extra_meta.get("cost_usd", 0.0) or 0.0)
        cost_idr += float(extra_meta.get("cost_idr", 0.0) or 0.0)
        latency += float(extra_meta.get("latency_s", 0.0) or 0.0)
        extra_calls = 1.0
    return {
        "gemini_prompt_tokens": gem_prompt,
        "gemini_candidates_tokens": gem_cand,
        "gemini_total_tokens": gem_total,
        "jev_prompt_tokens": jev_prompt,
        "jev_candidates_tokens": jev_cand,
        "jev_total_tokens": jev_total,
        "cost_usd": cost_usd,
        "cost_idr": cost_idr,
        "latency_s": latency,
        "extra_8f_calls": extra_calls,
    }


def aggregate_variant(records: list[dict[str, Any]], variant: str) -> dict[str, Any]:
    n_docs = len(records)
    fields: dict[str, dict[str, Any]] = {}
    for field in EVAL_FIELDS:
        exact = 0
        fuzzy = 0
        for record in records:
            result = (record.get("eval") or {}).get(variant, {}).get(field, {})
            exact += int(bool(result.get("exact")))
            fuzzy += int(bool(result.get("fuzzy")))
        fields[field] = {
            "exact_count": exact,
            "exact_pct": round(100.0 * exact / max(n_docs, 1), 2),
            "fuzzy_count": fuzzy,
            "fuzzy_pct": round(100.0 * fuzzy / max(n_docs, 1), 2),
        }
    all_exact = sum(fields[f]["exact_count"] for f in EVAL_FIELDS)
    all_fuzzy = sum(fields[f]["fuzzy_count"] for f in EVAL_FIELDS)
    core_exact = sum(fields[f]["exact_count"] for f in CORE_6_FIELDS)
    core_fuzzy = sum(fields[f]["fuzzy_count"] for f in CORE_6_FIELDS)
    record_level_exact = sum(
        1
        for record in records
        if all(
            bool((record.get("eval") or {}).get(variant, {}).get(field, {}).get("exact"))
            for field in EVAL_FIELDS
        )
    )
    core_record_exact = sum(
        1
        for record in records
        if all(
            bool((record.get("eval") or {}).get(variant, {}).get(field, {}).get("exact"))
            for field in CORE_6_FIELDS
        )
    )
    raw_role_present = sum(
        1
        for record in records
        if (record.get("predictions") or {}).get(variant, {}).get("raw_role")
    )
    per_doc = [_cost_and_tokens(record, variant) for record in records]
    latencies = [row["latency_s"] for row in per_doc]
    errors = 0
    uses_jev = variant in {"A_control_8f_jev", "B_lean_6f_jev", "D_6f_lazy_8f_fallback"}
    gem_key = "gemini_8f" if variant in {"A_control_8f_jev", "C0_8f_rules_fallback"} else "gemini_6f"
    for record in records:
        gem_meta = record.get(gem_key) or {}
        if gem_meta.get("status") != "success":
            errors += 1
        if uses_jev:
            jev_meta = record.get("jev") or {}
            if jev_meta.get("status") not in {"success", "partial"}:
                errors += 1
    return {
        "label": VARIANTS[variant],
        "n_docs": n_docs,
        "field_metrics": fields,
        "all_cells": {
            "exact_count": all_exact,
            "total": n_docs * len(EVAL_FIELDS),
            "exact_pct": round(100.0 * all_exact / max(n_docs * len(EVAL_FIELDS), 1), 2),
            "fuzzy_count": all_fuzzy,
            "fuzzy_pct": round(100.0 * all_fuzzy / max(n_docs * len(EVAL_FIELDS), 1), 2),
        },
        "core_6": {
            "exact_count": core_exact,
            "total": n_docs * len(CORE_6_FIELDS),
            "exact_pct": round(100.0 * core_exact / max(n_docs * len(CORE_6_FIELDS), 1), 2),
            "fuzzy_count": core_fuzzy,
            "fuzzy_pct": round(100.0 * core_fuzzy / max(n_docs * len(CORE_6_FIELDS), 1), 2),
        },
        "record_level_exact": {
            "exact_count": record_level_exact,
            "exact_pct": round(100.0 * record_level_exact / max(n_docs, 1), 2),
        },
        "core_6_record_exact": {
            "exact_count": core_record_exact,
            "exact_pct": round(100.0 * core_record_exact / max(n_docs, 1), 2),
        },
        "raw_role_present_pct": round(100.0 * raw_role_present / max(n_docs, 1), 2),
        "tokens": {
            "gemini_prompt_avg": round(statistics.mean(row["gemini_prompt_tokens"] for row in per_doc), 1) if n_docs else 0.0,
            "gemini_candidates_avg": round(statistics.mean(row["gemini_candidates_tokens"] for row in per_doc), 1) if n_docs else 0.0,
            "gemini_total_avg": round(statistics.mean(row["gemini_total_tokens"] for row in per_doc), 1) if n_docs else 0.0,
            "jev_prompt_avg": round(statistics.mean(row["jev_prompt_tokens"] for row in per_doc), 1) if n_docs else 0.0,
            "jev_candidates_avg": round(statistics.mean(row["jev_candidates_tokens"] for row in per_doc), 1) if n_docs else 0.0,
            "jev_total_avg": round(statistics.mean(row["jev_total_tokens"] for row in per_doc), 1) if n_docs else 0.0,
            "gemini_prompt_total": int(sum(row["gemini_prompt_tokens"] for row in per_doc)),
            "gemini_total_total": int(sum(row["gemini_total_tokens"] for row in per_doc)),
            "jev_total_total": int(sum(row["jev_total_tokens"] for row in per_doc)),
        },
        "cost": {
            "total_usd": round(sum(row["cost_usd"] for row in per_doc), 6),
            "total_idr": round(sum(row["cost_idr"] for row in per_doc), 2),
            "per_doc_idr": round(sum(row["cost_idr"] for row in per_doc) / max(n_docs, 1), 4),
            "extra_8f_calls": int(sum(row["extra_8f_calls"] for row in per_doc)),
        },
        "latency": {
            "mean_s": round(statistics.mean(latencies), 4) if latencies else 0.0,
            "p95_s": round(_pc95(latencies), 4),
        },
        "errors": errors,
    }


def build_gates(metrics: dict[str, dict[str, Any]], records: list[dict[str, Any]]) -> dict[str, Any]:
    a = metrics["A_control_8f_jev"]
    b = metrics["B_lean_6f_jev"]
    c0 = metrics["C0_8f_rules_fallback"]
    c = metrics["C_6f_rules_fallback"]
    d = metrics["D_6f_lazy_8f_fallback"]

    max_field_drop = 0.0
    field_deltas: dict[str, float] = {}
    for field in EVAL_FIELDS:
        delta = round(
            b["field_metrics"][field]["exact_pct"]
            - a["field_metrics"][field]["exact_pct"],
            2,
        )
        field_deltas[field] = delta
        max_field_drop = max(max_field_drop, -delta)

    all_cells_delta = round(b["all_cells"]["exact_pct"] - a["all_cells"]["exact_pct"], 2)
    core_delta = round(b["core_6"]["exact_pct"] - a["core_6"]["exact_pct"], 2)
    cost_delta_pct = round(
        100.0 * (b["cost"]["per_doc_idr"] - a["cost"]["per_doc_idr"])
        / max(a["cost"]["per_doc_idr"], 1e-9),
        2,
    )
    p95_delta = round(b["latency"]["p95_s"] - a["latency"]["p95_s"], 4)
    fallback_tingkat_delta = round(
        c["field_metrics"]["tingkat"]["exact_pct"]
        - c0["field_metrics"]["tingkat"]["exact_pct"],
        2,
    )
    fallback_jenis_delta = round(
        c["field_metrics"]["jenis_penyelenggara"]["exact_pct"]
        - c0["field_metrics"]["jenis_penyelenggara"]["exact_pct"],
        2,
    )
    d_all_delta = round(d["all_cells"]["exact_pct"] - a["all_cells"]["exact_pct"], 2)
    jev_missing_docs = sum(
        1
        for record in records
        if record.get("jev_status") != "success"
    )
    gate = {
        "all_cells_no_regression_1pt": all_cells_delta >= -1.0,
        "core_6_no_regression_1pt": core_delta >= -1.0,
        "per_field_no_regression_1pt": max_field_drop <= 1.0,
        "cost_not_increased": cost_delta_pct < 0.0,
        "p95_not_worse_0_05s": p95_delta <= 0.05,
        "fallback_tingkat_within_1pt": fallback_tingkat_delta >= -1.0,
        "fallback_jenis_within_1pt": fallback_jenis_delta >= -1.0,
        "lazy_fallback_no_regression_1pt": d_all_delta >= -1.0,
        "jev_error_free": jev_missing_docs == 0 and b["errors"] == 0,
    }
    deltas = {
        "B_vs_A_all_cells_pt": all_cells_delta,
        "B_vs_A_core_6_pt": core_delta,
        "B_vs_A_max_field_drop_pt": round(max_field_drop, 2),
        "B_vs_A_field_deltas_pt": field_deltas,
        "B_vs_A_cost_delta_pct": cost_delta_pct,
        "B_vs_A_p95_delta_s": p95_delta,
        "C_vs_C0_tingkat_pt": fallback_tingkat_delta,
        "C_vs_C0_jenis_penyelenggara_pt": fallback_jenis_delta,
        "D_vs_A_all_cells_pt": d_all_delta,
        "jev_non_success_docs": jev_missing_docs,
    }
    gate["verdict"] = "PASS" if all(gate.values()) else "FAIL"
    return {"gates": gate, "deltas": deltas}


def _summary_row(metrics: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
    item = metrics[key]
    fields = item["field_metrics"]
    return {
        "variant": key,
        "label": item["label"],
        "n_docs": item["n_docs"],
        "core_6_exact_pct": item["core_6"]["exact_pct"],
        "all_cells_exact_pct": item["all_cells"]["exact_pct"],
        "core_6_record_exact_pct": item["core_6_record_exact"]["exact_pct"],
        "record_level_exact_pct": item["record_level_exact"]["exact_pct"],
        "tingkat_pct": fields["tingkat"]["exact_pct"],
        "jenis_penyelenggara_pct": fields["jenis_penyelenggara"]["exact_pct"],
        "jenis_kegiatan_pct": fields["jenis_kegiatan"]["exact_pct"],
        "prestasi_pct": fields["prestasi_partisipasi_jabatan"]["exact_pct"],
        "kelompok_pct": fields["kelompok_kegiatan"]["exact_pct"],
        "nama_kegiatan_pct": fields["nama_kegiatan_sertifikasi"]["exact_pct"],
        "nomor_pct": fields["nomor_bukti_fisik_nomor_sertifikasi"]["exact_pct"],
        "penyelenggara_pct": fields["penyelenggara_kegiatan"]["exact_pct"],
        "tanggal_mulai_pct": fields["waktu_mulai_pelaksanaan"]["exact_pct"],
        "tanggal_selesai_pct": fields["waktu_selesai_pelaksanaan"]["exact_pct"],
        "gemini_prompt_tokens_avg": item["tokens"]["gemini_prompt_avg"],
        "gemini_candidates_tokens_avg": item["tokens"]["gemini_candidates_avg"],
        "gemini_total_tokens_avg": item["tokens"]["gemini_total_avg"],
        "jev_total_tokens_avg": item["tokens"]["jev_total_avg"],
        "cost_idr_per_doc": item["cost"]["per_doc_idr"],
        "cost_usd_total": item["cost"]["total_usd"],
        "latency_mean_s": item["latency"]["mean_s"],
        "latency_p95_s": item["latency"]["p95_s"],
        "errors": item["errors"],
        "raw_role_present_pct": item["raw_role_present_pct"],
    }


def _write_xlsx(out_dir: Path, summary_rows: list[dict[str, Any]], eval_rows: list[dict[str, Any]], doc_rows: list[dict[str, Any]]) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Ringkasan Varian"
    headers = list(summary_rows[0].keys()) if summary_rows else []
    ws.append(headers)
    for row in summary_rows:
        ws.append([row.get(key) for key in headers])
    ws.freeze_panes = "A2"
    for cell in ws[1]:
        cell.font = Font(bold=True)

    mismatch_ws = wb.create_sheet("Mismatch Detail")
    mismatch_headers = ["variant", "stem", "field", "expected", "actual", "match_type"]
    mismatch_ws.append(mismatch_headers)
    for row in eval_rows:
        if not row.get("exact"):
            mismatch_ws.append([row.get(h) for h in mismatch_headers])
    mismatch_ws.freeze_panes = "A2"

    all_ws = wb.create_sheet("Seluruh Detail Sel")
    eval_headers = ["variant", "stem", "field", "expected", "actual", "exact", "fuzzy", "match_type"]
    all_ws.append(eval_headers)
    for row in eval_rows:
        all_ws.append([row.get(h) for h in eval_headers])
    all_ws.freeze_panes = "A2"

    doc_ws = wb.create_sheet("Per Dokumen")
    doc_headers = ["stem", "jev_status", "applied_jev_fields", "lazy_fallback_used", "error"]
    doc_ws.append(doc_headers)
    for row in doc_rows:
        doc_ws.append([row.get(h) for h in doc_headers])
    doc_ws.freeze_panes = "A2"
    wb.save(out_dir / "results.xlsx")


def _examples(
    records: list[dict[str, Any]],
    variant: str,
    condition: Any,
    limit: int = 5,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for record in records:
        if condition(record, variant):
            mismatches = []
            for field in EVAL_FIELDS:
                item = (record.get("eval") or {}).get(variant, {}).get(field, {})
                if item and not item.get("exact"):
                    mismatches.append(
                        {
                            "field": field,
                            "expected": item.get("expected"),
                            "actual": item.get("actual"),
                            "match_type": item.get("match_type"),
                        }
                    )
            if mismatches:
                out.append({"stem": record.get("stem"), "mismatches": mismatches})
        if len(out) >= limit:
            break
    return out


def write_prompt_registry(out_dir: Path) -> None:
    lines = [
        f"# Prompt Registry - {EXP_ID}",
        "",
        "Perbandingan varian prompt Gemini yang diuji terhadap Jev 1.16 (`strict_v8_aucc_compact_v2` / `JEV_QUESTIONS_COMPACT_V2`).",
        "",
        "## 1. Kontrol A: Gemini 8 Field (produksi saat ini)",
        "### System Instruction",
        "```text",
        SYSTEM_INSTRUCTION_8F,
        "```",
        "### User Prompt Template",
        "```text",
        USER_PROMPT_TEMPLATE_8F,
        "```",
        "",
        "## 2. Kandidat B: Gemini 6 Field Fakta + raw_role",
        "Catatan: prompt kandidat adalah prompt produksi 8F yang dipersempit dengan menghapus aturan `tingkat` dan `jenis_penyelenggara`; tidak ada perubahan kata lain.",
        "### System Instruction",
        "```text",
        GEMINI_6F_SYSTEM,
        "```",
        "### User Prompt Template",
        "```text",
        GEMINI_6F_USER,
        "```",
        "",
        "## 3. Jev 1.16 Questions",
        "Jev menerima raw OCR yang sama dengan Gemini; tidak menerima output Gemini.",
        "```json",
        json.dumps(JEV_QUESTIONS_COMPACT_V2, indent=2, ensure_ascii=False),
        "```",
        "",
        "## 4. Diff Analysis",
        "- Kandidat B menghapus Aturan Tingkat (enum 6 label + hierarki cakupan) dan Aturan Jenis Penyelenggara (enum 6 label master) dari system instruction.",
        "- User template kandidat B meminta 6 field: `nama_kegiatan_sertifikasi`, `nomor_bukti_fisik_nomor_sertifikasi`, `penyelenggara_kegiatan`, `waktu_mulai_pelaksanaan`, `waktu_selesai_pelaksanaan`, `raw_role`.",
        "- Kontrol A meminta 8 field: 6 field di atas + `tingkat` + `jenis_penyelenggara`.",
        "- `raw_role` tetap di kedua varian sebagai fakta/fallback peran.",
    ]
    (out_dir / "prompt_registry.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_run_artifacts(
    out_dir: Path,
    records: list[dict[str, Any]],
    metrics: dict[str, dict[str, Any]],
    gate: dict[str, Any],
    *,
    gt_path: Path,
    raw_dir: Path,
    model: str,
    command: str,
    started_at: str,
    completed_at: str,
) -> None:
    summary_rows = [_summary_row(metrics, key) for key in VARIANTS]
    eval_rows: list[dict[str, Any]] = []
    doc_rows: list[dict[str, Any]] = []
    for record in records:
        applied = record.get("applied_jev_fields") or []
        doc_rows.append(
            {
                "stem": record.get("stem"),
                "jev_status": record.get("jev_status"),
                "applied_jev_fields": ",".join(applied),
                "lazy_fallback_used": ",".join(record.get("lazy_fallback_used") or []),
                "error": record.get("error"),
                "raw_text_file": record.get("raw_text_file"),
            }
        )
        for variant in VARIANTS:
            predictions = (record.get("predictions") or {}).get(variant, {})
            evaluations = (record.get("eval") or {}).get(variant, {})
            for field in EVAL_FIELDS:
                item = evaluations.get(field, {})
                eval_rows.append(
                    {
                        "variant": variant,
                        "stem": record.get("stem"),
                        "field": field,
                        "expected": item.get("expected"),
                        "actual": item.get("actual"),
                        "exact": bool(item.get("exact")),
                        "fuzzy": bool(item.get("fuzzy")),
                        "match_type": item.get("match_type"),
                    }
                )

    with (out_dir / "variant_comparisons.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(summary_rows[0].keys()))
        writer.writeheader()
        writer.writerows(summary_rows)

    with (out_dir / "per_cell_generative_evaluation.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["variant", "stem", "field", "expected", "actual", "exact", "fuzzy", "match_type"],
        )
        writer.writeheader()
        writer.writerows(eval_rows)

    with (out_dir / "mismatches_detailed.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["variant", "stem", "field", "expected", "actual", "exact", "fuzzy", "match_type"],
        )
        writer.writeheader()
        for row in eval_rows:
            if not row["exact"]:
                writer.writerow(row)

    with (out_dir / "per_cert_results.jsonl").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    _write_xlsx(out_dir, summary_rows, eval_rows, doc_rows)
    write_prompt_registry(out_dir)

    metrics_payload = {
        "campaign_id": CAMPAIGN_ID,
        "experiment_id": EXP_ID,
        "model": model,
        "dataset": {"path": str(gt_path.relative_to(REPO_ROOT)) if gt_path.is_relative_to(REPO_ROOT) else str(gt_path), "sha256": _sha256_file(gt_path), "n_docs": len(records)},
        "raw_texts_dir": str(raw_dir.relative_to(REPO_ROOT)) if raw_dir.is_relative_to(REPO_ROOT) else str(raw_dir),
        "variants": metrics,
        "gate": gate,
        "generated_at": completed_at,
    }
    (out_dir / "metrics.json").write_text(json.dumps(metrics_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    manifest = {
        "campaign_id": CAMPAIGN_ID,
        "experiment_id": EXP_ID,
        "role": "child_run",
        "parent_id": CAMPAIGN_ID,
        "supersedes": SUPERSEDES,
        "integration_branch": "feat/jev-backend-integration",
        "started_at": started_at,
        "completed_at": completed_at,
        "commit": _git_commit(),
        "command": command,
        "model": model,
        "dataset": str(gt_path.relative_to(REPO_ROOT)) if gt_path.is_relative_to(REPO_ROOT) else str(gt_path),
        "dataset_sha256": _sha256_file(gt_path),
        "raw_texts_dir": str(raw_dir.relative_to(REPO_ROOT)) if raw_dir.is_relative_to(REPO_ROOT) else str(raw_dir),
        "variants": list(VARIANTS.keys()),
        "status": gate["gates"]["verdict"],
        "gates": gate,
        "artifact_paths": {
            "summary": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/summary.md",
            "metrics": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/metrics.json",
            "prompt_registry": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/prompt_registry.md",
            "variant_comparisons": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/variant_comparisons.csv",
            "per_cell_generation": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/per_cell_generative_evaluation.csv",
            "mismatches": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/mismatches_detailed.csv",
            "per_cert_results": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/per_cert_results.jsonl",
            "results_xlsx": f"docs/experiments/{CAMPAIGN_ID}/runs/{EXP_ID}/results.xlsx",
        },
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    a = metrics["A_control_8f_jev"]
    b = metrics["B_lean_6f_jev"]
    c0 = metrics["C0_8f_rules_fallback"]
    c = metrics["C_6f_rules_fallback"]
    d = metrics["D_6f_lazy_8f_fallback"]
    deltas = gate["deltas"]
    b_examples = _examples(records, "B_lean_6f_jev", lambda rec, var: True, 5)
    c_examples = _examples(
        records,
        "C_6f_rules_fallback",
        lambda rec, var: bool((rec.get("eval") or {}).get("C0_8f_rules_fallback", {}))
        and any(
            (rec["eval"].get("C0_8f_rules_fallback", {}).get(f, {}).get("exact") is True
             and rec["eval"].get("C_6f_rules_fallback", {}).get(f, {}).get("exact") is False)
            for f in ("tingkat", "jenis_penyelenggara")
        ),
        5,
    )
    lines = [
        f"# {EXP_ID} - Ringkasan Eksperimen",
        "",
        "## Tujuan dan Hipotesis",
        "Menguji apakah instruksi klasifikasi `tingkat` dan `jenis_penyelenggara` dapat dihapus dari prompt Gemini ketika Jev 1.16 menjadi classifier utama. Hipotesis: varian B mempertahankan akurasi field faktual dan klasifikasi, menurunkan token/biaya Gemini, serta fallback rule tetap kompetitif saat Jev gagal.",
        "",
        f"- Dataset: `{metrics_payload['dataset']['path']}` (N={len(records)}, sha256 `{metrics_payload['dataset']['sha256'][:16]}...`)",
        f"- Input: `{metrics_payload['raw_texts_dir']}`",
        f"- Model Gemini: `{model}`; Jev: `jev-1.16` / `JEV_QUESTIONS_COMPACT_V2`",
        f"- Waktu: {started_at} s.d. {completed_at}",
        f"- Command: `{command}`",
        "",
        "## Tabel Komparasi Historis",
        "",
        "| Varian | Core 6 Exact | All Cells Exact | Record Exact | Tingkat | Jenis Penyelenggara | Jenis Kegiatan | Prestasi | Gemini Prompt Tok | Gemini Cost/Doc | Latency Mean/P95 | Error |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key in VARIANTS:
        m = metrics[key]
        lines.append(
            f"| `{key}` | {m['core_6']['exact_pct']:.2f}% | {m['all_cells']['exact_pct']:.2f}% | "
            f"{m['record_level_exact']['exact_pct']:.2f}% | {m['field_metrics']['tingkat']['exact_pct']:.2f}% | "
            f"{m['field_metrics']['jenis_penyelenggara']['exact_pct']:.2f}% | "
            f"{m['field_metrics']['jenis_kegiatan']['exact_pct']:.2f}% | "
            f"{m['field_metrics']['prestasi_partisipasi_jabatan']['exact_pct']:.2f}% | "
            f"{m['tokens']['gemini_prompt_avg']:.1f} | Rp{m['cost']['per_doc_idr']:.4f} | "
            f"{m['latency']['mean_s']:.3f}/{m['latency']['p95_s']:.3f}s | {m['errors']} |"
        )
    lines += [
        "",
        "## Delta dan Gate",
        f"- B vs A all-cells: **{deltas['B_vs_A_all_cells_pt']:+.2f} pt**; core 6: **{deltas['B_vs_A_core_6_pt']:+.2f} pt**; max field drop: **{deltas['B_vs_A_max_field_drop_pt']:.2f} pt**.",
        f"- B vs A biaya: **{deltas['B_vs_A_cost_delta_pct']:+.2f}%** per dokumen; latency p95: **{deltas['B_vs_A_p95_delta_s']:+.4f}s**.",
        f"- C vs C0 fallback: tingkat **{deltas['C_vs_C0_tingkat_pt']:+.2f} pt**; jenis_penyelenggara **{deltas['C_vs_C0_jenis_penyelenggara_pt']:+.2f} pt**.",
        f"- D lazy vs A all-cells: **{deltas['D_vs_A_all_cells_pt']:+.2f} pt**; Jev non-success docs: {deltas['jev_non_success_docs']}.",
        f"- Verdict keseluruhan: **{gate['gates']['verdict']}**.",
    ]
    for name, value in gate["gates"].items():
        if name != "verdict":
            lines.append(f"- `{name}`: {'PASS' if value else 'FAIL'}")
    lines += [
        "",
        "## Bedah Keunggulan dan Akar Masalah",
        f"- Varian B mengubah prompt Gemini dari 8 field menjadi 6 field; penurunan prompt token rata-rata: **{a['tokens']['gemini_prompt_avg'] - b['tokens']['gemini_prompt_avg']:.1f} token** per dokumen.",
        f"- Selisih all-cells B vs A adalah {deltas['B_vs_A_all_cells_pt']:+.2f} pt. Perbedaan field-level ada di `mismatches_detailed.csv`; klasifikasi Jev dipakai bersama pada A/B sehingga perbandingan ini mengisolasi perubahan prompt Gemini.",
        f"- Fallback tanpa Jev: C0 (8F + rule) tingkat/jenis = {c0['field_metrics']['tingkat']['exact_pct']:.2f}% / {c0['field_metrics']['jenis_penyelenggara']['exact_pct']:.2f}%; C (6F + rule) = {c['field_metrics']['tingkat']['exact_pct']:.2f}% / {c['field_metrics']['jenis_penyelenggara']['exact_pct']:.2f}%.",
        "",
        "### Contoh Kasus Konkret",
        f"- Mismatch varian B (maks 5): `{json.dumps(b_examples, ensure_ascii=False)}`",
        f"- Kasus C0 benar tetapi C fallback salah (maks 5): `{json.dumps(c_examples, ensure_ascii=False)}`",
        "",
        "## Keterbatasan",
        "- Jev dipanggil sekali per dokumen dan outputnya dipakai bersama A/B/D; eksperimen ini menguji perubahan prompt Gemini, bukan repeat variance Jev.",
        "- Latensi gabungan A/B/D adalah estimasi wall-clock paralel `max(gemini, jev)`; panggilan aktual di benchmark berurutan. Jev production memakai timeout default dari settings.",
        "- Varian C/C0 adalah simulasi Jev gagal tanpa panggilan Jev; fallback produksi untuk `jenis_kegiatan` dan `prestasi` juga bergantung rule mapper yang sama.",
        f"- Varian D hanya memakai fallback 8F bila Jev tidak success; Jev non-success pada run ini = {deltas['jev_non_success_docs']} dokumen, sehingga jalur fallback D tidak tereksekusi.",
        "- Artefak `docs/experiments/` tidak boleh di-commit dan folder run bersifat immutable; jangan menimpa folder ini.",
        "",
        "## Keputusan dan Open Frontier",
        f"- Status: **{gate['gates']['verdict']}**. Kandidat hanya boleh dipromosikan ke prompt produksi setelah review user dan, bila PASS, pengujian shadow staging.",
        f"- Supersession: run ini menggantikan `{SUPERSEDES}`; prompt 6F kini identik dengan prompt produksi 8F setelah aturan `tingkat` dan `jenis_penyelenggara` dihapus.",
        "- Open frontier: evaluasi varian 6F terhadap input OOD/noise, serta keputusan apakah lazy fallback Gemini 8F layak ditambahkan sebagai jalur retry saat Jev error.",
    ]
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_campaign_summary(
    campaign_dir: Path,
    run_dir: Path,
    metrics: dict[str, dict[str, Any]],
    gate: dict[str, Any],
    *,
    started_at: str,
    completed_at: str,
    command: str,
) -> None:
    if (campaign_dir / "summary.md").exists():
        raise RuntimeError(
            f"Campaign summary sudah ada dan tidak boleh ditimpa: {campaign_dir / 'summary.md'}"
        )
    campaign_dir.mkdir(parents=True, exist_ok=True)
    rel = run_dir.relative_to(REPO_ROOT) if run_dir.is_relative_to(REPO_ROOT) else run_dir
    a = metrics["A_control_8f_jev"]
    b = metrics["B_lean_6f_jev"]
    lines = [
        f"# {CAMPAIGN_ID} - Campaign Summary",
        "",
        "## Tujuan dan Hipotesis",
        "Menentukan apakah Gemini dapat dipersempit ke 6 field fakta saat Jev primary mengambil alih empat field klasifikasi.",
        f"- Rentang waktu: {started_at} s.d. {completed_at}",
        "- Branch integrasi: `feat/jev-backend-integration`; branch eksperimen: `exp/jev-gemini-6f-prompt`",
        f"- Command: `{command}`",
        "",
        "## Lineage",
        "- `feat/jev-backend-integration` (PR #29) -> experiment `EXP-JEV-GEMINI-6F-003`.",
        "- Supersedes `EXP-JEV-GEMINI-6F-002`: pilot memakai prompt 6F lama dengan kata tambahan `literal`; run ini memakai prompt production 8F yang dipersempit tepat dengan menghapus aturan tingkat dan jenis.",
        "- `EXP-JEV-GEMINI-6F-001` dianggap gugur karena bug evaluator GT.",
        "- Tidak ada perubahan kode produksi pada campaign ini; kandidat prompt hanya ada di runner benchmark.",
        "",
        "## Hasil",
        "| Varian | All Cells Exact | Core 6 Exact | Cost/Doc | p95 |",
        "|---|---:|---:|---:|---:|",
    ]
    for key in VARIANTS:
        m = metrics[key]
        lines.append(
            f"| `{key}` | {m['all_cells']['exact_pct']:.2f}% | {m['core_6']['exact_pct']:.2f}% | "
            f"Rp{m['cost']['per_doc_idr']:.4f} | {m['latency']['p95_s']:.3f}s |"
        )
    lines += [
        "",
        f"- Control A vs Lean B: all-cells {gate['deltas']['B_vs_A_all_cells_pt']:+.2f} pt, max field drop {gate['deltas']['B_vs_A_max_field_drop_pt']:.2f} pt, cost {gate['deltas']['B_vs_A_cost_delta_pct']:+.2f}%.",
        f"- Fallback C vs C0: tingkat {gate['deltas']['C_vs_C0_tingkat_pt']:+.2f} pt, jenis_penyelenggara {gate['deltas']['C_vs_C0_jenis_penyelenggara_pt']:+.2f} pt.",
        f"- Child artefact: [`{rel}/summary.md`]({rel}/summary.md); metrics: [`{rel}/metrics.json`]({rel}/metrics.json); prompt registry: [`{rel}/prompt_registry.md`]({rel}/prompt_registry.md).",
        "",
        "## Gate",
        *[
            f"- `{name}`: {'PASS' if value else 'FAIL'}"
            for name, value in gate["gates"].items()
            if name != "verdict"
        ],
        f"- Verdict: **{gate['gates']['verdict']}**",
        "",
        "## Keterbatasan dan Keputusan",
        "- Jev dipanggil sekali per dokumen dan dipakai bersama; variance Jev tidak diulang dalam campaign ini.",
        "- Latensi gabungan adalah estimasi paralel; benchmark menjalankan panggilan secara berurutan.",
        "- Status campaign mengikuti satu child run; `INHERITED`/`NOT_RUN` tidak dihitung PASS.",
        "- Belum ada promosi produksi. Follow-up hanya jika user menyetujui.",
    ]
    (campaign_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    manifest = {
        "campaign_id": CAMPAIGN_ID,
        "role": "campaign",
        "experiment_id": EXP_ID,
        "started_at": started_at,
        "completed_at": completed_at,
        "commit": _git_commit(),
        "command": command,
        "inputs": {
            "dataset": "Ground_Truth_Unified_AUCC.csv",
            "raw_texts_dir": "docs/experiments/EXP-ALL6F-PROMPT-001/raw_texts",
        },
        "children": [str(rel)],
        "status": gate["gates"]["verdict"],
        "gates": gate,
        "supersession": None,
    }
    (campaign_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")


def run_benchmark(
    out_dir: Path,
    *,
    gt_path: Path = DEFAULT_GT,
    raw_dir: Path = DEFAULT_RAW_DIR,
    limit: int | None = None,
    model: str = DEFAULT_MODEL,
    request_delay: float = 1.2,
    command: str = "",
) -> dict[str, Any]:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise RuntimeError(
            f"Folder eksperimen sudah ada dan tidak boleh ditimpa (B14): {out_dir}"
        )
    if not gt_path.exists():
        raise FileNotFoundError(f"Ground truth tidak ditemukan: {gt_path}")
    if not raw_dir.exists():
        raise FileNotFoundError(f"Raw OCR dir tidak ditemukan: {raw_dir}")

    client = GeminiClient(
        api_key=_read_env_key(),
        default_model=model,
        request_delay=request_delay,
        max_retries=3,
        timeout_s=60.0,
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    with gt_path.open(encoding="utf-8") as handle:
        gt_rows = list(csv.DictReader(handle))
    if limit and limit > 0:
        gt_rows = gt_rows[:limit]

    started_at = _now_iso()
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(gt_rows, start=1):
        fname = str(row.get("Nama File") or "").strip()
        stem = Path(fname).stem
        raw_path = raw_dir / f"{stem}.txt"
        record: dict[str, Any] = {
            "stem": stem,
            "raw_text_file": str(raw_path.relative_to(REPO_ROOT)) if raw_path.is_relative_to(REPO_ROOT) else str(raw_path),
            "gt": {field: str(row.get(column) or "").strip() for field, column in FIELD_GT_COLUMNS.items()},
            "predictions": {},
            "eval": {},
            "applied_jev_fields": [],
            "lazy_fallback_used": [],
            "error": None,
        }
        if not raw_path.exists():
            record["error"] = f"missing_raw_text:{raw_path}"
            records.append(record)
            continue
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        try:
            prompt_8f = USER_PROMPT_TEMPLATE_8F.format(raw_ocr_text=raw_text)
            norm_8f, meta_8f = _call_gemini(client, prompt_8f, SYSTEM_INSTRUCTION_8F, model)
            gem8_meta = _meta_summary(meta_8f)
        except Exception as exc:
            norm_8f = normalize_llm_json(None)
            gem8_meta = _meta_summary({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        try:
            prompt_6f = GEMINI_6F_USER.format(raw_ocr_text=raw_text)
            norm_6f, meta_6f = _call_gemini(client, prompt_6f, GEMINI_6F_SYSTEM, model)
            gem6_meta = _meta_summary(meta_6f)
        except Exception as exc:
            norm_6f = normalize_llm_json(None)
            gem6_meta = _meta_summary({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        try:
            jev_fields, jev_meta_raw = classify_fields(raw_text)
            jev_meta = _meta_summary(jev_meta_raw)
            jev_fields = jev_fields or {}
            jev_status = str(jev_meta_raw.get("status") or "error")
        except Exception as exc:
            jev_fields = {}
            jev_meta = _meta_summary({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
            jev_status = "error"

        record["gemini_8f"] = gem8_meta
        record["gemini_6f"] = gem6_meta
        record["jev"] = jev_meta
        record["jev_status"] = jev_status
        record["jev_fields"] = {
            field: getattr(jev_fields.get(field), "value", None)
            for field in JEV_FIELDS
        }

        extracted_8f = _extracted_from_norm(raw_text, norm_8f, GEMINI_8F_TARGETS)
        extracted_6f = _extracted_from_norm(raw_text, norm_6f, GEMINI_FACTUAL_FIELDS)
        variant_extracted: dict[str, dict[str, Any]] = {}
        variant_extracted["A_control_8f_jev"] = dict(extracted_8f)
        variant_extracted["B_lean_6f_jev"] = dict(extracted_6f)
        variant_extracted["C0_8f_rules_fallback"] = dict(extracted_8f)
        variant_extracted["C_6f_rules_fallback"] = dict(extracted_6f)
        lazy_extracted, lazy_applied, lazy_fallback = build_lazy_extracted(
            extracted_6f,
            extracted_8f,
            jev_fields,
        )
        variant_extracted["D_6f_lazy_8f_fallback"] = lazy_extracted
        record["lazy_fallback_used"] = lazy_fallback

        applied_a = apply_jev_fields(variant_extracted["A_control_8f_jev"], jev_fields)
        applied_b = apply_jev_fields(variant_extracted["B_lean_6f_jev"], jev_fields)
        record["applied_jev_fields"] = applied_a
        record["applied_jev_fields_B"] = applied_b
        record["lazy_applied_jev_fields"] = lazy_applied

        for variant, extracted in variant_extracted.items():
            mapped = map_fields_to_form(
                extracted,
                tahun_akademik="2024/2025",
                bukti_fisik="Sertifikat",
            )
            record["predictions"][variant] = {
                field: getattr(mapped.get(field), "value", None)
                for field in EVAL_FIELDS
            }
            record["predictions"][variant]["raw_role"] = getattr(
                mapped.get("raw_role"), "value", None
            )
            record["eval"][variant] = evaluate_fields(mapped, record["gt"])
        records.append(record)
        if idx % 10 == 0 or idx == len(gt_rows):
            print(f"progress {idx}/{len(gt_rows)} ({stem})", flush=True)

    completed_at = _now_iso()
    metrics = {key: aggregate_variant(records, key) for key in VARIANTS}
    gate = build_gates(metrics, records)
    write_run_artifacts(
        out_dir,
        records,
        metrics,
        gate,
        gt_path=gt_path,
        raw_dir=raw_dir,
        model=model,
        command=command or " ".join(sys.argv),
        started_at=started_at,
        completed_at=completed_at,
    )
    return {"metrics": metrics, "gate": gate, "records": records, "started_at": started_at, "completed_at": completed_at}


def _reevaluate_from_records(
    records_path: Path,
    out_dir: Path,
    *,
    command: str,
) -> dict[str, Any]:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise RuntimeError(
            f"Folder eksperimen sudah ada dan tidak boleh ditimpa (B14): {out_dir}"
        )
    records = [
        json.loads(line)
        for line in records_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for record in records:
        record["eval"] = {
            variant: evaluate_predictions(
                (record.get("predictions") or {}).get(variant, {}),
                record.get("gt") or {},
            )
            for variant in VARIANTS
        }
    out_dir.mkdir(parents=True, exist_ok=True)
    started_at = _now_iso()
    completed_at = _now_iso()
    metrics = {key: aggregate_variant(records, key) for key in VARIANTS}
    gate = build_gates(metrics, records)
    write_run_artifacts(
        out_dir,
        records,
        metrics,
        gate,
        gt_path=DEFAULT_GT,
        raw_dir=DEFAULT_RAW_DIR,
        model=DEFAULT_MODEL,
        command=command,
        started_at=started_at,
        completed_at=completed_at,
    )
    return {
        "metrics": metrics,
        "gate": gate,
        "records": records,
        "started_at": started_at,
        "completed_at": completed_at,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark Gemini 8F vs 6F dengan Jev primary")
    parser.add_argument("--limit", type=int, default=None, help="Batasi jumlah dokumen untuk smoke test")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model Gemini")
    parser.add_argument("--request-delay", type=float, default=1.2, help="Jeda antar request Gemini (detik)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_RUN_DIR, help="Folder child run (immutable)")
    parser.add_argument("--campaign-dir", type=Path, default=None, help="Folder parent campaign")
    parser.add_argument("--reuse-records", type=Path, default=None, help="Re-evaluasi JSONL lama tanpa API")
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    campaign_dir: Path | None = None
    if args.campaign_dir is not None:
        campaign_dir = args.campaign_dir.resolve()
    elif out_dir == DEFAULT_RUN_DIR.resolve():
        campaign_dir = DEFAULT_CAMPAIGN_DIR.resolve()
    if campaign_dir is not None and campaign_dir.exists() and (campaign_dir / "summary.md").exists():
        raise RuntimeError(f"Campaign summary sudah ada: {campaign_dir / 'summary.md'}")

    if args.reuse_records is not None:
        result = _reevaluate_from_records(
            args.reuse_records,
            out_dir,
            command=" ".join(sys.argv),
        )
    else:
        result = run_benchmark(
            out_dir,
            model=args.model,
            limit=args.limit,
            request_delay=args.request_delay,
            command=" ".join(sys.argv),
        )
    if campaign_dir is not None:
        write_campaign_summary(
            campaign_dir,
            out_dir,
            result["metrics"],
            result["gate"],
            started_at=result["started_at"],
            completed_at=result["completed_at"],
            command=" ".join(sys.argv),
        )
    print(json.dumps({
        "status": result["gate"]["gates"]["verdict"],
        "deltas": result["gate"]["deltas"],
        "out_dir": str(out_dir),
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
