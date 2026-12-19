"""Phase 3: Batch review diff generation, manual-edit safe re-validation, backups, and atomic commit."""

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
from cleaning_pipeline.core.repairer import _word_diff_markdown

from generation_pipeline.core.config import (
    BACKUPS_DIR,
    CANONICAL_SUBCATEGORIES,
    CLEAN_MODE,
    COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
    DATASET_SUMMARY_PATH,
    FINAL_DATASET_PATH,
    FOCUS_SUBCATEGORY_WEIGHTS,
    FORBIDDEN_FALSE_POSITIVES_PATH,
    HOMOPHONES_MAP_PATH,
    PAIR_REPETITION_CAP,
    PERSIAN_LEXICON_PATH,
    PHRASE_COUNTS_PATH,
    PIPELINE_STATE_PATH,
    POOL_STATUS_CONSUMED,
    POOL_STATUS_LOCKED_CLEAN,
    REQUIRED_RECORD_KEYS,
    STAGING_DIR,
)
from generation_pipeline.core.state import load_or_init_pipeline_state
from generation_pipeline.core.summary import generate_dataset_summary
from generation_pipeline.core.staging_engine import (
    _focused_gate_failures,
    load_forbidden_false_positives,
    load_phrase_counts,
    validate_phase2_record,
)
from scripts.candidate_generator import (
    load_homophones,
    load_lexicon,
    load_spelling_exceptions,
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
    flagged_path = staging_dir / f"{batch_id}_flagged_source.json"
    cap_rejections_path = staging_dir / f"{batch_id}_cap_rejections.json"
    diff_path = staging_dir / f"{batch_id}_diff.md"
    review_summary_path = staging_dir / f"{batch_id}_review_summary.md"

    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    staged_records = _load_staging_json_strict(staging_path)
    meta_data = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    deferred_records = meta_data.get("deferred_records", {})
    flagged_records = (
        json.loads(flagged_path.read_text(encoding="utf-8"))
        if flagged_path.exists()
        else list(meta_data.get("flagged_records", {}).values())
    )
    cap_rejections = (
        json.loads(cap_rejections_path.read_text(encoding="utf-8"))
        if cap_rejections_path.exists()
        else []
    )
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
    source_label = batch_meta.get("source_mode", "legacy_pool")
    lines: list[str] = [
        f"# Phase-3 Generation Batch Review — {batch_id}",
        "",
        "## Summary Metrics",
        f"- **Source Mode:** `{source_label}`",
        f"- **Pool ID:** `{batch_meta.get('pool_id') or 'N/A'}`",
        f"- **Batch Input Sentences:** {len(batch_input)}",
        f"- **Generated Records (Staged):** {len(staged_records)}",
        f"- **Deferred Sentences:** {len(deferred_records)}",
        f"- **Flagged Dirty Source (`FLAGGED_DIRTY_SOURCE`):** {len(flagged_records)}",
        f"- **Backfilled Replacements:** {batch_meta.get('backfilled_count', 0)}",
        f"- **Cap-{cap} Rejections Logged:** {len(cap_rejections)}",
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

    # Focused mode sections (prd5.1)
    focus_list = list(batch_meta.get("focus_subcategories") or meta_data.get("focus_subcategories") or [])
    if focus_list:
        priorities_path = staging_dir / f"{batch_id}_priorities.json"
        priorities_data = (
            json.loads(priorities_path.read_text(encoding="utf-8")) if priorities_path.exists() else {}
        )
        weight_targets = priorities_data.get("subcategory_weight_targets") or {
            sub: FOCUS_SUBCATEGORY_WEIGHTS.get(sub, 0.0) for sub in focus_list
        }
        target_tier_by_sid = {
            item.get("sentence_id"): item.get("target_tier")
            for item in batch_input
            if isinstance(item.get("sentence_id"), str)
        }
        tier_sentence_counts: Counter[str] = Counter()
        for item in batch_input:
            tt = item.get("target_tier")
            if tt in {"common_80", "rare_20"}:
                tier_sentence_counts[tt] += 1
        tier_sent_total = sum(tier_sentence_counts.values()) or 1
        common_pct = tier_sentence_counts.get("common_80", 0) / tier_sent_total * 100.0
        rare_pct = tier_sentence_counts.get("rare_20", 0) / tier_sent_total * 100.0

        error_tier_counts: Counter[str] = Counter()
        error_source_counts: Counter[str] = Counter()
        rare_errors: list[tuple[str, dict[str, Any]]] = []
        override_errors: list[tuple[str, dict[str, Any]]] = []
        for sid, entry in meta_data.get("sentence_records", {}).items():
            rec = entry.get("record", {})
            emeta = entry.get("error_meta") or []
            for idx, err in enumerate(rec.get("errors", [])):
                em = emeta[idx] if idx < len(emeta) and isinstance(emeta[idx], dict) else {}
                tier = em.get("tier") or target_tier_by_sid.get(sid, "common_80")
                source = em.get("source", "candidate")
                error_tier_counts[tier] += 1
                error_source_counts[source] += 1
                if tier == "rare_20":
                    rare_errors.append((sid, err))
                if source == "agent_override":
                    override_errors.append((sid, err))
        focus_err_total = sum(error_tier_counts.values()) or 1
        cand_n = error_source_counts.get("candidate", 0)
        override_n = error_source_counts.get("agent_override", 0)
        lexicon_warnings = meta_data.get("lexicon_warnings", [])

        focus_lines = [
            "## Focused Mode — 3 Target Subcategories",
            f"- **Focus Subcategories:** {', '.join(f'`{s}`' for s in focus_list)}",
            "- **Weighted Targets:** " + ", ".join(
                f"`{sub}` {float(weight_targets.get(sub, 0.0)) * 100:.1f}%" for sub in focus_list
            ),
            "- **Measured Shares:** "
            + (", ".join(
                f"`{sub}` {sub_counts.get(sub, 0)} ({(sub_counts.get(sub, 0) / total_errors * 100.0) if total_errors else 0.0:.1f}%)"
                for sub in focus_list
            )),
            f"- **Tier Ratio (Sentences):** `common_80` {tier_sentence_counts.get('common_80', 0)} ({common_pct:.1f}%), "
            f"`rare_20` {tier_sentence_counts.get('rare_20', 0)} ({rare_pct:.1f}%) — target 80/20 ± 2%",
            f"- **Error Tier Mix:** `common_80` {error_tier_counts.get('common_80', 0)}, "
            f"`rare_20` {error_tier_counts.get('rare_20', 0)}",
            f"- **Candidate vs Agent Override Share:** `candidate` {cand_n} ({cand_n / focus_err_total * 100.0:.1f}%), "
            f"`agent_override` {override_n} ({override_n / focus_err_total * 100.0:.1f}%)",
            "",
            f"## Rare-20 Errors ({len(rare_errors)})",
            "",
        ]
        if not rare_errors:
            focus_lines.append("_(None)_")
        else:
            for sid, err in rare_errors:
                focus_lines.append(
                    f"- `{sid}` [`{err.get('error_subcategory', '')}`] "
                    f"`{err.get('incorrect_phrase', '')}` -> `{err.get('correct_phrase', '')}`: {err.get('explanation', '')}"
                )
        focus_lines.extend(["", f"## Agent Override Errors ({len(override_errors)})", ""])
        if not override_errors:
            focus_lines.append("_(None)_")
        else:
            for sid, err in override_errors:
                focus_lines.append(
                    f"- `{sid}` [`{err.get('error_subcategory', '')}`] "
                    f"`{err.get('incorrect_phrase', '')}` -> `{err.get('correct_phrase', '')}`: {err.get('explanation', '')}"
                )
        focus_lines.extend(["", f"## LEXICON_WARNING ({len(lexicon_warnings)})", ""])
        if not lexicon_warnings:
            focus_lines.append("_(None)_")
        else:
            for w in lexicon_warnings:
                focus_lines.append(
                    f"- `{w.get('sentence_id', '')}`: `{w.get('incorrect_phrase', '')}` -> "
                    f"`{w.get('correct_phrase', '')}` [`{w.get('error_subcategory', '')}`] — {w.get('warning', 'LEXICON_WARNING')}"
                )
        focus_lines.append("")
        lines.extend(focus_lines)

    # Dedicated section highlighting edge_case (~20%) errors for fast human review
    edge_items: list[tuple[str, dict[str, Any]]] = []
    for sid, entry in meta_data.get("sentence_records", {}).items():
        rec = entry.get("record", {})
        styles = entry.get("error_styles", [])
        for err, st in zip(rec.get("errors", []), styles):
            if st == "edge_case":
                edge_items.append((sid, err))
    lines.extend([f"## Edge-Case Errors Highlight (~20% Section, {len(edge_items)})", ""])
    if not edge_items:
        lines.append("_(No edge-case errors in this batch)_")
    else:
        for sid, err in edge_items:
            lines.append(
                f"- `{sid}` [`{err['error_subcategory']}`] `{err['incorrect_phrase']}` -> `{err['correct_phrase']}`: {err['explanation']}"
            )
    lines.append("")

    lines.extend([f"## Flagged Dirty Source (`FLAGGED_DIRTY_SOURCE`, {len(flagged_records)})", ""])
    if not flagged_records:
        lines.append("_(None)_")
    else:
        for item in flagged_records:
            lines.append(
                f"- `{item.get('sentence_id', '')}` (`{item.get('source_file', '')}#{item.get('source_index', '')}`): "
                f"**{item.get('reason', '')}** — {item.get('correct_text', '')}"
            )
    lines.append("")

    lines.extend([f"## Deferred Sentences (`DEFER`, {len(deferred_records)})", ""])
    if not deferred_records:
        lines.append("_(None)_")
    else:
        for sid, item in deferred_records.items():
            lines.append(f"- `{sid}`: **{item.get('reason', '')}** — {item.get('correct_text', '')}")
    lines.append("")

    lines.extend([f"## Cap-{cap} Rejections Logged ({len(cap_rejections)})", ""])
    if not cap_rejections:
        lines.append("_(None)_")
    else:
        for rej in cap_rejections:
            lines.append(
                f"- `{rej.get('sentence_id', '')}`: (`{rej.get('incorrect_phrase', '')}`, `{rej.get('correct_phrase', '')}`) "
                f"projected **{rej.get('projected_count', '')}/{rej.get('cap', cap)}**"
            )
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

    report_text = "\n".join(lines).rstrip() + "\n"
    diff_path.parent.mkdir(parents=True, exist_ok=True)
    with open(diff_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(report_text)
    with open(review_summary_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(report_text)

    batch_meta["diff_path"] = str(diff_path)
    batch_meta["review_summary_path"] = str(review_summary_path)
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "diff_path": str(diff_path),
        "review_summary_path": str(review_summary_path),
        "staged_count": len(staged_records),
        "deferred_count": len(deferred_records),
        "flagged_count": len(flagged_records),
        "cap_rejection_count": len(cap_rejections),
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
    summary_path: Path | None = None,
    lexicon_path: Path = PERSIAN_LEXICON_PATH,
    homophones_path: Path = HOMOPHONES_MAP_PATH,
    exceptions_path: Path = COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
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
    if batch_meta.get("source_mode") == CLEAN_MODE:
        raise ValueError(
            f"Batch {batch_id} is a clean_samples batch; use commit-clean-batch instead."
        )

    input_path = staging_dir / f"{batch_id}_input.json"
    staging_path = staging_dir / f"{batch_id}_staging.json"
    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    surviving_records = _load_staging_json_strict(staging_path)

    valid_correct_texts = {item["correct_text"]: item["sentence_id"] for item in batch_input}
    disallowed_fp, forbidden_subs = load_forbidden_false_positives(fp_path)
    committed_pairs, _ = load_phrase_counts(counts_path)
    focus_list = list(batch_meta.get("focus_subcategories") or [])
    focus_mode = bool(focus_list)
    if focus_mode:
        lexicon = load_lexicon(Path(lexicon_path))
        homophone_words = set(load_homophones(Path(homophones_path))["all_words"])
        exception_incs = {
            e["incorrect_phrase"] for e in load_spelling_exceptions(Path(exceptions_path))
        }
    else:
        lexicon = frozenset()
        homophone_words = set()
        exception_incs = set()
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

        if focus_mode:
            gate_failures, _gate_warnings = _focused_gate_failures(
                clean_rec,
                sentence_id=sid,
                focus_list=focus_list,
                lexicon=lexicon,
                homophone_words=homophone_words,
                exception_incs=exception_incs,
            )
            if gate_failures:
                failures.extend(f"{rec_label} ({msg})" for msg in gate_failures)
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
    source_mode = batch_meta.get("source_mode", "legacy_pool")
    pool_id = batch_meta.get("pool_id")

    pool_consumed_count = 0
    pool_remaining_clean = 0
    pool_status = None

    if source_mode == "clean_gemini_source":
        clean_state = state.setdefault(
            "clean_source_state",
            {
                "last_source_file": None,
                "last_source_index": 0,
                "consumed_clean_hashes": [],
                "source_spans": {},
            },
        )
        consumed_hashes_set = set(clean_state.get("consumed_clean_hashes", []))
        consumed_hashes_list = list(clean_state.get("consumed_clean_hashes", []))
        span_records: dict[str, list[int]] = {}
        last_file = clean_state.get("last_source_file")
        last_index = int(clean_state.get("last_source_index", 0))
        for item in batch_input:
            h = item.get("text_hash")
            if h and h not in consumed_hashes_set:
                consumed_hashes_list.append(h)
                consumed_hashes_set.add(h)
            sf = item.get("source_file")
            si = item.get("source_index")
            if isinstance(sf, str) and isinstance(si, int):
                span_records.setdefault(sf, []).append(si)
                last_file = sf
                last_index = si
        clean_state["consumed_clean_hashes"] = consumed_hashes_list
        clean_state["last_source_file"] = last_file
        clean_state["last_source_index"] = last_index
        clean_state.setdefault("source_spans", {})[batch_id] = {
            sf: {"min_index": min(idxs), "max_index": max(idxs), "count": len(idxs)}
            for sf, idxs in span_records.items()
        }
    else:
        pool_meta = state["pools"][pool_id]
        consumed_list = list(pool_meta.get("consumed_sentence_ids", []))
        consumed_set = set(consumed_list)
        for sid in batch_meta.get("allocated_sentence_ids", []):
            if sid not in consumed_set:
                consumed_list.append(sid)
                consumed_set.add(sid)

        clean_total = int(pool_meta.get("clean_count", 0))
        pool_remaining_clean = max(0, clean_total - len(consumed_list))
        pool_consumed_count = len(consumed_list)
        pool_status = POOL_STATUS_CONSUMED if len(consumed_list) >= clean_total else POOL_STATUS_LOCKED_CLEAN
        pool_meta["consumed_sentence_ids"] = consumed_list
        pool_meta["consumed_count"] = pool_consumed_count
        pool_meta["remaining_clean_count"] = pool_remaining_clean
        pool_meta["status"] = pool_status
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

    summary_output = summary_path if summary_path is not None else dataset_path.parent / DATASET_SUMMARY_PATH.name
    summary_result_path: str | None = None
    summary_error: str | None = None
    try:
        generate_dataset_summary(dataset_path=dataset_path, output_path=summary_output)
        summary_result_path = str(summary_output)
    except Exception as exc:  # non-blocking: commit already applied
        summary_error = f"{type(exc).__name__}: {exc}"
        print(
            f"WARNING: dataset_summary.json generation failed after commit ({summary_error}); "
            "committed dataset was kept. Run generate-summary manually later.",
            file=sys.stderr,
        )

    return {
        "batch_id": batch_id,
        "source_mode": source_mode,
        "pool_id": pool_id,
        "previous_dataset_count": len(current_records),
        "committed_records_count": len(validated_records),
        "new_dataset_count": len(updated_records),
        "committed_errors_count": sum(batch_pairs.values()),
        "pool_consumed_count": pool_consumed_count,
        "pool_remaining_clean_count": pool_remaining_clean,
        "pool_status": pool_status,
        "dataset_backup_path": str(dataset_backup) if dataset_backup else None,
        "counts_backup_path": str(counts_backup) if counts_backup else None,
        "summary_path": summary_result_path,
        "summary_error": summary_error,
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
            "focus_subcategories": meta.get("focus_subcategories", []),
        }
        for bid, meta in state.get("batches", {}).items()
    }
    clean_state = state.get("clean_source_state", {})
    return {
        "next_batch_number": state.get("next_batch_number", 1),
        "consumed_raw_hashes_count": len(state.get("consumed_raw_hashes", [])),
        "clean_source_state": {
            "last_source_file": clean_state.get("last_source_file"),
            "last_source_index": clean_state.get("last_source_index", 0),
            "consumed_clean_hashes_count": len(clean_state.get("consumed_clean_hashes", [])),
        },
        "committed_batches": state.get("committed_batches", []),
        "pools": pools_summary,
        "batches": batches_summary,
    }
