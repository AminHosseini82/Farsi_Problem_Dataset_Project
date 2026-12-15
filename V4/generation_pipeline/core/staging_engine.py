"""Phase 2: Gated batch slicing, subcategory priorities, cap-20 tracking, and error-injection staging."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import atomic_write_json, load_dataset_safe
from cleaning_pipeline.core.checks import (
    check_explanation_sanity,
    check_forbidden_correct_chars,
    check_strict_persian_orthography,
    reconstruct_correct_text,
    validate_record_schema,
)

from generation_pipeline.core.clean_source import slice_unconsumed_clean_sentences
from generation_pipeline.core.config import (
    CANONICAL_SUBCATEGORIES,
    CLEAN_GEMINI_SOURCE_DIR,
    CLEAN_MODE,
    CLEANED_POOL_DIR,
    DEFAULT_BATCH_SIZE,
    DEFAULT_MICROBATCH_SIZE,
    DEFERRED_ARCHIVE_PATH,
    ERROR_STYLES,
    EXPECTED_LANGUAGE,
    FINAL_DATASET_PATH,
    FORBIDDEN_FALSE_POSITIVES_PATH,
    GEN_DECISIONS,
    PAIR_REPETITION_CAP,
    PHRASE_COUNTS_PATH,
    PIPELINE_STATE_PATH,
    POOL_STATUS_LOCKED_CLEAN,
    REQUIRED_ERROR_KEYS,
    REQUIRED_RECORD_KEYS,
    STAGING_DIR,
)
from generation_pipeline.core.state import load_or_init_pipeline_state


def load_phrase_counts(
    counts_path: Path = PHRASE_COUNTS_PATH,
) -> tuple[dict[tuple[str, str], int], Counter[str]]:
    """Load committed (incorrect_phrase, correct_phrase) counts and cumulative incorrect_phrase totals."""
    pair_counts: dict[tuple[str, str], int] = {}
    inc_totals: Counter[str] = Counter()
    if not counts_path.exists():
        return pair_counts, inc_totals
    rows = json.loads(counts_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        return pair_counts, inc_totals
    for row in rows:
        if not isinstance(row, dict):
            continue
        inc = row.get("incorrect_phrase")
        cor = row.get("correct_phrase")
        cnt = int(row.get("count", 0))
        if isinstance(inc, str) and isinstance(cor, str):
            pair_counts[(inc, cor)] = pair_counts.get((inc, cor), 0) + cnt
            inc_totals[inc] += cnt
    return pair_counts, inc_totals


def load_pending_counts(
    pending_path: Path,
) -> tuple[dict[tuple[str, str], int], Counter[str]]:
    """Load uncommitted batch_YYY_pending_counts.json pair and incorrect_phrase counts."""
    pair_counts: dict[tuple[str, str], int] = {}
    inc_totals: Counter[str] = Counter()
    if not pending_path.exists():
        return pair_counts, inc_totals
    rows = json.loads(pending_path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        return pair_counts, inc_totals
    for row in rows:
        if not isinstance(row, dict):
            continue
        inc = row.get("incorrect_phrase")
        cor = row.get("correct_phrase")
        cnt = int(row.get("count", 0))
        if isinstance(inc, str) and isinstance(cor, str) and cnt > 0:
            pair_counts[(inc, cor)] = pair_counts.get((inc, cor), 0) + cnt
            inc_totals[inc] += cnt
    return pair_counts, inc_totals


def load_forbidden_false_positives(
    fp_path: Path = FORBIDDEN_FALSE_POSITIVES_PATH,
) -> tuple[dict[tuple[str, str], str], list[str]]:
    """Load disallowed false-positive pairs and forbidden correct_phrase substrings."""
    if not fp_path.exists():
        return {}, []
    payload = json.loads(fp_path.read_text(encoding="utf-8"))
    disallowed: dict[tuple[str, str], str] = {}
    for item in payload.get("disallowed_pairs", []):
        if isinstance(item, dict):
            inc = item.get("incorrect_phrase")
            cor = item.get("correct_phrase")
            reason = item.get("reason", "Disallowed false-positive pair")
            if isinstance(inc, str) and isinstance(cor, str):
                disallowed[(inc, cor)] = str(reason)
    forbidden_subs = [
        str(s) for s in payload.get("forbidden_correct_substrings", []) if isinstance(s, str) and s
    ]
    return disallowed, forbidden_subs


def _compute_subcategory_priorities(dataset_path: Path) -> dict[str, Any]:
    """Count all 14 canonical subcategories in final_dataset_in_V4.json ascending."""
    counts: Counter[str] = Counter({sub: 0 for sub in CANONICAL_SUBCATEGORIES})
    records: list[dict[str, Any]] = []
    if dataset_path.exists():
        records = load_dataset_safe(dataset_path)
        for rec in records:
            if not isinstance(rec, dict):
                continue
            for err in rec.get("errors", []):
                if isinstance(err, dict):
                    sub = err.get("error_subcategory")
                    if sub in counts:
                        counts[sub] += 1

    ordered = sorted(counts.items(), key=lambda kv: (kv[1], kv[0]))
    return {
        "dataset_total_records": len(records),
        "subcategories_ascending_priority": [
            {"priority_rank": idx, "subcategory": sub, "count": cnt}
            for idx, (sub, cnt) in enumerate(ordered, start=1)
        ],
        "counts_by_subcategory": dict(ordered),
    }


def _reserved_sentence_ids_for_pool(state: dict[str, Any], pool_id: str) -> set[str]:
    """Return sentence_ids already consumed or reserved in active uncommitted batches for pool_id."""
    pool_meta = state.get("pools", {}).get(pool_id, {})
    reserved = set(pool_meta.get("consumed_sentence_ids", []))
    for batch_meta in state.get("batches", {}).values():
        if batch_meta.get("pool_id") == pool_id and batch_meta.get("status") != "committed":
            reserved.update(batch_meta.get("allocated_sentence_ids", []))
    return reserved


def _reserved_clean_hashes(state: dict[str, Any]) -> set[str]:
    """Return text hashes reserved in any uncommitted clean_gemini_source batch."""
    reserved: set[str] = set()
    for batch_meta in state.get("batches", {}).values():
        if batch_meta.get("source_mode") == "clean_gemini_source" and batch_meta.get("status") != "committed":
            reserved.update(batch_meta.get("allocated_text_hashes", []))
    return reserved


def _active_uncommitted_batches(state: dict[str, Any]) -> list[str]:
    return [
        bid
        for bid, meta in state.get("batches", {}).items()
        if meta.get("status") in {"prepared", "partial", "staged"}
    ]


def prepare_generation_batch(
    pool_id: str | None = None,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    source_dir: Path = CLEAN_GEMINI_SOURCE_DIR,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Prepare a generation batch from Clean_Gemini_Sentenses (default) or a legacy LOCKED_CLEAN pool."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")

    state = load_or_init_pipeline_state(state_path)
    batch_num = int(state.get("next_batch_number", 1))
    batch_id = f"batch_{batch_num:03d}"

    input_path = staging_dir / f"{batch_id}_input.json"
    priorities_path = staging_dir / f"{batch_id}_priorities.json"
    pending_path = staging_dir / f"{batch_id}_pending_counts.json"
    staging_path = staging_dir / f"{batch_id}_staging.json"
    meta_path = staging_dir / f"{batch_id}_meta.json"
    flagged_path = staging_dir / f"{batch_id}_flagged_source.json"
    cap_rejections_path = staging_dir / f"{batch_id}_cap_rejections.json"

    warnings_out: list[str] = []
    uncommitted = _active_uncommitted_batches(state)
    if uncommitted:
        warnings_out.append(
            f"Uncommitted batch(es) already exist: {uncommitted}. Consider resuming before starting a new batch."
        )

    if pool_id is None:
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

        batch_input = [
            {
                "sentence_id": f"B{batch_num:03d}-S{idx:04d}",
                "source_mode": "clean_gemini_source",
                "source_file": item["source_file"],
                "source_index": item["source_index"],
                "text_hash": item["text_hash"],
                "correct_text": item["correct_text"],
                "text_domain": item.get("text_domain", "علمی"),
            }
            for idx, item in enumerate(items, start=1)
        ]
        source_mode = "clean_gemini_source"
        remaining_after = slice_res["remaining_unconsumed_count"]
        source_stats = {
            "files_touched": slice_res["files_touched"],
            "duplicate_count": slice_res["duplicate_count"],
            "empty_count": slice_res["empty_count"],
            "mechanical_warning_count": slice_res["warning_count"],
            "mechanical_warnings_preview": slice_res["warnings"],
            "source_exhausted": slice_res["source_exhausted"],
        }
    else:
        pool_meta = state.get("pools", {}).get(pool_id)
        if not pool_meta:
            raise KeyError(f"PHASE_GATE_ERROR: Unknown pool_id {pool_id!r} in {state_path}")
        if pool_meta.get("status") != POOL_STATUS_LOCKED_CLEAN:
            raise RuntimeError(
                f"PHASE_GATE_ERROR: Pool {pool_id} has status {pool_meta.get('status')!r}; "
                f"Phase 2 requires status == {POOL_STATUS_LOCKED_CLEAN!r}."
            )

        clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
        if not clean_path.exists():
            raise FileNotFoundError(f"Locked clean pool file not found: {clean_path}")
        clean_items = json.loads(clean_path.read_text(encoding="utf-8"))

        reserved_ids = _reserved_sentence_ids_for_pool(state, pool_id)
        available = [item for item in clean_items if item["sentence_id"] not in reserved_ids]
        if not available:
            raise ValueError(f"No unconsumed clean sentences remain in {pool_id}.")

        sliced = available[:batch_size]
        batch_input = [
            {
                "sentence_id": item["sentence_id"],
                "pool_id": pool_id,
                "source_mode": "legacy_pool",
                "correct_text": item["clean_text"],
                "text_domain": item.get("text_domain", "علمی"),
                "clean_hash": item.get("clean_hash", ""),
            }
            for item in sliced
        ]
        source_mode = "legacy_pool"
        remaining_after = max(0, len(available) - len(batch_input))
        source_stats = {}

    priorities = {
        "batch_id": batch_id,
        "pool_id": pool_id,
        "source_mode": source_mode,
        "computed_at": datetime.now(timezone.utc).isoformat(),
        **_compute_subcategory_priorities(dataset_path),
    }

    staging_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(input_path, batch_input, indent=2, trailing_newline=True)
    atomic_write_json(priorities_path, priorities, indent=2, trailing_newline=True)
    atomic_write_json(pending_path, [], indent=2, trailing_newline=True)
    atomic_write_json(flagged_path, [], indent=2, trailing_newline=True)
    atomic_write_json(cap_rejections_path, [], indent=2, trailing_newline=True)
    atomic_write_json(
        meta_path,
        {
            "batch_id": batch_id,
            "pool_id": pool_id,
            "source_mode": source_mode,
            "sentence_records": {},
            "deferred_records": {},
            "flagged_records": {},
        },
        indent=2,
        trailing_newline=True,
    )

    state["next_batch_number"] = batch_num + 1
    state.setdefault("batches", {})[batch_id] = {
        "batch_id": batch_id,
        "pool_id": pool_id,
        "source_mode": source_mode,
        "status": "prepared",
        "batch_size": len(batch_input),
        "target_batch_size": batch_size,
        "staged_count": 0,
        "deferred_count": 0,
        "flagged_count": 0,
        "backfilled_count": 0,
        "allocated_sentence_ids": [item["sentence_id"] for item in batch_input],
        "allocated_text_hashes": [item["text_hash"] for item in batch_input if item.get("text_hash")],
        "input_path": str(input_path),
        "priorities_path": str(priorities_path),
        "pending_counts_path": str(pending_path),
        "staging_path": str(staging_path),
        "meta_path": str(meta_path),
        "flagged_source_path": str(flagged_path),
        "cap_rejections_path": str(cap_rejections_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "pool_id": pool_id,
        "source_mode": source_mode,
        "status": "prepared",
        "sliced_count": len(batch_input),
        "remaining_clean_after_batch": remaining_after,
        "input_path": str(input_path),
        "priorities_path": str(priorities_path),
        "top_priority_subcategories": priorities["subcategories_ascending_priority"][:5],
        "warnings": warnings_out,
        **source_stats,
    }


def get_next_microbatch(
    batch_id: str,
    *,
    size: int = DEFAULT_MICROBATCH_SIZE,
    staging_dir: Path = STAGING_DIR,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Return only the next `size` unprocessed sentences for low-token error injection and resume."""
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")

    state = load_or_init_pipeline_state(state_path)
    batch_meta = state.get("batches", {}).get(batch_id)
    if not batch_meta:
        raise KeyError(f"Unknown batch_id {batch_id!r} in {state_path}")
    if batch_meta.get("source_mode") == CLEAN_MODE:
        raise ValueError(
            f"Batch {batch_id} is a clean_samples batch; use get-next-clean-microbatch instead."
        )

    input_path = staging_dir / f"{batch_id}_input.json"
    meta_path = staging_dir / f"{batch_id}_meta.json"
    priorities_path = staging_dir / f"{batch_id}_priorities.json"

    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    meta_data = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    processed_ids = (
        set(meta_data.get("sentence_records", {}).keys())
        | set(meta_data.get("deferred_records", {}).keys())
        | set(meta_data.get("flagged_records", {}).keys())
    )

    unprocessed = [item for item in batch_input if item["sentence_id"] not in processed_ids]
    next_slice = unprocessed[:size]

    top_priorities: list[dict[str, Any]] = []
    if priorities_path.exists():
        p_data = json.loads(priorities_path.read_text(encoding="utf-8"))
        top_priorities = p_data.get("subcategories_ascending_priority", [])[:6]

    processed_count = len(processed_ids)
    return {
        "batch_id": batch_id,
        "requested_size": size,
        "returned_count": len(next_slice),
        "processed_count": processed_count,
        "remaining_unprocessed_count": len(unprocessed),
        "total_input": len(batch_input),
        "done": len(unprocessed) == 0,
        "suggest_fresh_session": processed_count > 0 and processed_count % 100 == 0,
        "top_priority_subcategories": top_priorities,
        "items": next_slice,
    }


def _normalize_phrase_query_item(raw_item: Any) -> tuple[str, str]:
    if isinstance(raw_item, dict):
        inc = raw_item.get("incorrect_phrase")
        cor = raw_item.get("correct_phrase")
    elif isinstance(raw_item, (list, tuple)) and len(raw_item) == 2:
        inc, cor = raw_item
    else:
        raise ValueError(f"Invalid phrase query item: {raw_item!r}")
    if not isinstance(inc, str) or not isinstance(cor, str) or not inc.strip() or not cor.strip():
        raise ValueError(f"incorrect_phrase and correct_phrase must be non-empty strings: {raw_item!r}")
    return inc, cor


def check_phrase_limits(
    batch_id: str,
    phrases: list[Any],
    *,
    staging_dir: Path = STAGING_DIR,
    counts_path: Path = PHRASE_COUNTS_PATH,
    cap: int = PAIR_REPETITION_CAP,
) -> dict[str, Any]:
    """Check (incorrect_phrase, correct_phrase) cap <= 20 across committed + batch pending counts."""
    pending_path = staging_dir / f"{batch_id}_pending_counts.json"
    committed_pairs, committed_inc = load_phrase_counts(counts_path)
    pending_pairs, pending_inc = load_pending_counts(pending_path)

    simulated_pairs: Counter[tuple[str, str]] = Counter(pending_pairs)
    simulated_inc: Counter[str] = Counter(pending_inc)

    results: list[dict[str, Any]] = []
    accepted_count = 0
    rejected_count = 0

    for item in phrases:
        inc, cor = _normalize_phrase_query_item(item)
        c_pair = committed_pairs.get((inc, cor), 0)
        p_pair = simulated_pairs.get((inc, cor), 0)
        current_pair = c_pair + p_pair
        c_inc = committed_inc.get(inc, 0)
        p_inc = simulated_inc.get(inc, 0)
        current_inc_total = c_inc + p_inc

        if current_pair >= cap:
            rejected_count += 1
            results.append(
                {
                    "incorrect_phrase": inc,
                    "correct_phrase": cor,
                    "status": "REJECTED",
                    "reason": "limit_exceeded",
                    "committed_pair_count": c_pair,
                    "pending_pair_count": p_pair,
                    "current_pair_count": current_pair,
                    "projected_pair_count": current_pair,
                    "cumulative_incorrect_phrase_total": current_inc_total,
                    "cap": cap,
                }
            )
        else:
            accepted_count += 1
            simulated_pairs[(inc, cor)] += 1
            simulated_inc[inc] += 1
            results.append(
                {
                    "incorrect_phrase": inc,
                    "correct_phrase": cor,
                    "status": "ACCEPTED",
                    "reason": "under_cap",
                    "committed_pair_count": c_pair,
                    "pending_pair_count": p_pair,
                    "current_pair_count": current_pair,
                    "projected_pair_count": current_pair + 1,
                    "cumulative_incorrect_phrase_total": current_inc_total + 1,
                    "cap": cap,
                }
            )

    return {
        "batch_id": batch_id,
        "cap": cap,
        "checked_count": len(results),
        "accepted_count": accepted_count,
        "rejected_count": rejected_count,
        "results": results,
    }


def validate_phase2_record(
    record: dict[str, Any],
    *,
    expected_correct_text: str,
    sentence_id: str,
    disallowed_fp: dict[tuple[str, str], str],
    forbidden_subs: list[str],
) -> tuple[list[str], dict[str, Any] | None, list[str]]:
    """Validate a single error-injected 5-key record cleanly and return (failures, clean_5key, styles)."""
    failures: list[str] = []
    if not isinstance(record, dict):
        return [f"{sentence_id}: INVALID_RECORD: entry must be a JSON object"], None, []

    extra_rec_keys = set(record.keys()) - set(REQUIRED_RECORD_KEYS) - {"sentence_id", "decision", "style"}
    if extra_rec_keys:
        failures.append(f"{sentence_id}: UNEXPECTED_RECORD_KEYS: {sorted(extra_rec_keys)}")

    clean_rec = {
        "incorrect_text": record.get("incorrect_text"),
        "correct_text": record.get("correct_text"),
        "errors": [],
        "text_domain": record.get("text_domain"),
        "language": record.get("language", EXPECTED_LANGUAGE),
    }

    raw_errors = record.get("errors")
    if isinstance(raw_errors, list):
        clean_errors: list[dict[str, Any]] = []
        err_styles: list[str] = []
        default_style = record.get("style", "realistic")
        for idx, err in enumerate(raw_errors):
            if not isinstance(err, dict):
                clean_errors.append(err)  # schema check flags this cleanly
                continue
            extra_err_keys = set(err.keys()) - set(REQUIRED_ERROR_KEYS) - {"style"}
            if extra_err_keys:
                failures.append(
                    f"{sentence_id}: UNEXPECTED_ERROR_KEYS: errors[{idx}] has {sorted(extra_err_keys)}"
                )
            style_val = err.get("style", default_style)
            if style_val not in ERROR_STYLES:
                failures.append(
                    f"{sentence_id}: INVALID_ERROR_STYLE: errors[{idx}] style {style_val!r} not in {sorted(ERROR_STYLES)}"
                )
                style_val = "realistic"
            err_styles.append(style_val)
            clean_errors.append({k: err[k] for k in REQUIRED_ERROR_KEYS if k in err})
        clean_rec["errors"] = clean_errors
    else:
        clean_rec["errors"] = raw_errors
        err_styles = []

    for issue in validate_record_schema(clean_rec):
        failures.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")
    if failures:
        return failures, None, []

    if clean_rec["correct_text"] != expected_correct_text:
        failures.append(
            f"{sentence_id}: IMMUTABLE_CORRECT_TEXT_VIOLATION: correct_text differs from locked Cleaned_Pool"
        )

    errors = clean_rec["errors"]
    if not errors:
        failures.append(
            f"{sentence_id}: EMPTY_ERRORS_FORBIDDEN: 'errors': [] is disallowed; inject 1-4 errors or use decision='DEFER'"
        )
        return failures, None, []

    if len(errors) > 4:
        failures.append(
            f"{sentence_id}: TOO_MANY_ERRORS: {len(errors)} errors exceeds maximum 4 per sentence"
        )

    ok, rebuilt, msg = reconstruct_correct_text(clean_rec["incorrect_text"], errors)
    if not ok:
        failures.append(f"{sentence_id}: RECONSTRUCTION_FAILED: {msg}")
    elif rebuilt != clean_rec["correct_text"]:
        failures.append(
            f"{sentence_id}: RECONSTRUCTION_MISMATCH: rebuilding incorrect_text via errors does not equal correct_text"
        )

    for idx, err in enumerate(errors):
        inc = err["incorrect_phrase"]
        cor = err["correct_phrase"]
        if inc == cor:
            failures.append(
                f"{sentence_id}: NOOP_ERROR_PHRASE: errors[{idx}] has identical incorrect_phrase and correct_phrase"
            )
        if (inc, cor) in disallowed_fp:
            failures.append(
                f"{sentence_id}: FORBIDDEN_FALSE_POSITIVE: ({inc!r}, {cor!r}) — {disallowed_fp[(inc, cor)]}"
            )
        for sub in forbidden_subs:
            if sub in cor:
                failures.append(
                    f"{sentence_id}: FORBIDDEN_CORRECT_PHRASE_CHAR: errors[{idx}].correct_phrase contains {sub!r}"
                )
        for issue in check_forbidden_correct_chars(cor, f"errors[{idx}].correct_phrase"):
            if issue["severity"] == "high" or issue["code"] == "diacritic_or_tanween_in_correct":
                failures.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")
        for issue in check_strict_persian_orthography(cor, f"errors[{idx}].correct_phrase"):
            failures.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")
        for issue in check_explanation_sanity(err, idx):
            failures.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")

    return failures, clean_rec, err_styles


def _rebuild_staging_and_pending(
    *,
    batch_input: list[dict[str, Any]],
    sentence_records: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Counter[tuple[str, str]]]:
    """Produce ordered 5-key staging records and pending pair counts from sentence_records."""
    staged_list: list[dict[str, Any]] = []
    pair_counter: Counter[tuple[str, str]] = Counter()
    for inp in batch_input:
        sid = inp["sentence_id"]
        if sid not in sentence_records:
            continue
        rec = sentence_records[sid]["record"]
        staged_list.append(rec)
        for err in rec["errors"]:
            pair_counter[(err["incorrect_phrase"], err["correct_phrase"])] += 1

    pending_rows = [
        {"incorrect_phrase": inc, "correct_phrase": cor, "count": cnt}
        for (inc, cor), cnt in sorted(pair_counter.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    ]
    return staged_list, pending_rows, pair_counter


def validate_gen_microbatch(
    batch_id: str,
    microbatch_items: list[dict[str, Any]],
    *,
    staging_dir: Path = STAGING_DIR,
    source_dir: Path = CLEAN_GEMINI_SOURCE_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    counts_path: Path = PHRASE_COUNTS_PATH,
    fp_path: Path = FORBIDDEN_FALSE_POSITIVES_PATH,
    deferred_archive_path: Path = DEFERRED_ARCHIVE_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
    cap: int = PAIR_REPETITION_CAP,
) -> dict[str, Any]:
    """Validate a Phase-2 error-injected micro-batch and checkpoint into Staging/."""
    if not isinstance(microbatch_items, list) or not microbatch_items:
        raise ValueError("microbatch_items must be a non-empty JSON list")

    state = load_or_init_pipeline_state(state_path)
    batch_meta = state.get("batches", {}).get(batch_id)
    if not batch_meta:
        raise KeyError(f"Unknown batch_id {batch_id!r} in {state_path}")
    if batch_meta.get("status") == "committed":
        raise RuntimeError(f"Cannot stage into already-committed batch {batch_id}")
    if batch_meta.get("source_mode") == CLEAN_MODE:
        raise ValueError(
            f"Batch {batch_id} is a clean_samples batch; use build-clean-microbatch instead."
        )

    source_mode = batch_meta.get("source_mode", "legacy_pool")
    input_path = staging_dir / f"{batch_id}_input.json"
    staging_path = staging_dir / f"{batch_id}_staging.json"
    pending_path = staging_dir / f"{batch_id}_pending_counts.json"
    meta_path = staging_dir / f"{batch_id}_meta.json"
    flagged_path = staging_dir / f"{batch_id}_flagged_source.json"
    cap_rejections_path = staging_dir / f"{batch_id}_cap_rejections.json"

    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    input_map = {item["sentence_id"]: item for item in batch_input}
    existing_meta = (
        json.loads(meta_path.read_text(encoding="utf-8"))
        if meta_path.exists()
        else {
            "batch_id": batch_id,
            "pool_id": batch_meta.get("pool_id"),
            "source_mode": source_mode,
            "sentence_records": {},
            "deferred_records": {},
            "flagged_records": {},
        }
    )
    sentence_records: dict[str, dict[str, Any]] = dict(existing_meta.get("sentence_records", {}))
    deferred_records: dict[str, dict[str, Any]] = dict(existing_meta.get("deferred_records", {}))
    flagged_records: dict[str, dict[str, Any]] = dict(existing_meta.get("flagged_records", {}))

    disallowed_fp, forbidden_subs = load_forbidden_false_positives(fp_path)
    committed_pairs, _ = load_phrase_counts(counts_path)

    # Start running pair counter excluding any sentence_ids overwritten by this micro-batch
    incoming_sids = {
        entry.get("sentence_id")
        for entry in microbatch_items
        if isinstance(entry, dict) and isinstance(entry.get("sentence_id"), str)
    }
    running_pending: Counter[tuple[str, str]] = Counter()
    for sid, meta_entry in sentence_records.items():
        if sid in incoming_sids:
            continue
        for err in meta_entry["record"]["errors"]:
            running_pending[(err["incorrect_phrase"], err["correct_phrase"])] += 1

    seen_in_batch: set[str] = set()
    failures: list[str] = []
    cap_rejection_events: list[dict[str, Any]] = []
    staged_updates: dict[str, dict[str, Any]] = {}
    deferred_updates: dict[str, dict[str, Any]] = {}
    flagged_updates: dict[str, dict[str, Any]] = {}

    for pos, entry in enumerate(microbatch_items):
        if not isinstance(entry, dict):
            failures.append(f"item[{pos}]: INVALID_ENTRY: entry must be a JSON object")
            continue

        sid = entry.get("sentence_id")
        if not isinstance(sid, str) or sid not in input_map:
            failures.append(f"item[{pos}]: UNKNOWN_SENTENCE_ID: {sid!r} not in {batch_id}")
            continue
        if sid in seen_in_batch:
            failures.append(f"{sid}: DUPLICATE_SENTENCE_ID_IN_MICROBATCH")
            continue
        seen_in_batch.add(sid)

        decision = entry.get("decision", "INJECT")
        if decision not in GEN_DECISIONS:
            failures.append(f"{sid}: INVALID_DECISION: {decision!r} not in {sorted(GEN_DECISIONS)}")
            continue

        inp = input_map[sid]
        if decision == "DEFER":
            reason = str(entry.get("reason", "")).strip()
            if not reason:
                failures.append(f"{sid}: MISSING_DEFER_REASON: DEFER requires non-empty reason")
                continue
            deferred_updates[sid] = {
                "batch_id": batch_id,
                "pool_id": inp.get("pool_id"),
                "source_file": inp.get("source_file"),
                "source_index": inp.get("source_index"),
                "text_hash": inp.get("text_hash"),
                "sentence_id": sid,
                "correct_text": inp["correct_text"],
                "text_domain": inp.get("text_domain", "علمی"),
                "reason": reason,
                "deferred_at": datetime.now(timezone.utc).isoformat(),
            }
            continue

        if decision == "FLAGGED_DIRTY_SOURCE":
            reason = str(entry.get("reason", "")).strip()
            if not reason:
                failures.append(
                    f"{sid}: MISSING_FLAG_REASON: FLAGGED_DIRTY_SOURCE requires non-empty reason"
                )
                continue
            flagged_updates[sid] = {
                "batch_id": batch_id,
                "source_file": inp.get("source_file"),
                "source_index": inp.get("source_index"),
                "text_hash": inp.get("text_hash"),
                "sentence_id": sid,
                "correct_text": inp["correct_text"],
                "text_domain": inp.get("text_domain", "علمی"),
                "reason": reason,
                "flagged_at": datetime.now(timezone.utc).isoformat(),
            }
            continue

        candidate = dict(entry)
        candidate.setdefault("text_domain", inp.get("text_domain", "علمی"))
        candidate.setdefault("language", EXPECTED_LANGUAGE)
        item_failures, clean_rec, err_styles = validate_phase2_record(
            candidate,
            expected_correct_text=inp["correct_text"],
            sentence_id=sid,
            disallowed_fp=disallowed_fp,
            forbidden_subs=forbidden_subs,
        )
        if item_failures or clean_rec is None:
            failures.extend(item_failures)
            continue

        # Check cap-20 across committed + active pending + earlier items in this micro-batch
        local_pairs: Counter[tuple[str, str]] = Counter()
        cap_failed = False
        for err in clean_rec["errors"]:
            pair = (err["incorrect_phrase"], err["correct_phrase"])
            local_pairs[pair] += 1
            projected = committed_pairs.get(pair, 0) + running_pending.get(pair, 0) + local_pairs[pair]
            if projected > cap:
                failures.append(
                    f"{sid}: CAP_20_EXCEEDED: pair ({pair[0]!r}, {pair[1]!r}) would reach {projected} > {cap}"
                )
                cap_rejection_events.append(
                    {
                        "sentence_id": sid,
                        "incorrect_phrase": pair[0],
                        "correct_phrase": pair[1],
                        "projected_count": projected,
                        "cap": cap,
                        "rejected_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                cap_failed = True
        if cap_failed:
            continue

        for pair, cnt in local_pairs.items():
            running_pending[pair] += cnt

        staged_updates[sid] = {
            "sentence_id": sid,
            "error_styles": err_styles,
            "record": clean_rec,
        }

    if cap_rejection_events:
        existing_rejs: list[dict[str, Any]] = []
        if cap_rejections_path.exists():
            existing_rejs = json.loads(cap_rejections_path.read_text(encoding="utf-8"))
        existing_rejs.extend(cap_rejection_events)
        atomic_write_json(cap_rejections_path, existing_rejs, indent=2, trailing_newline=True)

    if failures:
        raise ValueError("Phase-2 micro-batch validation failed:\n- " + "\n- ".join(failures))

    for sid, item in staged_updates.items():
        deferred_records.pop(sid, None)
        flagged_records.pop(sid, None)
        sentence_records[sid] = item
    for sid, item in deferred_updates.items():
        sentence_records.pop(sid, None)
        flagged_records.pop(sid, None)
        deferred_records[sid] = item
    for sid, item in flagged_updates.items():
        sentence_records.pop(sid, None)
        deferred_records.pop(sid, None)
        flagged_records[sid] = item

    # Auto-backfill replacement sentences from Clean_Gemini_Sentenses for newly flagged dirty items
    newly_flagged_count = sum(1 for sid in flagged_updates if sid not in existing_meta.get("flagged_records", {}))
    backfilled_items: list[dict[str, Any]] = []
    backfill_warnings: list[str] = []
    if source_mode == "clean_gemini_source" and newly_flagged_count > 0:
        exclude_hashes = _reserved_clean_hashes(state)
        exclude_hashes.update(item["text_hash"] for item in batch_input if item.get("text_hash"))
        slice_res = slice_unconsumed_clean_sentences(
            newly_flagged_count,
            source_dir=source_dir,
            dataset_path=dataset_path,
            state=state,
            exclude_hashes=exclude_hashes,
        )
        next_idx = len(batch_input) + 1
        batch_num = int(batch_id.split("_")[-1])
        for item in slice_res["items"]:
            new_sid = f"B{batch_num:03d}-S{next_idx:04d}"
            next_idx += 1
            new_entry = {
                "sentence_id": new_sid,
                "source_mode": "clean_gemini_source",
                "source_file": item["source_file"],
                "source_index": item["source_index"],
                "text_hash": item["text_hash"],
                "correct_text": item["correct_text"],
                "text_domain": item.get("text_domain", "علمی"),
                "backfill_for_flagged": True,
            }
            batch_input.append(new_entry)
            backfilled_items.append(new_entry)
        if backfilled_items:
            atomic_write_json(input_path, batch_input, indent=2, trailing_newline=True)
            batch_meta.setdefault("allocated_sentence_ids", []).extend(x["sentence_id"] for x in backfilled_items)
            batch_meta.setdefault("allocated_text_hashes", []).extend(x["text_hash"] for x in backfilled_items)
            batch_meta["backfilled_count"] = int(batch_meta.get("backfilled_count", 0)) + len(backfilled_items)
        if len(backfilled_items) < newly_flagged_count:
            backfill_warnings.append(
                f"SOURCE_EXHAUSTED: Needed {newly_flagged_count} backfill sentence(s) for FLAGGED_DIRTY_SOURCE, "
                f"found only {len(backfilled_items)}."
            )

    staged_list, pending_rows, _ = _rebuild_staging_and_pending(
        batch_input=batch_input,
        sentence_records=sentence_records,
    )

    # Atomic checkpoints (batch_YYY_staging.json preserves exact indent=4, ensure_ascii=False)
    atomic_write_json(staging_path, staged_list, indent=4, trailing_newline=False)
    atomic_write_json(pending_path, pending_rows, indent=2, trailing_newline=True)
    atomic_write_json(flagged_path, list(flagged_records.values()), indent=2, trailing_newline=True)
    existing_meta["sentence_records"] = sentence_records
    existing_meta["deferred_records"] = deferred_records
    existing_meta["flagged_records"] = flagged_records
    atomic_write_json(meta_path, existing_meta, indent=2, trailing_newline=True)

    # Update persistent deferred_for_other_categories.json cleanly (idempotent per sentence_id)
    existing_def: list[dict[str, Any]] = []
    if deferred_archive_path.exists():
        existing_def = json.loads(deferred_archive_path.read_text(encoding="utf-8"))
    def_map = {d["sentence_id"]: d for d in existing_def if isinstance(d, dict) and "sentence_id" in d}
    for sid in staged_updates:
        def_map.pop(sid, None)
    for sid in flagged_updates:
        def_map.pop(sid, None)
    for sid, item in deferred_updates.items():
        def_map[sid] = item
    atomic_write_json(deferred_archive_path, list(def_map.values()), indent=2, trailing_newline=True)

    style_counts: Counter[str] = Counter()
    for meta_entry in sentence_records.values():
        style_counts.update(meta_entry.get("error_styles", []))
    total_err = sum(style_counts.values())
    realistic_ratio = (style_counts.get("realistic", 0) / total_err) if total_err else 1.0

    handled_count = len(sentence_records) + len(deferred_records) + len(flagged_records)
    batch_status = "staged" if handled_count == len(batch_input) else "partial"
    batch_meta["status"] = batch_status
    batch_meta["batch_size"] = len(batch_input)
    batch_meta["staged_count"] = len(staged_list)
    batch_meta["deferred_count"] = len(deferred_records)
    batch_meta["flagged_count"] = len(flagged_records)
    batch_meta["total_input"] = len(batch_input)
    batch_meta["error_style_counts"] = dict(style_counts)
    batch_meta["realistic_ratio"] = round(realistic_ratio, 4)
    batch_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "status": batch_status,
        "staged_count": len(staged_list),
        "deferred_count": len(deferred_records),
        "flagged_count": len(flagged_records),
        "backfilled_count": len(backfilled_items),
        "handled_count": handled_count,
        "total_input": len(batch_input),
        "error_style_counts": dict(style_counts),
        "realistic_ratio": round(realistic_ratio, 4),
        "staging_path": str(staging_path),
        "pending_counts_path": str(pending_path),
        "flagged_source_path": str(flagged_path),
        "warnings": backfill_warnings,
    }
