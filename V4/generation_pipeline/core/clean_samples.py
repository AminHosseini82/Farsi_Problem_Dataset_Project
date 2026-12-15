"""Clean-sample mode: zero-error batch preparation, audit checkpoints, review, and clean commit."""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import atomic_write_json, load_dataset_safe
from cleaning_pipeline.core.checks import normalize_key
from cleaning_pipeline.core.committer import _create_backup

from generation_pipeline.core.clean_source import slice_unconsumed_clean_sentences
from generation_pipeline.core.committer import _load_staging_json_strict
from generation_pipeline.core.config import (
    BACKUPS_DIR,
    CLEAN_BATCH_SIZE,
    CLEAN_DECISION_KEYS,
    CLEAN_DECISIONS,
    CLEAN_DOMAIN_RECOMMENDED_COVERAGE,
    CLEAN_FORBIDDEN_CHARS,
    CLEAN_GEMINI_SOURCE_DIR,
    CLEAN_MICROBATCH_DEFAULT,
    CLEAN_MICROBATCH_MAX,
    CLEAN_MICROBATCH_MIN,
    CLEAN_MODE,
    DATASET_SUMMARY_PATH,
    DEFAULT_BATCH_SIZE,
    EXPECTED_LANGUAGE,
    FINAL_DATASET_PATH,
    PIPELINE_STATE_PATH,
    REQUIRED_RECORD_KEYS,
    STAGING_DIR,
)
from generation_pipeline.core.state import load_or_init_pipeline_state
from generation_pipeline.core.summary import generate_dataset_summary

_ALLOWED_DECISION_STATUSES = frozenset({"CLEAN", "FLAGGED_DIRTY_SOURCE"})
_ACTIVE_STATUSES = frozenset({"prepared", "partial", "staged"})


def _clean_paths(staging_dir: Path, batch_id: str) -> dict[str, Path]:
    return {
        "input": staging_dir / f"{batch_id}_input.json",
        "staging": staging_dir / f"{batch_id}_staging.json",
        "flagged": staging_dir / f"{batch_id}_flagged_source.json",
        "meta": staging_dir / f"{batch_id}_meta.json",
        "review": staging_dir / f"{batch_id}_review_summary.md",
    }


def _load_clean_batch(
    batch_id: str,
    *,
    staging_dir: Path,
    state_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Path]]:
    state = load_or_init_pipeline_state(state_path)
    batch_meta = state.get("batches", {}).get(batch_id)
    if not batch_meta:
        raise KeyError(f"Unknown batch_id {batch_id!r} in {state_path}")
    if batch_meta.get("source_mode") != CLEAN_MODE or batch_meta.get("mode") != CLEAN_MODE:
        raise ValueError(
            f"Batch {batch_id} is not a clean_samples batch; use the error-injection commands instead."
        )
    paths = _clean_paths(staging_dir, batch_id)
    if not paths["input"].exists():
        raise FileNotFoundError(f"Clean batch input not found: {paths['input']}")
    batch_input = json.loads(paths["input"].read_text(encoding="utf-8"))
    if not isinstance(batch_input, dict) or batch_input.get("mode") != CLEAN_MODE:
        raise ValueError(f"INVALID_CLEAN_INPUT: {paths['input'].name} must be a clean_samples input object")
    staging_records = _load_staging_json_strict(paths["staging"]) if paths["staging"].exists() else []
    flagged_records = (
        json.loads(paths["flagged"].read_text(encoding="utf-8")) if paths["flagged"].exists() else []
    )
    meta = (
        json.loads(paths["meta"].read_text(encoding="utf-8"))
        if paths["meta"].exists()
        else {
            "batch_id": batch_id,
            "mode": CLEAN_MODE,
            "sentence_records": {},
            "flagged_records": {},
        }
    )
    meta.setdefault("sentence_records", {})
    meta.setdefault("flagged_records", {})
    return state, batch_meta, batch_input, {"meta": meta, "flagged": flagged_records, "staging": staging_records}, paths


def _dataset_clean_stats(dataset_path: Path) -> dict[str, Any]:
    records = load_dataset_safe(dataset_path) if dataset_path.exists() else []
    clean_count = sum(1 for rec in records if isinstance(rec, dict) and not rec.get("errors"))
    total = len(records)
    return {
        "total_records": total,
        "clean_records": clean_count,
        "errorful_records": total - clean_count,
        "clean_percentage": round((clean_count / total * 100.0), 2) if total else 0.0,
    }


def _allowed_domains(dataset_path: Path) -> list[dict[str, Any]]:
    counts: Counter[str] = Counter()
    if dataset_path.exists():
        for rec in load_dataset_safe(dataset_path):
            if isinstance(rec, dict):
                dom = rec.get("text_domain")
                if isinstance(dom, str) and dom.strip():
                    counts[dom.strip()] += 1
    total = sum(counts.values())
    cutoff = total * CLEAN_DOMAIN_RECOMMENDED_COVERAGE
    cumulative = 0
    out: list[dict[str, Any]] = []
    for dom, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        recommended = total > 0 and cumulative < cutoff
        cumulative += cnt
        out.append({"domain": dom, "count": cnt, "recommended": recommended})
    return out


def _precheck_warnings(text: str) -> list[str]:
    warnings: list[str] = []
    for ch in CLEAN_FORBIDDEN_CHARS:
        if ch in text:
            warnings.append(f"forbidden_char_{ord(ch):04x}")
    if "\ufffd" in text:
        warnings.append("replacement_char_ufffd")
    if "  " in text:
        warnings.append("repeated_space")
    if text != text.strip():
        warnings.append("edge_whitespace")
    if "\u200c\u200c" in text:
        warnings.append("repeated_zwnj")
    if len(text) < 10:
        warnings.append("too_short")
    if len(text) > 1000:
        warnings.append("too_long")
    return warnings


def _reserved_clean_hashes(state: dict[str, Any]) -> set[str]:
    reserved: set[str] = set()
    for meta in state.get("batches", {}).values():
        if meta.get("status") in _ACTIVE_STATUSES:
            reserved.update(h for h in meta.get("allocated_text_hashes", []) if isinstance(h, str) and h)
    return reserved


def _active_uncommitted_batches(state: dict[str, Any]) -> list[str]:
    return [
        bid
        for bid, meta in state.get("batches", {}).items()
        if meta.get("status") in _ACTIVE_STATUSES
    ]


def prepare_clean_batch(
    batch_size: int = CLEAN_BATCH_SIZE,
    *,
    target_clean_count: int | None = None,
    source_dir: Path = CLEAN_GEMINI_SOURCE_DIR,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Slice up to `batch_size` unconsumed clean sentences into a clean_samples batch input."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")
    if batch_size > DEFAULT_BATCH_SIZE * 50:
        raise ValueError(f"batch_size is unreasonably large: {batch_size}")

    state = load_or_init_pipeline_state(state_path)
    batch_num = int(state.get("next_batch_number", 1))
    batch_id = f"batch_{batch_num:03d}"
    paths = _clean_paths(staging_dir, batch_id)

    warnings_out: list[str] = []
    uncommitted = _active_uncommitted_batches(state)
    if uncommitted:
        warnings_out.append(
            f"Uncommitted batch(es) already exist: {uncommitted}. Consider resuming before starting a new batch."
        )

    reserved_hashes = _reserved_clean_hashes(state)
    slice_res = slice_unconsumed_clean_sentences(
        batch_size,
        source_dir=source_dir,
        dataset_path=dataset_path,
        state=state,
        exclude_hashes=reserved_hashes,
    )
    items = slice_res["items"]
    if not items:
        raise ValueError(f"No unconsumed clean sentences remain in {source_dir}.")
    if slice_res["source_exhausted"]:
        warnings_out.append(
            f"SOURCE_EXHAUSTED: Requested {batch_size} sentences, only {len(items)} unconsumed remain in {source_dir}."
        )

    batch_items = []
    for idx, item in enumerate(items, start=1):
        text = item["correct_text"]
        batch_items.append(
            {
                "sentence_id": f"B{batch_num:03d}-S{idx:04d}",
                "source_file": item["source_file"],
                "source_index": item["source_index"],
                "text_hash": item["text_hash"],
                "text": text,
                "precheck_warnings": _precheck_warnings(text),
            }
        )

    domains = _allowed_domains(dataset_path)
    stats = _dataset_clean_stats(dataset_path)
    progress = None
    if target_clean_count is not None:
        if target_clean_count <= 0:
            raise ValueError(f"target_clean_count must be positive, got {target_clean_count}")
        progress = {
            "target_clean_count": target_clean_count,
            "current_clean_records": stats["clean_records"],
            "remaining_to_target": max(0, target_clean_count - stats["clean_records"]),
        }

    input_payload = {
        "batch_id": batch_id,
        "mode": CLEAN_MODE,
        "source_mode": CLEAN_MODE,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "batch_size": len(batch_items),
        "target_batch_size": batch_size,
        "allowed_domains": domains,
        "dataset_stats": stats,
        "target_progress": progress,
        "source_stats": {
            "files_touched": slice_res["files_touched"],
            "duplicate_count": slice_res["duplicate_count"],
            "empty_count": slice_res["empty_count"],
            "source_exhausted": slice_res["source_exhausted"],
            "remaining_unconsumed_count": slice_res["remaining_unconsumed_count"],
        },
        "items": batch_items,
    }

    staging_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(paths["input"], input_payload, indent=2, trailing_newline=True)
    atomic_write_json(paths["staging"], [], indent=4, trailing_newline=False)
    atomic_write_json(paths["flagged"], [], indent=2, trailing_newline=True)
    atomic_write_json(
        paths["meta"],
        {"batch_id": batch_id, "mode": CLEAN_MODE, "sentence_records": {}, "flagged_records": {}},
        indent=2,
        trailing_newline=True,
    )

    state["next_batch_number"] = batch_num + 1
    state.setdefault("batches", {})[batch_id] = {
        "batch_id": batch_id,
        "pool_id": None,
        "mode": CLEAN_MODE,
        "source_mode": CLEAN_MODE,
        "status": "prepared",
        "batch_size": len(batch_items),
        "target_batch_size": batch_size,
        "staged_count": 0,
        "flagged_count": 0,
        "backfilled_count": 0,
        "allocated_sentence_ids": [it["sentence_id"] for it in batch_items],
        "allocated_text_hashes": [it["text_hash"] for it in batch_items],
        "input_path": str(paths["input"]),
        "staging_path": str(paths["staging"]),
        "flagged_source_path": str(paths["flagged"]),
        "meta_path": str(paths["meta"]),
        "review_summary_path": str(paths["review"]),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "mode": CLEAN_MODE,
        "status": "prepared",
        "sliced_count": len(batch_items),
        "remaining_clean_after_batch": slice_res["remaining_unconsumed_count"],
        "files_touched": slice_res["files_touched"],
        "duplicate_count": slice_res["duplicate_count"],
        "empty_count": slice_res["empty_count"],
        "source_exhausted": slice_res["source_exhausted"],
        "allowed_domains_count": len(domains),
        "recommended_domains": [d["domain"] for d in domains if d["recommended"]],
        "dataset_stats": stats,
        "target_progress": progress,
        "input_path": str(paths["input"]),
        "staging_path": str(paths["staging"]),
        "flagged_source_path": str(paths["flagged"]),
        "review_summary_path": str(paths["review"]),
        "warnings": warnings_out,
    }


def get_next_microbatch(
    batch_id: str,
    microbatch_size: int = CLEAN_MICROBATCH_DEFAULT,
    *,
    staging_dir: Path = STAGING_DIR,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Return only the next 25-40 unprocessed sentences as (sentence_id, text) pairs for clean audit."""
    if microbatch_size < CLEAN_MICROBATCH_MIN or microbatch_size > CLEAN_MICROBATCH_MAX:
        raise ValueError(
            f"microbatch_size must be between {CLEAN_MICROBATCH_MIN} and {CLEAN_MICROBATCH_MAX}, got {microbatch_size}"
        )
    _state, _batch_meta, batch_input, bundle, _paths = _load_clean_batch(
        batch_id, staging_dir=staging_dir, state_path=state_path
    )
    meta = bundle["meta"]
    processed_ids = set(meta.get("sentence_records", {}).keys()) | set(
        meta.get("flagged_records", {}).keys()
    )
    items = batch_input.get("items", [])
    unprocessed = [it for it in items if it["sentence_id"] not in processed_ids]
    next_slice = [
        {"sentence_id": it["sentence_id"], "text": it["text"]}
        for it in unprocessed[:microbatch_size]
    ]
    return {
        "batch_id": batch_id,
        "mode": CLEAN_MODE,
        "requested_size": microbatch_size,
        "returned_count": len(next_slice),
        "processed_count": len(processed_ids),
        "remaining_unprocessed_count": len(unprocessed),
        "total_input": len(items),
        "done": len(unprocessed) == 0,
        "items": next_slice,
    }


def _visible_keys(record: dict[str, Any]) -> str:
    return ", ".join(sorted(record.keys()))


def build_and_append_clean_microbatch(
    batch_id: str,
    decisions: list[dict[str, Any]],
    *,
    source_dir: Path = CLEAN_GEMINI_SOURCE_DIR,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Validate compact audit decisions, build clean records deterministically, and checkpoint."""
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("decisions must be a non-empty JSON list")

    state, batch_meta, batch_input, bundle, paths = _load_clean_batch(
        batch_id, staging_dir=staging_dir, state_path=state_path
    )
    if batch_meta.get("status") == "committed":
        raise RuntimeError(f"Cannot stage into already-committed batch {batch_id}")

    meta = bundle["meta"]
    sentence_records: dict[str, dict[str, Any]] = dict(meta.get("sentence_records", {}))
    flagged_records: dict[str, dict[str, Any]] = dict(meta.get("flagged_records", {}))
    processed_ids = set(sentence_records) | set(flagged_records)

    items = list(batch_input.get("items", []))
    input_map = {it["sentence_id"]: it for it in items}
    allowed_domains = {
        d["domain"] for d in batch_input.get("allowed_domains", []) if isinstance(d, dict) and d.get("domain")
    }
    if not allowed_domains:
        raise ValueError(f"INVALID_CLEAN_INPUT: {paths['input'].name} has no allowed_domains")

    existing_keys: set[str] = set()
    if dataset_path.exists():
        for rec in load_dataset_safe(dataset_path):
            if isinstance(rec, dict):
                for field in ("correct_text", "incorrect_text"):
                    val = rec.get(field)
                    if isinstance(val, str) and val.strip():
                        existing_keys.add(normalize_key(val))
    for rec in sentence_records.values():
        existing_keys.add(normalize_key(rec["correct_text"]))

    failures: list[str] = []
    seen_in_micro: set[str] = set()
    clean_updates: dict[str, dict[str, Any]] = {}
    flagged_updates: dict[str, dict[str, Any]] = {}

    for pos, entry in enumerate(decisions):
        label = f"decision[{pos}]"
        if not isinstance(entry, dict):
            failures.append(f"{label}: INVALID_DECISION: entry must be a JSON object")
            continue
        extra_keys = set(entry.keys()) - CLEAN_DECISION_KEYS
        if extra_keys:
            failures.append(
                f"{label}: UNEXPECTED_DECISION_KEYS: {sorted(extra_keys)}; only "
                f"{sorted(CLEAN_DECISION_KEYS)} are allowed and sentence text must not be repeated"
            )
            continue
        sid = entry.get("sentence_id")
        if not isinstance(sid, str) or sid not in input_map:
            failures.append(f"{label}: UNKNOWN_SENTENCE_ID: {sid!r} not in {batch_id}")
            continue
        if sid in seen_in_micro:
            failures.append(f"{sid}: DUPLICATE_SENTENCE_ID_IN_MICROBATCH")
            continue
        seen_in_micro.add(sid)
        if sid in processed_ids:
            failures.append(f"{sid}: ALREADY_PROCESSED")
            continue

        status = entry.get("status")
        if status not in CLEAN_DECISIONS:
            failures.append(f"{sid}: INVALID_STATUS: {status!r} not in {sorted(CLEAN_DECISIONS)}")
            continue

        item = input_map[sid]
        text = item["text"]
        if status == "FLAGGED_DIRTY_SOURCE":
            reason = entry.get("flag_reason")
            if not isinstance(reason, str) or not reason.strip():
                failures.append(f"{sid}: MISSING_FLAG_REASON: FLAGGED_DIRTY_SOURCE requires non-empty flag_reason")
                continue
            flagged_updates[sid] = {
                "batch_id": batch_id,
                "mode": CLEAN_MODE,
                "sentence_id": sid,
                "source_file": item.get("source_file"),
                "source_index": item.get("source_index"),
                "text_hash": item.get("text_hash"),
                "correct_text": text,
                "reason": reason.strip(),
                "flagged_at": datetime.now(timezone.utc).isoformat(),
            }
            continue

        domain = entry.get("text_domain")
        if not isinstance(domain, str) or not domain.strip():
            failures.append(f"{sid}: MISSING_TEXT_DOMAIN: CLEAN requires non-empty text_domain")
            continue
        domain = domain.strip()
        if domain not in allowed_domains:
            failures.append(
                f"{sid}: DOMAIN_NOT_ALLOWED: {domain!r} is not in allowed_domains from batch input"
            )
            continue
        bad_chars = [f"U+{ord(ch):04X}" for ch in CLEAN_FORBIDDEN_CHARS if ch in text]
        if bad_chars:
            failures.append(f"{sid}: FORBIDDEN_CHARACTER: source text contains Arabic {', '.join(bad_chars)}")
            continue
        norm = normalize_key(text)
        if norm in existing_keys:
            failures.append(f"{sid}: DUPLICATE_SENTENCE_TEXT: normalized text already exists in dataset or batch")
            continue
        existing_keys.add(norm)

        record = {
            "incorrect_text": text,
            "correct_text": text,
            "errors": [],
            "text_domain": domain,
            "language": EXPECTED_LANGUAGE,
        }
        if tuple(record.keys()) != REQUIRED_RECORD_KEYS:
            failures.append(f"{sid}: SCHEMA_KEYS_MISMATCH: got {_visible_keys(record)}")
            continue
        clean_updates[sid] = record

    if failures:
        raise ValueError("Clean micro-batch validation failed (zero files modified):\n- " + "\n- ".join(failures))

    # Backfill replacements from source for newly flagged sentences
    new_flagged_count = len(flagged_updates)
    backfilled_items: list[dict[str, Any]] = []
    backfill_warnings: list[str] = []
    if new_flagged_count > 0:
        exclude_hashes = _reserved_clean_hashes(state)
        exclude_hashes.update(it["text_hash"] for it in items if it.get("text_hash"))
        slice_res = slice_unconsumed_clean_sentences(
            new_flagged_count,
            source_dir=source_dir,
            dataset_path=dataset_path,
            state=state,
            exclude_hashes=exclude_hashes,
        )
        batch_num = int(batch_id.split("_")[-1])
        next_idx = len(items) + 1
        for src_item in slice_res["items"]:
            new_sid = f"B{batch_num:03d}-S{next_idx:04d}"
            next_idx += 1
            new_text = src_item["correct_text"]
            new_entry = {
                "sentence_id": new_sid,
                "source_file": src_item["source_file"],
                "source_index": src_item["source_index"],
                "text_hash": src_item["text_hash"],
                "text": new_text,
                "precheck_warnings": _precheck_warnings(new_text),
                "backfill_for_flagged": True,
            }
            items.append(new_entry)
            backfilled_items.append(new_entry)
        if len(backfilled_items) < new_flagged_count:
            backfill_warnings.append(
                f"SOURCE_EXHAUSTED: Needed {new_flagged_count} backfill sentence(s), found only {len(backfilled_items)}."
            )
        if backfilled_items:
            batch_input["items"] = items
            batch_input["batch_size"] = len(items)
            atomic_write_json(paths["input"], batch_input, indent=2, trailing_newline=True)
            batch_meta.setdefault("allocated_sentence_ids", []).extend(it["sentence_id"] for it in backfilled_items)
            batch_meta.setdefault("allocated_text_hashes", []).extend(it["text_hash"] for it in backfilled_items)
            batch_meta["backfilled_count"] = int(batch_meta.get("backfilled_count", 0)) + len(backfilled_items)
            batch_meta["batch_size"] = len(items)

    for sid, record in clean_updates.items():
        sentence_records[sid] = record
    for sid, entry in flagged_updates.items():
        flagged_records[sid] = entry

    staged_list = [
        sentence_records[it["sentence_id"]]
        for it in items
        if it["sentence_id"] in sentence_records
    ]
    processed_count = len(sentence_records) + len(flagged_records)
    batch_status = "staged" if processed_count == len(items) else "partial"

    atomic_write_json(paths["staging"], staged_list, indent=4, trailing_newline=False)
    atomic_write_json(paths["flagged"], list(flagged_records.values()), indent=2, trailing_newline=True)
    meta["sentence_records"] = sentence_records
    meta["flagged_records"] = flagged_records
    atomic_write_json(paths["meta"], meta, indent=2, trailing_newline=True)

    now_iso = datetime.now(timezone.utc).isoformat()
    batch_meta["status"] = batch_status
    batch_meta["staged_count"] = len(staged_list)
    batch_meta["flagged_count"] = len(flagged_records)
    batch_meta["total_input"] = len(items)
    batch_meta["updated_at"] = now_iso
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "mode": CLEAN_MODE,
        "status": batch_status,
        "clean_added_count": len(clean_updates),
        "flagged_added_count": new_flagged_count,
        "backfilled_count": len(backfilled_items),
        "staged_count": len(staged_list),
        "flagged_count": len(flagged_records),
        "processed_count": processed_count,
        "total_input": len(items),
        "done": processed_count == len(items),
        "staging_path": str(paths["staging"]),
        "flagged_source_path": str(paths["flagged"]),
        "warnings": backfill_warnings,
    }


def finalize_clean_batch_summary(
    batch_id: str,
    *,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Write Staging/batch_YYY_review_summary.md for human review of a clean batch."""
    _state, _batch_meta, batch_input, bundle, paths = _load_clean_batch(
        batch_id, staging_dir=staging_dir, state_path=state_path
    )
    staging_records = bundle["staging"]
    flagged_records = bundle["flagged"]

    domain_counts: Counter[str] = Counter()
    for rec in staging_records:
        if isinstance(rec, dict):
            domain_counts[str(rec.get("text_domain", ""))] += 1

    stats = _dataset_clean_stats(dataset_path)
    total_after = stats["total_records"] + len(staging_records)
    projected_clean_pct = (
        round(((stats["clean_records"] + len(staging_records)) / total_after * 100.0), 2)
        if total_after
        else 0.0
    )

    lines: list[str] = [
        f"# Clean-Sample Batch Review — {batch_id}",
        "",
        "## Summary Metrics",
        f"- **Mode:** `{CLEAN_MODE}`",
        f"- **Batch Input Sentences:** {len(batch_input.get('items', []))}",
        f"- **Confirmed Clean Records (`errors: []`):** {len(staging_records)}",
        f"- **Flagged Dirty Source (`FLAGGED_DIRTY_SOURCE`):** {len(flagged_records)}",
        f"- **Batch Status:** `{'staged' if len(staging_records) + len(flagged_records) >= len(batch_input.get('items', [])) else 'partial'}`",
        f"- **Current Dataset Records:** {stats['total_records']} ({stats['clean_records']} clean, {stats['errorful_records']} with errors)",
        f"- **Projected Clean Share After Commit:** {projected_clean_pct:.2f}%",
        "",
        f"## Flagged Dirty Source (`FLAGGED_DIRTY_SOURCE`, {len(flagged_records)})",
        "",
    ]
    if not flagged_records:
        lines.append("_(None)_")
    else:
        for item in flagged_records:
            lines.append(
                f"- `{item.get('sentence_id', '')}` (`{item.get('source_file', '')}#{item.get('source_index', '')}`): "
                f"**{item.get('reason', '')}** — {item.get('correct_text', '')}"
            )
    lines.extend(["", "## Text Domain Distribution", ""])
    if not domain_counts:
        lines.append("_(No clean records staged yet)_")
    else:
        lines.extend(["| Text Domain | Count |", "| --- | ---: |"])
        for dom, cnt in sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| {dom} | {cnt} |")
    lines.extend(
        [
            "",
            "## Clean Record Schema Check",
            f"- All staged records use the exact 5 keys `{', '.join(REQUIRED_RECORD_KEYS)}` with `errors: []` and `incorrect_text == correct_text`.",
            "",
        ]
    )

    report_text = "\n".join(lines).rstrip() + "\n"
    paths["review"].parent.mkdir(parents=True, exist_ok=True)
    with open(paths["review"], "w", encoding="utf-8", newline="\n") as fh:
        fh.write(report_text)

    return {
        "batch_id": batch_id,
        "mode": CLEAN_MODE,
        "review_summary_path": str(paths["review"]),
        "clean_count": len(staging_records),
        "flagged_count": len(flagged_records),
        "domain_distribution": dict(sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "projected_clean_percentage": projected_clean_pct,
        "dataset_stats": stats,
    }


def commit_clean_batch(
    batch_id: str,
    *,
    user_approved: bool = False,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
    backups_dir: Path = BACKUPS_DIR,
    summary_path: Path | None = None,
) -> dict[str, Any]:
    """Append an approved clean batch atomically without touching old_data_error_phrase_counts.json."""
    if not user_approved:
        raise PermissionError(
            "PERMISSION DENIED: commit-clean-batch modifies final_dataset_in_V4.json and requires explicit --approve."
        )

    state, batch_meta, batch_input, bundle, paths = _load_clean_batch(
        batch_id, staging_dir=staging_dir, state_path=state_path
    )
    if batch_meta.get("status") == "committed":
        raise RuntimeError(f"Batch {batch_id} is already committed.")

    surviving_records = _load_staging_json_strict(paths["staging"])
    items = batch_input.get("items", [])
    source_by_text = {it["text"]: it for it in items if isinstance(it.get("text"), str)}
    allowed_domains = {
        d["domain"] for d in batch_input.get("allowed_domains", []) if isinstance(d, dict) and d.get("domain")
    }

    current_records = load_dataset_safe(dataset_path) if dataset_path.exists() else []
    existing_keys = {
        normalize_key(rec["correct_text"])
        for rec in current_records
        if isinstance(rec, dict) and isinstance(rec.get("correct_text"), str)
    }

    failures: list[str] = []
    validated_records: list[dict[str, Any]] = []
    seen_batch_keys: set[str] = set()

    for idx, rec in enumerate(surviving_records):
        label = f"record[{idx}]"
        if not isinstance(rec, dict):
            failures.append(f"{label}: INVALID_RECORD: entry must be a JSON object")
            continue
        if set(rec.keys()) != set(REQUIRED_RECORD_KEYS) or tuple(rec.keys()) != REQUIRED_RECORD_KEYS:
            failures.append(
                f"{label}: STRICT_SCHEMA_VIOLATION: keys {sorted(rec.keys())} != {sorted(REQUIRED_RECORD_KEYS)}"
            )
            continue
        cor_text = rec.get("correct_text")
        inc_text = rec.get("incorrect_text")
        if not isinstance(cor_text, str) or cor_text not in source_by_text:
            failures.append(
                f"{label}: SOURCE_TEXT_MISMATCH: correct_text does not equal any prepared source sentence in {paths['input'].name}"
            )
            continue
        sid = source_by_text[cor_text]["sentence_id"]
        if inc_text != cor_text:
            failures.append(f"{label} ({sid}): TEXT_IDENTITY_VIOLATION: incorrect_text != correct_text")
            continue
        errors = rec.get("errors")
        if not isinstance(errors, list) or errors:
            failures.append(f"{label} ({sid}): ERRORS_NOT_EMPTY: clean records require errors == []")
            continue
        if rec.get("language") != EXPECTED_LANGUAGE:
            failures.append(f"{label} ({sid}): INVALID_LANGUAGE: expected {EXPECTED_LANGUAGE!r}")
            continue
        domain = rec.get("text_domain")
        if not isinstance(domain, str) or not domain.strip() or domain not in allowed_domains:
            failures.append(f"{label} ({sid}): DOMAIN_NOT_ALLOWED: {domain!r} is not in allowed_domains")
            continue
        bad_chars = [f"U+{ord(ch):04X}" for ch in CLEAN_FORBIDDEN_CHARS if ch in cor_text]
        if bad_chars:
            failures.append(f"{label} ({sid}): FORBIDDEN_CHARACTER: text contains Arabic {', '.join(bad_chars)}")
            continue
        norm = normalize_key(cor_text)
        if norm in existing_keys:
            failures.append(f"{label} ({sid}): DUPLICATE_IN_FINAL_DATASET: correct_text already exists")
            continue
        if norm in seen_batch_keys:
            failures.append(f"{label} ({sid}): DUPLICATE_IN_STAGING: duplicate correct_text within batch")
            continue
        seen_batch_keys.add(norm)
        validated_records.append(rec)

    if failures:
        raise ValueError("Clean commit re-validation failed (zero files modified):\n- " + "\n- ".join(failures))

    dataset_backup = _create_backup(dataset_path, backups_dir)
    updated_records = list(current_records) + validated_records
    atomic_write_json(dataset_path, updated_records, indent=4, trailing_newline=False)

    now_iso = datetime.now(timezone.utc).isoformat()
    clean_state = state.setdefault(
        "clean_source_state",
        {
            "last_source_file": None,
            "last_source_index": 0,
            "consumed_clean_hashes": [],
            "source_spans": {},
        },
    )
    consumed_set = set(clean_state.get("consumed_clean_hashes", []))
    consumed_list = list(clean_state.get("consumed_clean_hashes", []))
    span_records: dict[str, list[int]] = {}
    last_file = clean_state.get("last_source_file")
    last_index = int(clean_state.get("last_source_index", 0))
    for item in items:
        h = item.get("text_hash")
        if h and h not in consumed_set:
            consumed_list.append(h)
            consumed_set.add(h)
        sf = item.get("source_file")
        si = item.get("source_index")
        if isinstance(sf, str) and isinstance(si, int):
            span_records.setdefault(sf, []).append(si)
            last_file = sf
            last_index = si
    clean_state["consumed_clean_hashes"] = consumed_list
    clean_state["last_source_file"] = last_file
    clean_state["last_source_index"] = last_index
    clean_state.setdefault("source_spans", {})[batch_id] = {
        sf: {"min_index": min(idxs), "max_index": max(idxs), "count": len(idxs)}
        for sf, idxs in span_records.items()
    }

    batch_meta["status"] = "committed"
    batch_meta["committed_count"] = len(validated_records)
    batch_meta["committed_clean_count"] = len(validated_records)
    batch_meta["committed_flagged_count"] = len(bundle["meta"].get("flagged_records", {}))
    batch_meta["committed_at"] = now_iso
    batch_meta["dataset_backup_path"] = str(dataset_backup) if dataset_backup else None
    batch_meta["updated_at"] = now_iso
    if batch_id not in state.setdefault("committed_batches", []):
        state["committed_batches"].append(batch_id)

    stats = _dataset_clean_stats(dataset_path)
    dataset_domains: Counter[str] = Counter()
    for rec in updated_records:
        if isinstance(rec, dict) and isinstance(rec.get("text_domain"), str) and rec["text_domain"].strip():
            dataset_domains[rec["text_domain"].strip()] += 1
    state["clean_samples_stats"] = {
        "total_records": stats["total_records"],
        "total_clean_records": stats["clean_records"],
        "total_errorful_records": stats["errorful_records"],
        "clean_percentage": stats["clean_percentage"],
        "text_domain_distribution": dict(sorted(dataset_domains.items(), key=lambda kv: (-kv[1], kv[0]))),
        "updated_at": now_iso,
    }
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    summary_output = summary_path if summary_path is not None else dataset_path.parent / DATASET_SUMMARY_PATH.name
    summary_result_path: str | None = None
    summary_error: str | None = None
    try:
        generate_dataset_summary(dataset_path=dataset_path, output_path=summary_output)
        summary_result_path = str(summary_output)
    except Exception as exc:  # non-blocking: clean commit already applied
        summary_error = f"{type(exc).__name__}: {exc}"
        print(
            f"WARNING: dataset_summary.json generation failed after clean commit ({summary_error}); "
            "committed dataset was kept. Run generate-summary manually later.",
            file=sys.stderr,
        )

    return {
        "batch_id": batch_id,
        "mode": CLEAN_MODE,
        "previous_dataset_count": len(current_records),
        "committed_records_count": len(validated_records),
        "new_dataset_count": len(updated_records),
        "clean_records_total": stats["clean_records"],
        "errorful_records_total": stats["errorful_records"],
        "clean_percentage": stats["clean_percentage"],
        "dataset_backup_path": str(dataset_backup) if dataset_backup else None,
        "summary_path": summary_result_path,
        "summary_error": summary_error,
    }
