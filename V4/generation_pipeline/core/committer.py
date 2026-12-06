"""Phase 3: Batch review diff generation, manual-edit safe re-validation, backups, and atomic commit."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import atomic_write_json, load_dataset_safe
from cleaning_pipeline.core.checks import normalize_key
from cleaning_pipeline.core.committer import _create_backup
from cleaning_pipeline.core.repairer import _word_diff_markdown

from generation_pipeline.core.config import (
    BACKUPS_DIR,
    CANONICAL_SUBCATEGORIES,
    FINAL_DATASET_PATH,
    FORBIDDEN_FALSE_POSITIVES_PATH,
    PAIR_REPETITION_CAP,
    PHRASE_COUNTS_PATH,
    PIPELINE_STATE_PATH,
    POOL_STATUS_CONSUMED,
    POOL_STATUS_LOCKED_CLEAN,
    REQUIRED_RECORD_KEYS,
    STAGING_DIR,
)
from generation_pipeline.core.pool_manager import load_or_init_pipeline_state
from generation_pipeline.core.staging_engine import (
    load_forbidden_false_positives,
    load_phrase_counts,
    validate_phase2_record,
)


def _load_staging_json_strict(staging_path: Path) -> list[dict[str, Any]]:
    """Load Staging/batch_YYY_staging.json strictly, surfacing exact JSON syntax line/col on error."""
    if not staging_path.exists():
        raise FileNotFoundError(f"Staging file not found: {staging_path}")
    raw = staging_path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"INVALID_STAGING_JSON: {staging_path.name} syntax error at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(data, list):
        raise ValueError(f"INVALID_STAGING_JSON: {staging_path.name} root must be a JSON list")
    return data


def generate_batch_diff(
    batch_id: str,
    *,
    staging_dir: Path = STAGING_DIR,
    counts_path: Path = PHRASE_COUNTS_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
    cap: int = PAIR_REPETITION_CAP,
) -> dict[str, Any]:
    """Generate Staging/batch_YYY_diff.md with balance stats, ~80/20 ratio, cap watchlist, and diffs."""
    state = load_or_init_pipeline_state(state_path)
    batch_meta = state.get("batches", {}).get(batch_id)
    if not batch_meta:
        raise KeyError(f"Unknown batch_id {batch_id!r} in {state_path}")

    input_path = staging_dir / f"{batch_id}_input.json"
    staging_path = staging_dir / f"{batch_id}_staging.json"
    meta_path = staging_dir / f"{batch_id}_meta.json"
    diff_path = staging_dir / f"{batch_id}_diff.md"

    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    staged_records = _load_staging_json_strict(staging_path)
    meta_data = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    deferred_records = meta_data.get("deferred_records", {})
    committed_pairs, committed_inc = load_phrase_counts(counts_path)

    sub_counts: Counter[str] = Counter()
    batch_pairs: Counter[tuple[str, str]] = Counter()
    batch_inc: Counter[str] = Counter()
    for rec in staged_records:
        for err in rec.get("errors", []):
            sub = err.get("error_subcategory", "")
            inc = err.get("incorrect_phrase", "")
            cor = err.get("correct_phrase", "")
            sub_counts[sub] += 1
            batch_pairs[(inc, cor)] += 1
            batch_inc[inc] += 1

    style_counts: Counter[str] = Counter()
    for entry in meta_data.get("sentence_records", {}).values():
        style_counts.update(entry.get("error_styles", []))
    total_styled = sum(style_counts.values())
    realistic_n = style_counts.get("realistic", 0)
    edge_n = style_counts.get("edge_case", 0)
    realistic_pct = (realistic_n / total_styled * 100.0) if total_styled else 0.0
    edge_pct = (edge_n / total_styled * 100.0) if total_styled else 0.0

    watchlist: list[tuple[tuple[str, str], int, int, int, int]] = []
    for pair, b_cnt in batch_pairs.items():
        c_cnt = committed_pairs.get(pair, 0)
        total_pair = c_cnt + b_cnt
        total_inc = committed_inc.get(pair[0], 0) + batch_inc.get(pair[0], 0)
        if total_pair >= cap - 5:
            watchlist.append((pair, c_cnt, b_cnt, total_pair, total_inc))
    watchlist.sort(key=lambda item: (-item[3], item[0][0], item[0][1]))

    total_errors = sum(sub_counts.values())
    lines: list[str] = [
        f"# Phase-3 Generation Batch Review — {batch_id}",
        "",
        "## Summary Metrics",
        f"- **Pool ID:** `{batch_meta.get('pool_id', '')}`",
        f"- **Batch Input Sentences:** {len(batch_input)}",
        f"- **Generated Records (Staged):** {len(staged_records)}",
        f"- **Deferred Sentences:** {len(deferred_records)}",
        f"- **Total Injected Errors:** {total_errors}",
        f"- **Error Style Mix (~80/20 Target):** `realistic`: {realistic_n} ({realistic_pct:.1f}%), `edge_case`: {edge_n} ({edge_pct:.1f}%)",
        "",
        "## 14-Subcategory Distribution",
        "",
        "| Subcategory | Count |",
        "| --- | ---: |",
    ]
    for sub in sorted(CANONICAL_SUBCATEGORIES):
        lines.append(f"| {sub} | {sub_counts.get(sub, 0)} |")
    lines.append("")

    lines.extend([f"## Cap-{cap} Watchlist (>= {cap - 5}) & Cumulative `incorrect_phrase` Totals", ""])
    if not watchlist:
        lines.append("_(No phrase pairs at or above 15 occurrences)_")
    else:
        lines.extend(
            [
                "| `incorrect_phrase` | `correct_phrase` | Committed | Batch | Projected Pair Total | Cumulative `incorrect_phrase` Total |",
                "| --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for (inc, cor), c_cnt, b_cnt, total_pair, total_inc in watchlist:
            lines.append(f"| `{inc}` | `{cor}` | {c_cnt} | {b_cnt} | **{total_pair}/{cap}** | {total_inc} |")
    lines.append("")

    lines.extend([f"## All Staged Records ({len(staged_records)})", ""])
    for idx, rec in enumerate(staged_records, start=1):
        lines.extend(
            [
                f"### Record {idx:03d} (`{rec.get('text_domain', '')}`)",
                f"- **Diff (`incorrect_text` -> `correct_text`):** {_word_diff_markdown(rec['incorrect_text'], rec['correct_text'])}",
                f"- **incorrect_text:** {rec['incorrect_text']}",
                f"- **correct_text:** {rec['correct_text']}",
            ]
        )
        for e_idx, err in enumerate(rec.get("errors", []), start=1):
            pair = (err["incorrect_phrase"], err["correct_phrase"])
            inc_tot = committed_inc.get(pair[0], 0) + batch_inc.get(pair[0], 0)
            pair_tot = committed_pairs.get(pair, 0) + batch_pairs.get(pair, 0)
            lines.append(
                f"  - Error {e_idx} [`{err['error_subcategory']}`] `{pair[0]}` -> `{pair[1]}` "
                f"(pair: {pair_tot}/{cap}, inc_total: {inc_tot}): {err['explanation']}"
            )
        lines.append("")

    diff_path.parent.mkdir(parents=True, exist_ok=True)
    with open(diff_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")

    batch_meta["diff_path"] = str(diff_path)
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "diff_path": str(diff_path),
        "staged_count": len(staged_records),
        "deferred_count": len(deferred_records),
        "total_errors": total_errors,
        "watchlist_count": len(watchlist),
        "realistic_pct": round(realistic_pct, 1),
        "edge_case_pct": round(edge_pct, 1),
    }


def _reconstruct_updated_counts_rows(
    committed_pairs: dict[tuple[str, str], int],
    batch_pairs: Counter[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Return sorted rows for old_data_error_phrase_counts.json after adding committed batch pairs."""
    merged: Counter[tuple[str, str]] = Counter(committed_pairs)
    for pair, cnt in batch_pairs.items():
        merged[pair] += cnt
    return [
        {"incorrect_phrase": inc, "correct_phrase": cor, "count": count}
        for (inc, cor), count in sorted(merged.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
        if count > 0
    ]


def commit_generation_batch(
    batch_id: str,
    *,
    user_approved: bool = False,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    counts_path: Path = PHRASE_COUNTS_PATH,
    fp_path: Path = FORBIDDEN_FALSE_POSITIVES_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
    backups_dir: Path = BACKUPS_DIR,
    cap: int = PAIR_REPETITION_CAP,
) -> dict[str, Any]:
    """Commit approved Staging/batch_YYY_staging.json after full re-validation and backups."""
    if not user_approved:
        raise PermissionError(
            "PERMISSION DENIED: commit-batch modifies final_dataset_in_V4.json and "
            "old_data_error_phrase_counts.json and requires explicit --approve."
        )

    state = load_or_init_pipeline_state(state_path)
    batch_meta = state.get("batches", {}).get(batch_id)
    if not batch_meta:
        raise KeyError(f"Unknown batch_id {batch_id!r} in {state_path}")
    if batch_meta.get("status") == "committed":
        raise RuntimeError(f"Batch {batch_id} is already committed.")

    input_path = staging_dir / f"{batch_id}_input.json"
    staging_path = staging_dir / f"{batch_id}_staging.json"
    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    surviving_records = _load_staging_json_strict(staging_path)

    valid_correct_texts = {item["correct_text"]: item["sentence_id"] for item in batch_input}
    disallowed_fp, forbidden_subs = load_forbidden_false_positives(fp_path)
    committed_pairs, _ = load_phrase_counts(counts_path)
    current_records = load_dataset_safe(dataset_path) if dataset_path.exists() else []
    existing_correct_keys = {
        normalize_key(rec["correct_text"])
        for rec in current_records
        if isinstance(rec, dict) and isinstance(rec.get("correct_text"), str)
    }

    failures: list[str] = []
    batch_pairs: Counter[tuple[str, str]] = Counter()
    seen_batch_keys: set[str] = set()
    validated_records: list[dict[str, Any]] = []

    for idx, rec in enumerate(surviving_records):
        rec_label = f"record[{idx}]"
        if not isinstance(rec, dict):
            failures.append(f"{rec_label}: INVALID_RECORD: entry must be a JSON object")
            continue
        if set(rec.keys()) != set(REQUIRED_RECORD_KEYS):
            failures.append(
                f"{rec_label}: STRICT_SCHEMA_VIOLATION: keys {sorted(rec.keys())} != {sorted(REQUIRED_RECORD_KEYS)}"
            )
            continue

        cor_text = rec.get("correct_text", "")
        if cor_text not in valid_correct_texts:
            failures.append(
                f"{rec_label}: IMMUTABLE_CORRECT_TEXT_VIOLATION: correct_text does not match any locked sentence in {input_path.name}"
            )
            continue

        sid = valid_correct_texts[cor_text]
        norm_k = normalize_key(cor_text)
        if norm_k in existing_correct_keys:
            failures.append(f"{rec_label} ({sid}): DUPLICATE_IN_FINAL_DATASET: correct_text already exists")
            continue
        if norm_k in seen_batch_keys:
            failures.append(f"{rec_label} ({sid}): DUPLICATE_IN_STAGING: duplicate correct_text within batch")
            continue
        seen_batch_keys.add(norm_k)

        rec_failures, clean_rec, _ = validate_phase2_record(
            rec,
            expected_correct_text=cor_text,
            sentence_id=sid,
            disallowed_fp=disallowed_fp,
            forbidden_subs=forbidden_subs,
        )
        if rec_failures or clean_rec is None:
            failures.extend(f"{rec_label} ({msg})" for msg in rec_failures)
            continue

        for err in clean_rec["errors"]:
            pair = (err["incorrect_phrase"], err["correct_phrase"])
            batch_pairs[pair] += 1
            projected = committed_pairs.get(pair, 0) + batch_pairs[pair]
            if projected > cap:
                failures.append(
                    f"{rec_label} ({sid}): CAP_20_EXCEEDED: ({pair[0]!r}, {pair[1]!r}) reaches {projected} > {cap}"
                )
        validated_records.append(clean_rec)

    if failures:
        raise ValueError("Commit re-validation failed (zero files modified):\n- " + "\n- ".join(failures))

    dataset_backup = _create_backup(dataset_path, backups_dir)
    counts_backup = _create_backup(counts_path, backups_dir)

    updated_records = list(current_records) + validated_records
    updated_count_rows = _reconstruct_updated_counts_rows(committed_pairs, batch_pairs)

    atomic_write_json(dataset_path, updated_records, indent=4, trailing_newline=False)
    atomic_write_json(counts_path, updated_count_rows, indent=2, trailing_newline=True)

    now_iso = datetime.now(timezone.utc).isoformat()
    pool_id = batch_meta["pool_id"]
    pool_meta = state["pools"][pool_id]
    consumed_list = list(pool_meta.get("consumed_sentence_ids", []))
    consumed_set = set(consumed_list)
    for sid in batch_meta.get("allocated_sentence_ids", []):
        if sid not in consumed_set:
            consumed_list.append(sid)
            consumed_set.add(sid)

    clean_total = int(pool_meta.get("clean_count", 0))
    remaining_clean = max(0, clean_total - len(consumed_list))
    pool_meta["consumed_sentence_ids"] = consumed_list
    pool_meta["consumed_count"] = len(consumed_list)
    pool_meta["remaining_clean_count"] = remaining_clean
    pool_meta["status"] = POOL_STATUS_CONSUMED if len(consumed_list) >= clean_total else POOL_STATUS_LOCKED_CLEAN
    pool_meta["updated_at"] = now_iso

    batch_meta["status"] = "committed"
    batch_meta["committed_count"] = len(validated_records)
    batch_meta["committed_errors_count"] = sum(batch_pairs.values())
    batch_meta["committed_at"] = now_iso
    batch_meta["dataset_backup_path"] = str(dataset_backup) if dataset_backup else None
    batch_meta["counts_backup_path"] = str(counts_backup) if counts_backup else None
    if batch_id not in state.setdefault("committed_batches", []):
        state["committed_batches"].append(batch_id)
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "pool_id": pool_id,
        "previous_dataset_count": len(current_records),
        "committed_records_count": len(validated_records),
        "new_dataset_count": len(updated_records),
        "committed_errors_count": sum(batch_pairs.values()),
        "pool_consumed_count": len(consumed_list),
        "pool_remaining_clean_count": remaining_clean,
        "pool_status": pool_meta["status"],
        "dataset_backup_path": str(dataset_backup) if dataset_backup else None,
        "counts_backup_path": str(counts_backup) if counts_backup else None,
    }


def get_pipeline_status(state_path: Path = PIPELINE_STATE_PATH) -> dict[str, Any]:
    """Return high-level summary of Phase 1 pools, Phase 2/3 batches, and commits."""
    state = load_or_init_pipeline_state(state_path)
    pools_summary = {}
    for pid, meta in state.get("pools", {}).items():
        clean_cnt = int(meta.get("clean_count", 0))
        consumed_cnt = len(meta.get("consumed_sentence_ids", []))
        pools_summary[pid] = {
            "status": meta.get("status"),
            "extracted_count": meta.get("extracted_count", 0),
            "clean_count": clean_cnt,
            "drop_count": meta.get("drop_count", 0),
            "consumed_count": consumed_cnt,
            "remaining_clean_count": max(0, clean_cnt - consumed_cnt),
        }
    batches_summary = {
        bid: {
            "pool_id": meta.get("pool_id"),
            "status": meta.get("status"),
            "batch_size": meta.get("batch_size", 0),
            "staged_count": meta.get("staged_count", 0),
            "deferred_count": meta.get("deferred_count", 0),
            "committed_count": meta.get("committed_count", 0),
        }
        for bid, meta in state.get("batches", {}).items()
    }
    return {
        "consumed_raw_hashes_count": len(state.get("consumed_raw_hashes", [])),
        "committed_batches": state.get("committed_batches", []),
        "pools": pools_summary,
        "batches": batches_summary,
    }
