"""Atomic batch committer, DROP archival, and full phrase-count reconciliation."""

from __future__ import annotations

import json
import shutil
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import (
    atomic_write_json,
    load_dataset_safe,
    load_or_init_state,
)
from cleaning_pipeline.core.checks import compute_record_hash
from cleaning_pipeline.core.config import (
    AUDIT_REPORT_PATH,
    BACKUPS_DIR,
    CLEANING_DIR,
    CLEANING_STATE_PATH,
    DROPPED_ARCHIVE_PATH,
    FINAL_DATASET_PATH,
    GENERATED_DATASET_PATH,
    PHRASE_COUNTS_PATH,
    THE_OLD_DATA_DIR,
)
from cleaning_pipeline.core.repairer import validate_repaired_record


def _create_backup(source_path: Path, backups_dir: Path) -> Path | None:
    if not source_path.exists():
        return None
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = backups_dir / f"{source_path.stem}_{ts}{source_path.suffix}"
    shutil.copy2(source_path, backup_path)
    return backup_path


def commit_cleaned_batch(
    batch_id: str,
    user_approved: bool = False,
    dataset_path: Path = FINAL_DATASET_PATH,
    cleaning_dir: Path = CLEANING_DIR,
    state_path: Path = CLEANING_STATE_PATH,
    archive_path: Path = DROPPED_ARCHIVE_PATH,
    backups_dir: Path = BACKUPS_DIR,
) -> dict[str, Any]:
    """Atomically apply staged KEEP/REPAIR/DROP actions to dataset_path after human approval."""
    if not user_approved:
        raise PermissionError(
            "Explicit human approval (user_approved=True / --approve) is required before committing."
        )

    state = load_or_init_state(state_path)
    if batch_id in state.get("committed_batches", []):
        raise ValueError(f"Batch {batch_id} has already been committed.")

    input_path = cleaning_dir / f"{batch_id}_input.json"
    staging_path = cleaning_dir / f"{batch_id}_staging.json"
    if not input_path.exists():
        raise FileNotFoundError(f"Batch input file not found: {input_path}")
    if not staging_path.exists():
        raise FileNotFoundError(f"Batch staging file not found: {staging_path}")

    input_items = json.loads(input_path.read_text(encoding="utf-8"))
    staged_items = json.loads(staging_path.read_text(encoding="utf-8"))

    staged_map = {item["record_id"]: item for item in staged_items}
    missing_ids = [item["record_id"] for item in input_items if item["record_id"] not in staged_map]
    if missing_ids:
        raise ValueError(
            f"Cannot commit {batch_id}: {len(missing_ids)} record(s) missing from staging: {missing_ids[:5]}"
        )

    # Re-validate every KEEP/REPAIR record before touching production file
    for item in staged_items:
        if item["action"] in {"KEEP", "REPAIR"}:
            errs = validate_repaired_record(item["record"])
            if errs:
                raise ValueError(
                    f"Re-validation failed for {item['record_id']} before commit: {errs[0]}"
                )

    backup_path = _create_backup(dataset_path, backups_dir)
    current_records = load_dataset_safe(dataset_path)

    # Build queue of indices per hash so duplicate records map 1-to-1 deterministically
    hash_to_indices: dict[str, list[int]] = {}
    for idx, rec in enumerate(current_records):
        h = compute_record_hash(rec)
        hash_to_indices.setdefault(h, []).append(idx)

    replacements: dict[int, dict[str, Any]] = {}
    drops: set[int] = set()
    archived_entries: list[dict[str, Any]] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    for inp in input_items:
        rec_id = inp["record_id"]
        orig_hash = inp["record_hash"]
        staged = staged_map[rec_id]
        action = staged["action"]

        candidate_indices = hash_to_indices.get(orig_hash, [])
        if not candidate_indices:
            raise ValueError(
                f"Could not match {rec_id} (hash {orig_hash[:12]}...) in current {dataset_path.name}"
            )
        target_idx = candidate_indices.pop(0)

        if action == "DROP":
            drops.add(target_idx)
            archived_entries.append(
                {
                    "batch_id": batch_id,
                    "record_id": rec_id,
                    "reason": staged.get("reason", ""),
                    "dropped_at": now_iso,
                    "record": inp["record"],
                }
            )
        else:
            replacements[target_idx] = staged["record"]

    new_records: list[dict[str, Any]] = []
    for idx, rec in enumerate(current_records):
        if idx in drops:
            continue
        new_records.append(replacements.get(idx, rec))

    if archived_entries:
        existing_archive: list[dict[str, Any]] = []
        if archive_path.exists():
            existing_archive = json.loads(archive_path.read_text(encoding="utf-8"))
        existing_archive.extend(archived_entries)
        atomic_write_json(archive_path, existing_archive, indent=2, trailing_newline=True)

    # Preserve observed final_dataset_in_V4.json formatting: indent=4, no trailing newline
    atomic_write_json(dataset_path, new_records, indent=4, trailing_newline=False)

    processed = list(state.get("processed_record_ids", []))
    processed_set = set(processed)
    for inp in input_items:
        if inp["record_id"] not in processed_set:
            processed.append(inp["record_id"])
            processed_set.add(inp["record_id"])

    state["processed_record_ids"] = processed
    state.setdefault("committed_batches", []).append(batch_id)
    batch_meta = state.setdefault("batches", {}).setdefault(batch_id, {"batch_id": batch_id})
    batch_meta["status"] = "committed"
    batch_meta["committed_at"] = now_iso
    batch_meta["backup_path"] = str(backup_path) if backup_path else None
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    action_counts = Counter(item["action"] for item in staged_items)
    return {
        "batch_id": batch_id,
        "backup_path": str(backup_path) if backup_path else None,
        "previous_count": len(current_records),
        "new_count": len(new_records),
        "dropped_count": len(drops),
        "action_counts": dict(action_counts),
    }


def _count_errors_in_records(records: list[dict[str, Any]], counter: Counter[tuple[str, str]]) -> int:
    total = 0
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for err in rec.get("errors", []):
            if not isinstance(err, dict):
                continue
            inc = err.get("incorrect_phrase")
            cor = err.get("correct_phrase")
            if isinstance(inc, str) and isinstance(cor, str):
                counter[(inc, cor)] += 1
                total += 1
    return total


def reconcile_phrase_counts(
    dataset_path: Path = FINAL_DATASET_PATH,
    counts_path: Path = PHRASE_COUNTS_PATH,
    the_old_data_dir: Path = THE_OLD_DATA_DIR,
    generated_dataset_path: Path = GENERATED_DATASET_PATH,
    backups_dir: Path = BACKUPS_DIR,
    include_old_data: bool = True,
    include_generated: bool = True,
) -> dict[str, Any]:
    """Rebuild old_data_error_phrase_counts.json deterministically from current sources."""
    backup_path = _create_backup(counts_path, backups_dir)
    counter: Counter[tuple[str, str]] = Counter()
    source_counts: dict[str, int] = {}

    final_records = load_dataset_safe(dataset_path)
    source_counts[str(dataset_path.name)] = _count_errors_in_records(final_records, counter)

    if include_old_data and the_old_data_dir.exists():
        old_total = 0
        for json_file in sorted(the_old_data_dir.glob("*.json")):
            old_records = load_dataset_safe(json_file)
            old_total += _count_errors_in_records(old_records, counter)
        source_counts["the_old_data"] = old_total

    if include_generated and generated_dataset_path.exists():
        gen_records = load_dataset_safe(generated_dataset_path)
        source_counts[str(generated_dataset_path.name)] = _count_errors_in_records(gen_records, counter)

    rows = [
        {"incorrect_phrase": inc, "correct_phrase": cor, "count": count}
        for (inc, cor), count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    ]
    # Preserve observed old_data_error_phrase_counts.json formatting: indent=2, trailing newline
    atomic_write_json(counts_path, rows, indent=2, trailing_newline=True)

    return {
        "counts_path": str(counts_path),
        "backup_path": str(backup_path) if backup_path else None,
        "unique_pairs": len(rows),
        "total_count": sum(r["count"] for r in rows),
        "sources": source_counts,
    }


def get_cleaning_status(
    state_path: Path = CLEANING_STATE_PATH,
    report_path: Path = AUDIT_REPORT_PATH,
) -> dict[str, Any]:
    """Return a compact progress summary of the audit and cleansing pipeline."""
    state = load_or_init_state(state_path)
    total_records = None
    flagged_records = None
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        total_records = report.get("total_records")
        flagged_records = report.get("flagged_records_count")

    return {
        "total_records": total_records,
        "flagged_records": flagged_records,
        "processed_count": len(state.get("processed_record_ids", [])),
        "committed_batches": state.get("committed_batches", []),
        "batches": state.get("batches", {}),
    }
