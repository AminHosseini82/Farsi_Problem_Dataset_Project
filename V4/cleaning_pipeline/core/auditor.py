"""Read-only dataset pre-auditor and batch preparation engine."""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.checks import (
    audit_single_record,
    compute_record_hash,
    normalize_key,
)
from cleaning_pipeline.core.config import (
    AUDIT_REPORT_PATH,
    CLEANING_DIR,
    CLEANING_STATE_PATH,
    FINAL_DATASET_PATH,
)

_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2, "none": 3}


def atomic_write_json(
    path: Path, data: Any, *, indent: int = 2, trailing_newline: bool = True
) -> None:
    """Write JSON atomically using UTF-8 and LF line endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    if trailing_newline:
        text += "\n"
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp_path, path)


def load_dataset_safe(dataset_path: Path) -> list[dict[str, Any]]:
    """Load JSON dataset safely, surfacing exact line/col on JSONDecodeError."""
    if not dataset_path.exists():
        raise FileNotFoundError(f"Dataset file not found: {dataset_path}")
    raw = dataset_path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Malformed JSON in {dataset_path} at line {exc.lineno}, col {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(data, list):
        raise ValueError(f"Expected top-level JSON array in {dataset_path}, got {type(data).__name__}")
    return data


def _max_severity(issues: list[dict[str, str]]) -> str:
    if not issues:
        return "none"
    return min((i.get("severity", "low") for i in issues), key=lambda s: _SEVERITY_RANK.get(s, 3))


def audit_dataset(
    dataset_path: Path = FINAL_DATASET_PATH,
    report_path: Path = AUDIT_REPORT_PATH,
) -> dict[str, Any]:
    """Run deterministic pre-audit over dataset_path without mutating it."""
    records = load_dataset_safe(dataset_path)

    seen_correct: dict[str, str] = {}
    seen_incorrect: dict[str, str] = {}
    issue_code_counts: Counter[str] = Counter()
    severity_counts: Counter[str] = Counter()
    subcategory_counts: Counter[str] = Counter()

    record_index: list[dict[str, Any]] = []
    flagged_records: list[dict[str, Any]] = []
    total_errors = 0

    for idx, rec in enumerate(records):
        rec_id = f"REC-{idx:04d}"
        rec_hash = compute_record_hash(rec) if isinstance(rec, dict) else ""
        issues = audit_single_record(rec)

        if isinstance(rec, dict):
            errs = rec.get("errors", [])
            if isinstance(errs, list):
                total_errors += len(errs)
                for err in errs:
                    if isinstance(err, dict):
                        sub = err.get("error_subcategory", "UNKNOWN")
                        subcategory_counts[sub] += 1

            c_key = normalize_key(rec.get("correct_text", "")) if isinstance(rec.get("correct_text"), str) else ""
            if c_key:
                if c_key in seen_correct:
                    issues.append(
                        {
                            "code": "duplicate_correct_text",
                            "severity": "medium",
                            "detail": f"Normalized correct_text duplicates {seen_correct[c_key]}",
                        }
                    )
                else:
                    seen_correct[c_key] = rec_id

            i_key = normalize_key(rec.get("incorrect_text", "")) if isinstance(rec.get("incorrect_text"), str) else ""
            if i_key:
                if i_key in seen_incorrect:
                    issues.append(
                        {
                            "code": "duplicate_incorrect_text",
                            "severity": "medium",
                            "detail": f"Normalized incorrect_text duplicates {seen_incorrect[i_key]}",
                        }
                    )
                else:
                    seen_incorrect[i_key] = rec_id

        for issue in issues:
            issue_code_counts[issue["code"]] += 1
            severity_counts[issue["severity"]] += 1

        max_sev = _max_severity(issues)
        entry_summary = {
            "record_id": rec_id,
            "original_index": idx,
            "record_hash": rec_hash,
            "flagged": bool(issues),
            "max_severity": max_sev,
            "issue_codes": [i["code"] for i in issues],
        }
        record_index.append(entry_summary)
        if issues:
            flagged_records.append({**entry_summary, "issues": issues})

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset_path": str(dataset_path),
        "total_records": len(records),
        "total_errors": total_errors,
        "flagged_records_count": len(flagged_records),
        "clean_records_count": len(records) - len(flagged_records),
        "issue_code_counts": dict(issue_code_counts.most_common()),
        "severity_counts": dict(severity_counts),
        "subcategory_counts": dict(subcategory_counts.most_common()),
        "record_index": record_index,
        "flagged_records": flagged_records,
    }
    atomic_write_json(report_path, report, indent=2, trailing_newline=True)
    return report


def load_or_init_state(state_path: Path = CLEANING_STATE_PATH) -> dict[str, Any]:
    """Load cleaning_state.json or return an initialized state dictionary."""
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {
        "next_batch_number": 1,
        "processed_record_ids": [],
        "committed_batches": [],
        "batches": {},
    }


def prepare_cleaning_batch(
    batch_size: int = 100,
    priority: str = "flagged_first",
    dataset_path: Path = FINAL_DATASET_PATH,
    report_path: Path = AUDIT_REPORT_PATH,
    state_path: Path = CLEANING_STATE_PATH,
    cleaning_dir: Path = CLEANING_DIR,
) -> dict[str, Any]:
    """Prepare the next macro-batch input file and record it in cleaning_state.json."""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if priority not in {"flagged_first", "sequential"}:
        raise ValueError(f"Unsupported priority: {priority!r}")

    if not report_path.exists():
        report = audit_dataset(dataset_path=dataset_path, report_path=report_path)
    else:
        report = json.loads(report_path.read_text(encoding="utf-8"))

    records = load_dataset_safe(dataset_path)
    state = load_or_init_state(state_path)
    processed_set = set(state.get("processed_record_ids", []))

    # Exclude records already prepared in an uncommitted batch as well
    in_flight_set: set[str] = set()
    for b_meta in state.get("batches", {}).values():
        if b_meta.get("status") != "committed":
            in_flight_set.update(b_meta.get("record_ids", []))

    flagged_map = {item["record_id"]: item.get("issues", []) for item in report.get("flagged_records", [])}
    candidates = [
        entry
        for entry in report.get("record_index", [])
        if entry["record_id"] not in processed_set and entry["record_id"] not in in_flight_set
    ]

    if priority == "flagged_first":
        candidates.sort(
            key=lambda e: (_SEVERITY_RANK.get(e.get("max_severity", "none"), 3), e["original_index"])
        )
    else:
        candidates.sort(key=lambda e: e["original_index"])

    selected = candidates[:batch_size]
    if not selected:
        return {"batch_id": None, "count": 0, "flagged_count": 0, "input_path": None}

    batch_num = int(state.get("next_batch_number", 1))
    batch_id = f"batch_{batch_num:03d}"
    input_path = cleaning_dir / f"{batch_id}_input.json"

    # Map current records by hash or original_index
    hash_to_record = {
        compute_record_hash(rec): rec for rec in records if isinstance(rec, dict)
    }

    batch_items: list[dict[str, Any]] = []
    for entry in selected:
        rec_id = entry["record_id"]
        rec_hash = entry["record_hash"]
        orig_idx = entry["original_index"]
        rec_obj = hash_to_record.get(rec_hash)
        if rec_obj is None and 0 <= orig_idx < len(records):
            rec_obj = records[orig_idx]
        if rec_obj is None:
            raise KeyError(f"Could not locate record {rec_id} in {dataset_path}")
        batch_items.append(
            {
                "record_id": rec_id,
                "original_index": orig_idx,
                "record_hash": rec_hash,
                "max_severity": entry["max_severity"],
                "flags": flagged_map.get(rec_id, []),
                "record": rec_obj,
            }
        )

    atomic_write_json(input_path, batch_items, indent=2, trailing_newline=True)

    state["next_batch_number"] = batch_num + 1
    state.setdefault("batches", {})[batch_id] = {
        "batch_id": batch_id,
        "status": "prepared",
        "priority": priority,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "input_path": str(input_path),
        "record_ids": [e["record_id"] for e in selected],
        "count": len(selected),
    }
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "count": len(batch_items),
        "flagged_count": sum(1 for item in batch_items if item["flags"]),
        "input_path": str(input_path),
    }
