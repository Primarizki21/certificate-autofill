"""Benchmark terkontrol: lazy fallback Gemini 8F saat Jev 1.16 gagal.

Semua dokumen dipaksa Jev gagal (tanpa panggilan Jev), lalu:
1. Gemini 6F dieksekusi sebagai jalur utama.
2. Karena Jev gagal, Gemini 8F dieksekusi lazy sekali per dokumen.
3. Field klasifikasi 8F yang tersedia dipakai; field Jev lain jatuh ke rule mapper.

Baseline A/B/C0/C dibaca dari campaign EXP-JEV-GEMINI-6F-003 yang immutable.
Artefak 5 format ditulis ke campaign baru yang immutable.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.services.field_extractor import ExtractedValue
from app.services.form_mapper import map_fields_to_form
from app.services.gemini_extractor import (
    SYSTEM_INSTRUCTION_8F,
    USER_PROMPT_TEMPLATE_8F,
    normalize_llm_json,
)
from tests.benchmark_jev_gemini_6f import (
    CORE_6_FIELDS,
    DEFAULT_GT,
    DEFAULT_MODEL,
    DEFAULT_RAW_DIR,
    EVAL_FIELDS,
    FIELD_GT_COLUMNS,
    GEMINI_6F_SYSTEM,
    GEMINI_6F_USER,
    GEMINI_8F_TARGETS,
    GEMINI_FACTUAL_FIELDS,
    JEV_FIELDS,
    _call_gemini,
    _extracted_from_norm,
    _git_commit,
    _meta_summary,
    _now_iso,
    _read_env_key,
    _sha256_file,
    _write_xlsx,
    build_lazy_extracted,
    evaluate_predictions,
)
from tests.gemini_client import GeminiClient

CAMPAIGN_ID = "CAMPAIGN-JEV-LAZY-FALLBACK-001"
EXP_ID = "EXP-JEV-LAZY-FALLBACK-001"
BASELINE_CAMPAIGN_ID = "CAMPAIGN-JEV-GEMINI-6F-003"
BASELINE_EXP_ID = "EXP-JEV-GEMINI-6F-003"
BASELINE_DIR = (
    REPO_ROOT
    / "docs/experiments"
    / BASELINE_CAMPAIGN_ID
    / "runs"
    / BASELINE_EXP_ID
)
DEFAULT_CAMPAIGN_DIR = REPO_ROOT / "docs/experiments" / CAMPAIGN_ID
DEFAULT_RUN_DIR = DEFAULT_CAMPAIGN_DIR / "runs" / EXP_ID

BASELINE_VARIANTS = (
    "A_control_8f_jev",
    "B_lean_6f_jev",
    "C0_8f_rules_fallback",
    "C_6f_rules_fallback",
)
LAZY_VARIANT = "L_lazy_8f_on_jev_failure"
ALL_VARIANTS = BASELINE_VARIANTS + (LAZY_VARIANT,)

SIMULATED_JEV_META: dict[str, Any] = {
    "status": "error",
    "jev_status": "error",
    "fallback_reason": "simulated_jev_failure",
    "error": "SimulatedJevFailure",
    "error_type": "SimulatedJevFailure",
    "latency_s": 0.0,
    "prompt_tokens": 0,
    "candidates_tokens": 0,
    "total_tokens": 0,
    "cost_usd": 0.0,
    "cost_idr": 0.0,
}


def _missing_jev_fields(jev_fields: dict[str, ExtractedValue] | None) -> list[str]:
    missing: list[str] = []
    for field in JEV_FIELDS:
        value = (jev_fields or {}).get(field)
        if value is None or not getattr(value, "value", None):
            missing.append(field)
    return missing


def should_invoke_8f_fallback(jev_fields: dict[str, ExtractedValue] | None) -> bool:
    return bool(_missing_jev_fields(jev_fields))


def execute_lazy_fallback(
    raw_text: str,
    *,
    primary_call: Callable[[str], tuple[dict[str, str | None], dict[str, Any]]],
    fallback_call: Callable[[str], tuple[dict[str, str | None], dict[str, Any]]],
    jev_call: Callable[[str], tuple[dict[str, ExtractedValue] | None, dict[str, Any]]],
    force_jev_failure: bool,
) -> dict[str, Any]:
    norm_6f, meta_6f_raw = primary_call(raw_text)
    meta_6f = _meta_summary(meta_6f_raw)
    if force_jev_failure:
        jev_fields: dict[str, ExtractedValue] | None = None
        jev_meta = _meta_summary(SIMULATED_JEV_META)
    else:
        try:
            jev_fields, jev_meta_raw = jev_call(raw_text)
            jev_meta = _meta_summary(jev_meta_raw)
        except Exception as exc:
            jev_fields = None
            jev_meta = _meta_summary(
                {
                    **SIMULATED_JEV_META,
                    "error": f"{type(exc).__name__}: {exc}",
                    "error_type": type(exc).__name__,
                }
            )
    fallback_called = should_invoke_8f_fallback(jev_fields)
    norm_8f: dict[str, str | None] = {}
    meta_8f = _meta_summary(None)
    if fallback_called:
        try:
            norm_8f, meta_8f_raw = fallback_call(raw_text)
            meta_8f = _meta_summary(meta_8f_raw)
        except Exception as exc:
            meta_8f = _meta_summary(
                {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "error_type": type(exc).__name__,
                }
            )
    extracted_6f = _extracted_from_norm(raw_text, norm_6f, GEMINI_FACTUAL_FIELDS)
    extracted_8f = (
        _extracted_from_norm(raw_text, norm_8f, GEMINI_8F_TARGETS)
        if fallback_called
        else {}
    )
    lazy_extracted, applied_jev, fallback_used = build_lazy_extracted(
        extracted_6f,
        extracted_8f,
        jev_fields,
    )
    return {
        "extracted": lazy_extracted,
        "gemini_6f": meta_6f,
        "gemini_8f": meta_8f,
        "jev": jev_meta,
        "fallback_called": fallback_called,
        "applied_jev_fields": applied_jev,
        "lazy_fallback_used": fallback_used,
    }


def _field_metrics(
    records: list[dict[str, Any]],
    variant: str,
) -> dict[str, dict[str, Any]]:
    n_docs = len(records)
    fields: dict[str, dict[str, Any]] = {}
    for field in EVAL_FIELDS:
        exact = sum(
            int(
                bool(
                    ((record.get("eval") or {}).get(variant) or {})
                    .get(field, {})
                    .get("exact")
                )
            )
            for record in records
        )
        fuzzy = sum(
            int(
                bool(
                    ((record.get("eval") or {}).get(variant) or {})
                    .get(field, {})
                    .get("fuzzy")
                )
            )
            for record in records
        )
        fields[field] = {
            "exact_count": exact,
            "exact_pct": round(100.0 * exact / max(n_docs, 1), 2),
            "fuzzy_count": fuzzy,
            "fuzzy_pct": round(100.0 * fuzzy / max(n_docs, 1), 2),
        }
    return fields


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


def aggregate_lazy(records: list[dict[str, Any]]) -> dict[str, Any]:
    n_docs = len(records)
    fields = _field_metrics(records, LAZY_VARIANT)
    all_exact = sum(fields[f]["exact_count"] for f in EVAL_FIELDS)
    all_fuzzy = sum(fields[f]["fuzzy_count"] for f in EVAL_FIELDS)
    core_exact = sum(fields[f]["exact_count"] for f in CORE_6_FIELDS)
    core_fuzzy = sum(fields[f]["fuzzy_count"] for f in CORE_6_FIELDS)
    record_exact = sum(
        1
        for record in records
        if all(
            bool(
                ((record.get("eval") or {}).get(LAZY_VARIANT) or {})
                .get(field, {})
                .get("exact")
            )
            for field in EVAL_FIELDS
        )
    )
    core_record_exact = sum(
        1
        for record in records
        if all(
            bool(
                ((record.get("eval") or {}).get(LAZY_VARIANT) or {})
                .get(field, {})
                .get("exact")
            )
            for field in CORE_6_FIELDS
        )
    )
    raw_role_present = sum(
        1
        for record in records
        if (record.get("predictions") or {}).get(LAZY_VARIANT, {}).get("raw_role")
    )
    lazy_meta = [record.get("lazy_meta") or {} for record in records]
    gem6 = [item.get("gemini_6f") or {} for item in lazy_meta]
    gem8 = [item.get("gemini_8f") or {} for item in lazy_meta]

    fallback_docs = sum(1 for item in lazy_meta if item.get("fallback_called"))
    gem8_calls = fallback_docs
    gemini_errors = sum(
        1
        for item in gem6
        if item.get("status") != "success"
    ) + sum(
        1
        for item in lazy_meta
        if item.get("fallback_called")
        and (item.get("gemini_8f") or {}).get("status") != "success"
    )
    combined_cost_usd = [float(a.get("cost_usd", 0) or 0) + float(b.get("cost_usd", 0) or 0) for a, b in zip(gem6, gem8)]
    combined_cost_idr = [float(a.get("cost_idr", 0) or 0) + float(b.get("cost_idr", 0) or 0) for a, b in zip(gem6, gem8)]
    combined_latency = [float(a.get("latency_s", 0) or 0) + float(b.get("latency_s", 0) or 0) for a, b in zip(gem6, gem8)]
    combined_prompt = [float(a.get("prompt_tokens", 0) or 0) + float(b.get("prompt_tokens", 0) or 0) for a, b in zip(gem6, gem8)]
    combined_cand = [float(a.get("candidates_tokens", 0) or 0) + float(b.get("candidates_tokens", 0) or 0) for a, b in zip(gem6, gem8)]
    combined_tokens = [float(a.get("total_tokens", 0) or 0) + float(b.get("total_tokens", 0) or 0) for a, b in zip(gem6, gem8)]
    return {
        "label": "Jev gagal -> lazy Gemini 8F fallback",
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
            "exact_count": record_exact,
            "exact_pct": round(100.0 * record_exact / max(n_docs, 1), 2),
        },
        "core_6_record_exact": {
            "exact_count": core_record_exact,
            "exact_pct": round(100.0 * core_record_exact / max(n_docs, 1), 2),
        },
        "raw_role_present_pct": round(100.0 * raw_role_present / max(n_docs, 1), 2),
        "tokens": {
            "gemini_prompt_avg": round(statistics.mean(combined_prompt), 1) if combined_prompt else 0.0,
            "gemini_candidates_avg": round(statistics.mean(combined_cand), 1) if combined_cand else 0.0,
            "gemini_total_avg": round(statistics.mean(combined_tokens), 1) if combined_tokens else 0.0,
            "jev_prompt_avg": 0.0,
            "jev_candidates_avg": 0.0,
            "jev_total_avg": 0.0,
            "gemini_prompt_total": int(sum(combined_prompt)),
            "gemini_total_total": int(sum(combined_tokens)),
            "jev_total_total": 0,
        },
        "cost": {
            "total_usd": round(sum(combined_cost_usd), 6),
            "total_idr": round(sum(combined_cost_idr), 2),
            "per_doc_idr": round(sum(combined_cost_idr) / max(n_docs, 1), 4),
            "extra_8f_calls": gem8_calls,
        },
        "latency": {
            "mean_s": round(statistics.mean(combined_latency), 4) if combined_latency else 0.0,
            "p95_s": round(_p95(combined_latency), 4),
        },
        "errors": gemini_errors,
        "fallback_docs": fallback_docs,
        "jev_failure_docs": sum(
            1 for item in lazy_meta if (item.get("jev") or {}).get("status") != "success"
        ),
        "gemini_6f_calls": len(gem6),
    }


def _summary_row(item: dict[str, Any], variant: str) -> dict[str, Any]:
    fields = item["field_metrics"]
    return {
        "variant": variant,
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


def build_gates(metrics: dict[str, dict[str, Any]], n_docs: int) -> dict[str, Any]:
    a = metrics["A_control_8f_jev"]
    b = metrics["B_lean_6f_jev"]
    c0 = metrics["C0_8f_rules_fallback"]
    c = metrics["C_6f_rules_fallback"]
    l = metrics[LAZY_VARIANT]
    field_deltas = {
        field: round(
            l["field_metrics"][field]["exact_pct"]
            - a["field_metrics"][field]["exact_pct"],
            2,
        )
        for field in EVAL_FIELDS
    }
    max_field_drop = max(0.0, max(-delta for delta in field_deltas.values()))
    all_delta = round(l["all_cells"]["exact_pct"] - a["all_cells"]["exact_pct"], 2)
    core_delta = round(l["core_6"]["exact_pct"] - a["core_6"]["exact_pct"], 2)
    c0_delta = round(l["all_cells"]["exact_pct"] - c0["all_cells"]["exact_pct"], 2)
    c_delta = round(l["all_cells"]["exact_pct"] - c["all_cells"]["exact_pct"], 2)
    cost_delta_pct = round(
        100.0 * (l["cost"]["per_doc_idr"] - a["cost"]["per_doc_idr"])
        / max(a["cost"]["per_doc_idr"], 1e-9),
        2,
    )
    p95_delta = round(l["latency"]["p95_s"] - a["latency"]["p95_s"], 4)
    gates = {
        "lazy_fallback_called_once_per_failed_doc": (
            l["fallback_docs"] == n_docs and l["cost"]["extra_8f_calls"] == n_docs
        ),
        "gemini_6f_and_8f_no_api_error": l["errors"] == 0,
        "all_cells_within_1pt_of_A": all_delta >= -1.0,
        "core_6_within_1pt_of_A": core_delta >= -1.0,
        "per_field_within_1pt_of_A": max_field_drop <= 1.0,
        "worst_case_cost_not_above_A": cost_delta_pct <= 0.0,
        "worst_case_p95_not_above_A_0_05s": p95_delta <= 0.05,
        "beats_rule_fallback_C0": c0_delta > 0.0,
        "beats_rule_fallback_C": c_delta > 0.0,
    }
    gates["verdict"] = "PASS" if all(gates.values()) else "FAIL"
    deltas = {
        "L_vs_A_all_cells_pt": all_delta,
        "L_vs_A_core_6_pt": core_delta,
        "L_vs_A_max_field_drop_pt": round(max_field_drop, 2),
        "L_vs_A_field_deltas_pt": field_deltas,
        "L_vs_A_cost_delta_pct": cost_delta_pct,
        "L_vs_A_p95_delta_s": p95_delta,
        "L_vs_C0_all_cells_pt": c0_delta,
        "L_vs_C_all_cells_pt": c_delta,
        "fallback_docs": l["fallback_docs"],
        "jev_failure_docs": l["jev_failure_docs"],
    }
    return {"gates": gates, "deltas": deltas}


def _load_baseline() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    metrics_path = BASELINE_DIR / "metrics.json"
    records_path = BASELINE_DIR / "per_cert_results.jsonl"
    if not metrics_path.exists() or not records_path.exists():
        raise FileNotFoundError(
            f"Baseline campaign tidak ditemukan: {BASELINE_DIR}; jalankan EXP-JEV-GEMINI-6F-003 dulu"
        )
    baseline_metrics = json.loads(metrics_path.read_text(encoding="utf-8"))["variants"]
    baseline_records = [
        json.loads(line)
        for line in records_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return baseline_metrics, baseline_records


def _prompt_registry(out_dir: Path) -> None:
    lines = [
        f"# Prompt Registry - {EXP_ID}",
        "",
        "Skenario: Jev 1.16 gagal total disimulasikan pada semua dokumen; Gemini 6F adalah jalur utama dan Gemini 8F dipanggil lazy setelah kegagalan Jev.",
        "",
        "## 1. Gemini 6F (primary)",
        "### System Instruction",
        "```text",
        GEMINI_6F_SYSTEM,
        "```",
        "### User Prompt Template",
        "```text",
        GEMINI_6F_USER,
        "```",
        "",
        "## 2. Gemini 8F (lazy fallback setelah Jev gagal)",
        "### System Instruction",
        "```text",
        SYSTEM_INSTRUCTION_8F,
        "```",
        "### User Prompt Template",
        "```text",
        USER_PROMPT_TEMPLATE_8F,
        "```",
        "",
        "## 3. Jev 1.16",
        "Tidak dipanggil dalam run ini; status kegagalan disuntikkan secara terkontrol (`simulated_jev_failure`).",
        "",
        "## 4. Analisis Perubahan",
        "- Prompt 6F menghapus aturan `tingkat` dan `jenis_penyelenggara` dari prompt produksi 8F.",
        "- Prompt 8F fallback hanya menyuplai `tingkat` dan `jenis_penyelenggara`; `jenis_kegiatan` dan `prestasi_partisipasi_jabatan` tetap berasal dari rule mapper.",
    ]
    (out_dir / "prompt_registry.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_artifacts(
    out_dir: Path,
    records: list[dict[str, Any]],
    baseline_metrics: dict[str, dict[str, Any]],
    lazy_metrics: dict[str, Any],
    gate: dict[str, Any],
    *,
    gt_path: Path,
    raw_dir: Path,
    model: str,
    command: str,
    started_at: str,
    completed_at: str,
) -> None:
    metrics = {key: baseline_metrics[key] for key in BASELINE_VARIANTS}
    metrics[LAZY_VARIANT] = lazy_metrics
    summary_rows = [_summary_row(metrics[key], key) for key in ALL_VARIANTS]

    eval_rows: list[dict[str, Any]] = []
    doc_rows: list[dict[str, Any]] = []
    for record in records:
        lazy_meta = record.get("lazy_meta") or {}
        doc_rows.append(
            {
                "stem": record.get("stem"),
                "jev_status": (lazy_meta.get("jev") or {}).get("status"),
                "applied_jev_fields": ",".join(
                    lazy_meta.get("applied_jev_fields") or []
                ),
                "lazy_fallback_used": ",".join(
                    lazy_meta.get("lazy_fallback_used") or []
                ),
                "error": record.get("error"),
                "raw_text_file": record.get("raw_text_file"),
            }
        )
        for variant in ALL_VARIANTS:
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

    # Reuse writer Excel; it reads the same column names used by campaign 003.
    _write_xlsx(out_dir, summary_rows, eval_rows, doc_rows)
    _prompt_registry(out_dir)

    dataset_hash = _sha256_file(gt_path)
    metrics_payload = {
        "campaign_id": CAMPAIGN_ID,
        "experiment_id": EXP_ID,
        "baseline": {
            "campaign_id": BASELINE_CAMPAIGN_ID,
            "experiment_id": BASELINE_EXP_ID,
            "records": str((BASELINE_DIR / "per_cert_results.jsonl").relative_to(REPO_ROOT)),
        },
        "model": model,
        "dataset": {
            "path": str(gt_path.relative_to(REPO_ROOT)) if gt_path.is_relative_to(REPO_ROOT) else str(gt_path),
            "sha256": dataset_hash,
            "n_docs": len(records),
        },
        "raw_texts_dir": str(raw_dir.relative_to(REPO_ROOT)) if raw_dir.is_relative_to(REPO_ROOT) else str(raw_dir),
        "variants": metrics,
        "gate": gate,
        "generated_at": completed_at,
    }
    (out_dir / "metrics.json").write_text(
        json.dumps(metrics_payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    manifest = {
        "campaign_id": CAMPAIGN_ID,
        "experiment_id": EXP_ID,
        "role": "child_run",
        "parent_id": CAMPAIGN_ID,
        "related_campaign_id": BASELINE_CAMPAIGN_ID,
        "integration_branch": "feat/jev-backend-integration",
        "started_at": started_at,
        "completed_at": completed_at,
        "commit": _git_commit(),
        "command": command,
        "model": model,
        "dataset": str(gt_path.relative_to(REPO_ROOT)) if gt_path.is_relative_to(REPO_ROOT) else str(gt_path),
        "dataset_sha256": dataset_hash,
        "raw_texts_dir": str(raw_dir.relative_to(REPO_ROOT)) if raw_dir.is_relative_to(REPO_ROOT) else str(raw_dir),
        "variants": list(ALL_VARIANTS),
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
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    a = metrics["A_control_8f_jev"]
    b = metrics["B_lean_6f_jev"]
    c0 = metrics["C0_8f_rules_fallback"]
    c = metrics["C_6f_rules_fallback"]
    l = metrics[LAZY_VARIANT]
    deltas = gate["deltas"]
    lines = [
        f"# {EXP_ID} - Ringkasan Eksperimen",
        "",
        "## Tujuan dan Hipotesis",
        "Menguji jalur lazy fallback Gemini 8F saat Jev 1.16 gagal total. Hipotesis: dengan fallback 8F, akurasi field klasifikasi pulih mendekati kontrol A tanpa memanggil 8F saat Jev sukses.",
        "",
        f"- Dataset: `{metrics_payload['dataset']['path']}` (N={len(records)}, sha256 `{dataset_hash[:16]}...`)",
        f"- Baseline: `{BASELINE_CAMPAIGN_ID}` / `{BASELINE_EXP_ID}` (immutable)",
        f"- Model Gemini: `{model}`; Jev: `jev-1.16` disimulasikan gagal pada {deltas['jev_failure_docs']} dokumen",
        f"- Waktu: {started_at} s.d. {completed_at}",
        f"- Command: `{command}`",
        "",
        "## Tabel Komparasi Historis",
        "",
        "| Varian | Core 6 Exact | All Cells Exact | Record Exact | Tingkat | Jenis Penyelenggara | Jenis Kegiatan | Prestasi | Gemini Prompt Tok | Biaya/Doc | Latency Mean/P95 | Error |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ALL_VARIANTS:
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
        f"- Lazy 8F vs A all-cells: **{deltas['L_vs_A_all_cells_pt']:+.2f} pt**; core 6: **{deltas['L_vs_A_core_6_pt']:+.2f} pt**; max field drop: **{deltas['L_vs_A_max_field_drop_pt']:.2f} pt**.",
        f"- Lazy 8F vs A biaya: **{deltas['L_vs_A_cost_delta_pct']:+.2f}%** per dokumen; latency p95: **{deltas['L_vs_A_p95_delta_s']:+.4f}s**.",
        f"- Lazy 8F vs C0 rule fallback: **{deltas['L_vs_C0_all_cells_pt']:+.2f} pt**; vs C: **{deltas['L_vs_C_all_cells_pt']:+.2f} pt**.",
        f"- Jev failure docs: **{deltas['jev_failure_docs']}/{len(records)}**; fallback 8F calls: **{deltas['fallback_docs']}/{len(records)}**.",
        f"- Verdict keseluruhan: **{gate['gates']['verdict']}**.",
    ]
    for name, value in gate["gates"].items():
        if name != "verdict":
            lines.append(f"- `{name}`: {'PASS' if value else 'FAIL'}")
    lines += [
        "",
        "## Bedah Keunggulan dan Akar Masalah",
        f"- Lazy fallback mengeksekusi Gemini 8F untuk semua {l['fallback_docs']} dokumen yang Jev-nya gagal; field `tingkat` dan `jenis_penyelenggara` kembali mendekati kontrol: {l['field_metrics']['tingkat']['exact_pct']:.2f}% / {l['field_metrics']['jenis_penyelenggara']['exact_pct']:.2f}%.",
        f"- Masalah utama: prompt 8F produksi hanya memuat `tingkat` dan `jenis_penyelenggara`, tidak memuat `jenis_kegiatan` dan `prestasi_partisipasi_jabatan`. Kedua field itu jatuh ke rule mapper: {l['field_metrics']['jenis_kegiatan']['exact_pct']:.2f}% dan {l['field_metrics']['prestasi_partisipasi_jabatan']['exact_pct']:.2f}% vs kontrol A {a['field_metrics']['jenis_kegiatan']['exact_pct']:.2f}% / {a['field_metrics']['prestasi_partisipasi_jabatan']['exact_pct']:.2f}%.",
        f"- Biaya worst-case 6F + 8F per dokumen Rp{l['cost']['per_doc_idr']:.4f} vs A Rp{a['cost']['per_doc_idr']:.4f}; p95 {l['latency']['p95_s']:.3f}s vs {a['latency']['p95_s']:.3f}s. Angka ini adalah worst-case semua Jev gagal; biaya rata-rata produksi bergantung pada failure rate.",
        "",
        "### Contoh Kasus Konkret",
    ]
    mismatch_examples: list[dict[str, Any]] = []
    for record in records:
        if len(mismatch_examples) >= 5:
            break
        diffs = []
        for field in EVAL_FIELDS:
            item_l = ((record.get("eval") or {}).get(LAZY_VARIANT) or {}).get(field, {})
            item_a = ((record.get("eval") or {}).get("A_control_8f_jev") or {}).get(field, {})
            if item_l and not item_l.get("exact") and item_a.get("exact"):
                diffs.append(
                    {
                        "field": field,
                        "expected": item_l.get("expected"),
                        "lazy": item_l.get("actual"),
                        "control_A": item_a.get("actual"),
                    }
                )
        if diffs:
            mismatch_examples.append({"stem": record.get("stem"), "diffs": diffs[:4]})
    lines.append(f"`{json.dumps(mismatch_examples, ensure_ascii=False)}`")
    lines += [
        "",
        "## Keterbatasan dan Open Frontier",
        "- Run ini mensimulasikan Jev gagal total pada semua dokumen; tidak mengukur failure rate nyata atau fallback parsial.",
        "- Gemini 8F fallback hanya dipanggil pada jalur gagal; unit test membedakan pemanggilan saat Jev sukses vs gagal.",
        "- Kandidat perbaikan: fallback prompt yang juga mengklasifikasikan `jenis_kegiatan` dan `prestasi_partisipasi_jabatan`, atau retry Jev/fallback classifier lain; jangan menganggap 8F saja sebagai pengganti penuh Jev.",
        "- Folder run ini immutable; jangan menimpa artefak campaign 003 atau folder ini.",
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
    lines = [
        f"# {CAMPAIGN_ID} - Campaign Summary",
        "",
        "## Tujuan dan Hipotesis",
        "Menguji apakah lazy fallback Gemini 8F saat Jev 1.16 gagal mengembalikan akurasi klasifikasi ke kontrol, dengan 8F hanya dipanggil ketika Jev tidak tersedia.",
        f"- Rentang waktu: {started_at} s.d. {completed_at}",
        "- Baseline: `CAMPAIGN-JEV-GEMINI-6F-003` (immutable, N=104)",
        f"- Command: `{command}`",
        "",
        "## Lineage",
        "- `CAMPAIGN-JEV-GEMINI-6F-003` -> controlled failure run `EXP-JEV-LAZY-FALLBACK-001`.",
        "- Tidak ada perubahan produksi; pengetesan jalur lazy memakai runner benchmark.",
        "",
        "## Hasil",
        "| Varian | All Cells Exact | Core 6 Exact | Jenis Kegiatan | Prestasi | Biaya/Doc | p95 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ALL_VARIANTS:
        m = metrics[key]
        lines.append(
            f"| `{key}` | {m['all_cells']['exact_pct']:.2f}% | {m['core_6']['exact_pct']:.2f}% | "
            f"{m['field_metrics']['jenis_kegiatan']['exact_pct']:.2f}% | "
            f"{m['field_metrics']['prestasi_partisipasi_jabatan']['exact_pct']:.2f}% | "
            f"Rp{m['cost']['per_doc_idr']:.4f} | {m['latency']['p95_s']:.3f}s |"
        )
    lines += [
        "",
        f"- Lazy 8F vs A: all-cells {gate['deltas']['L_vs_A_all_cells_pt']:+.2f} pt; core-6 {gate['deltas']['L_vs_A_core_6_pt']:+.2f} pt; max field drop {gate['deltas']['L_vs_A_max_field_drop_pt']:.2f} pt.",
        f"- Lazy 8F vs C0 rule: all-cells {gate['deltas']['L_vs_C0_all_cells_pt']:+.2f} pt.",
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
        "## Keputusan dan Open Frontier",
        "- Hasil menunjukkan fallback 8F saja tidak menutup dua field klasifikasi Jev (`jenis_kegiatan`, `prestasi_partisipasi_jabatan`); keputusan produksi menunggu fallback yang mencakup empat field atau retry Jev.",
        "- Jangan menimpa artefak campaign ini atau campaign 003.",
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
            "baseline": "docs/experiments/CAMPAIGN-JEV-GEMINI-6F-003/runs/EXP-JEV-GEMINI-6F-003/per_cert_results.jsonl",
        },
        "children": [str(rel)],
        "status": gate["gates"]["verdict"],
        "gates": gate,
        "supersession": None,
    }
    (campaign_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def run_benchmark(
    out_dir: Path,
    *,
    gt_path: Path = DEFAULT_GT,
    raw_dir: Path = DEFAULT_RAW_DIR,
    limit: int | None = None,
    model: str = DEFAULT_MODEL,
    request_delay: float = 0.1,
    command: str = "",
    force_jev_failure: bool = True,
) -> dict[str, Any]:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise RuntimeError(
            f"Folder eksperimen sudah ada dan tidak boleh ditimpa (B14): {out_dir}"
        )
    if not gt_path.exists():
        raise FileNotFoundError(f"Ground truth tidak ditemukan: {gt_path}")
    if not raw_dir.exists():
        raise FileNotFoundError(f"Raw OCR dir tidak ditemukan: {raw_dir}")
    if not force_jev_failure:
        raise ValueError("Runtime benchmark ini hanya untuk force_jev_failure=True")

    baseline_metrics, baseline_records = _load_baseline()
    baseline_by_stem = {record["stem"]: record for record in baseline_records}
    with gt_path.open(encoding="utf-8") as handle:
        gt_rows = list(csv.DictReader(handle))
    if limit and limit > 0:
        gt_rows = gt_rows[:limit]
    if any(
        Path(str(row.get("Nama File") or "")).stem not in baseline_by_stem
        for row in gt_rows
    ):
        raise RuntimeError("Dataset/GT tidak cocok dengan baseline campaign 003")
    if not limit and len(gt_rows) != len(baseline_records):
        raise RuntimeError("Jumlah dokumen dataset tidak cocok dengan baseline campaign 003")

    client = GeminiClient(
        api_key=_read_env_key(),
        default_model=model,
        request_delay=request_delay,
        max_retries=3,
        timeout_s=60.0,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    started_at = _now_iso()
    records: list[dict[str, Any]] = []
    for idx, row in enumerate(gt_rows, start=1):
        fname = str(row.get("Nama File") or "").strip()
        stem = Path(fname).stem
        baseline = baseline_by_stem[stem]
        raw_path = raw_dir / f"{stem}.txt"
        if not raw_path.exists():
            raise FileNotFoundError(f"Raw OCR tidak ditemukan: {raw_path}")
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")

        def primary_call(text: str):
            return _call_gemini(
                client,
                GEMINI_6F_USER.format(raw_ocr_text=text),
                GEMINI_6F_SYSTEM,
                model,
            )

        def fallback_call(text: str):
            return _call_gemini(
                client,
                USER_PROMPT_TEMPLATE_8F.format(raw_ocr_text=text),
                SYSTEM_INSTRUCTION_8F,
                model,
            )

        result = execute_lazy_fallback(
            raw_text,
            primary_call=primary_call,
            fallback_call=fallback_call,
            jev_call=lambda text: (None, SIMULATED_JEV_META),
            force_jev_failure=True,
        )
        mapped = map_fields_to_form(
            result["extracted"],
            tahun_akademik="2024/2025",
            bukti_fisik="Sertifikat",
        )
        lazy_predictions = {
            field: getattr(mapped.get(field), "value", None)
            for field in EVAL_FIELDS
        }
        lazy_predictions["raw_role"] = getattr(mapped.get("raw_role"), "value", None)
        lazy_eval = evaluate_predictions(lazy_predictions, baseline["gt"])

        record: dict[str, Any] = {
            "stem": stem,
            "raw_text_file": str(raw_path.relative_to(REPO_ROOT)) if raw_path.is_relative_to(REPO_ROOT) else str(raw_path),
            "gt": baseline["gt"],
            "predictions": {
                variant: baseline["predictions"][variant]
                for variant in BASELINE_VARIANTS
            },
            "eval": {
                variant: baseline["eval"][variant]
                for variant in BASELINE_VARIANTS
            },
            "lazy_meta": {
                "gemini_6f": result["gemini_6f"],
                "gemini_8f": result["gemini_8f"],
                "jev": result["jev"],
                "fallback_called": result["fallback_called"],
                "applied_jev_fields": result["applied_jev_fields"],
                "lazy_fallback_used": result["lazy_fallback_used"],
            },
            "error": None,
        }
        record["predictions"][LAZY_VARIANT] = lazy_predictions
        record["eval"][LAZY_VARIANT] = lazy_eval
        records.append(record)
        if idx % 10 == 0 or idx == len(gt_rows):
            print(f"progress {idx}/{len(gt_rows)} ({stem})", flush=True)

    completed_at = _now_iso()
    lazy_metrics = aggregate_lazy(records)
    metrics = {key: baseline_metrics[key] for key in BASELINE_VARIANTS}
    metrics[LAZY_VARIANT] = lazy_metrics
    gate = build_gates(metrics, len(records))
    write_artifacts(
        out_dir,
        records,
        baseline_metrics,
        lazy_metrics,
        gate,
        gt_path=gt_path,
        raw_dir=raw_dir,
        model=model,
        command=command or " ".join(sys.argv),
        started_at=started_at,
        completed_at=completed_at,
    )
    return {
        "metrics": metrics,
        "gate": gate,
        "records": records,
        "started_at": started_at,
        "completed_at": completed_at,
        "n_docs": len(records),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark lazy fallback Gemini 8F saat Jev gagal")
    parser.add_argument("--limit", type=int, default=None, help="Batasi jumlah dokumen (smoke test)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model Gemini")
    parser.add_argument("--request-delay", type=float, default=0.1, help="Jeda antar request Gemini (detik)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_RUN_DIR, help="Folder child run (immutable)")
    parser.add_argument("--campaign-dir", type=Path, default=None, help="Folder parent campaign")
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    campaign_dir: Path | None = None
    if args.campaign_dir is not None:
        campaign_dir = args.campaign_dir.resolve()
    elif out_dir == DEFAULT_RUN_DIR.resolve():
        campaign_dir = DEFAULT_CAMPAIGN_DIR.resolve()
    if campaign_dir is not None and (campaign_dir / "summary.md").exists():
        raise RuntimeError(f"Campaign summary sudah ada: {campaign_dir / 'summary.md'}")

    result = run_benchmark(
        out_dir,
        model=args.model,
        limit=args.limit,
        request_delay=args.request_delay,
        command=" ".join(sys.argv),
        force_jev_failure=True,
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
    print(
        json.dumps(
            {
                "status": result["gate"]["gates"]["verdict"],
                "deltas": result["gate"]["deltas"],
                "gates": result["gate"]["gates"],
                "out_dir": str(out_dir),
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
