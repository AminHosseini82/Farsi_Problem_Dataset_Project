"""Phase 2: Gated batch slicing, subcategory priorities, cap-20 tracking, and error-injection staging."""

from __future__ import annotations

import hashlib
import json
import random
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
    COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
    DEFAULT_BATCH_SIZE,
    DEFAULT_MICROBATCH_SIZE,
    DEFERRED_ARCHIVE_PATH,
    ERROR_STYLES,
    EXPECTED_LANGUAGE,
    FINAL_DATASET_PATH,
    FOCUSED_MAX_ERRORS_WITH_HOMOPHONE,
    FOCUS_SUBCATEGORIES,
    FOCUS_SUBCATEGORY_WEIGHTS,
    FORBIDDEN_FALSE_POSITIVES_PATH,
    GEN_DECISIONS,
    HOMOPHONES_MAP_PATH,
    PAIR_REPETITION_CAP,
    PERSIAN_LEXICON_PATH,
    PHRASE_COUNTS_PATH,
    PIPELINE_STATE_PATH,
    POOL_STATUS_LOCKED_CLEAN,
    REQUIRED_ERROR_KEYS,
    REQUIRED_RECORD_KEYS,
    STAGING_DIR,
    TARGET_TIERS,
)
from scripts.candidate_generator import (
    SUB_HOMOPHONE,
    SUB_ORTHOGRAPHY,
    SUB_SPELLING,
    generate_candidates_for_sentence,
    load_homophones,
    load_lexicon,
    load_spelling_exceptions,
    orthography_skeletons_match,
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


def _assign_focus_tiers(
    items: list[dict[str, Any]],
    batch_id: str,
    ratio_common: float,
) -> list[str]:
    """Deterministically assign common_80/rare_20 per sentence near 80/20 and 12/3 per 15-sentence block."""
    n = len(items)
    tiers = ["common_80"] * n
    if n == 0:
        return tiers
    seed = int(hashlib.sha256(f"{batch_id}:focus-tiers".encode("utf-8")).hexdigest()[:16], 16)
    rng = random.Random(seed)
    block = 15
    rare_ratio = max(0.0, min(1.0, 1.0 - ratio_common))
    for start in range(0, n, block):
        block_len = min(block, n - start)
        rare_n = int(round(rare_ratio * block_len))
        idxs = list(range(block_len))
        rng.shuffle(idxs)
        for pos in sorted(idxs[:rare_n]):
            tiers[start + pos] = "rare_20"
    for item, tier in zip(items, tiers):
        item["target_tier"] = tier
    return tiers


def _tier_capability(
    text: str,
    tier: str,
    focus_list: list[str],
    lexicon: Any,
    homophones: Any,
    exceptions: Any,
) -> bool:
    res = generate_candidates_for_sentence(
        text,
        tier,
        focus_list,
        {},
        {},
        max_candidates=3,
        lexicon=lexicon,
        homophones=homophones,
        exceptions=exceptions,
    )
    return bool(res["candidates"])


def prepare_generation_batch(
    pool_id: str | None = None,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    focus_subcategories: list[str] | None = None,
    ratio_common: float = 0.80,
    source_dir: Path = CLEAN_GEMINI_SOURCE_DIR,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    staging_dir: Path = STAGING_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
    lexicon_path: Path = PERSIAN_LEXICON_PATH,
    homophones_path: Path = HOMOPHONES_MAP_PATH,
    exceptions_path: Path = COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
) -> dict[str, Any]:
    """Prepare a generation batch from Clean_Gemini_Sentenses (default) or a legacy LOCKED_CLEAN pool."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")

    focus_mode = focus_subcategories is not None
    focus_list: list[str] = []
    if focus_mode:
        if not isinstance(focus_subcategories, (list, tuple)) or len(focus_subcategories) != len(FOCUS_SUBCATEGORIES):
            raise ValueError(
                f"FOCUS_INVALID_SUBCATEGORIES: focus_subcategories must be the exact 3 labels {list(FOCUS_SUBCATEGORIES)}"
            )
        if set(focus_subcategories) != set(FOCUS_SUBCATEGORIES):
            raise ValueError(
                f"FOCUS_INVALID_SUBCATEGORIES: focus_subcategories must be the exact 3 labels {list(FOCUS_SUBCATEGORIES)}"
            )
        focus_list = list(FOCUS_SUBCATEGORIES)
        # Fail fast with exact missing path before any token spend or file write
        for ref in (lexicon_path, homophones_path):
            if not Path(ref).exists():
                raise FileNotFoundError(
                    f"Reference file not found: {Path(ref)} (focused mode requires persian_lexicon.txt and homophones_map.json)"
                )
        load_lexicon(Path(lexicon_path))
        load_homophones(Path(homophones_path))
        load_spelling_exceptions(Path(exceptions_path))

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

    tier_swaps: list[dict[str, Any]] = []
    tier_counts: dict[str, int] = {}
    if focus_mode:
        _assign_focus_tiers(batch_input, batch_id, ratio_common)
        lexicon = load_lexicon(Path(lexicon_path))
        homophones = load_homophones(Path(homophones_path))
        exceptions = load_spelling_exceptions(Path(exceptions_path))
        cap_cache: dict[tuple[str, str], bool] = {}

        def _capable(text: str, tier: str) -> bool:
            key = (text, tier)
            if key not in cap_cache:
                cap_cache[key] = _tier_capability(
                    text, tier, focus_list, lexicon, homophones, exceptions
                )
            return cap_cache[key]

        # Deterministic tier swap: a rare_20 sentence without rare capability swaps with a common sentence that has it
        for idx, item in enumerate(batch_input):
            if item.get("target_tier") != "rare_20":
                continue
            if _capable(item["correct_text"], "rare_20"):
                continue
            for j in range(idx + 1, len(batch_input)):
                other = batch_input[j]
                if other.get("target_tier") != "common_80":
                    continue
                if _capable(other["correct_text"], "rare_20"):
                    item["target_tier"], other["target_tier"] = "common_80", "rare_20"
                    tier_swaps.append(
                        {
                            "from_sentence_id": item["sentence_id"],
                            "to_sentence_id": other["sentence_id"],
                            "reason": "rare_capability_swap",
                        }
                    )
                    break
        tier_counts = {
            "common_80": sum(1 for it in batch_input if it.get("target_tier") == "common_80"),
            "rare_20": sum(1 for it in batch_input if it.get("target_tier") == "rare_20"),
        }

    priorities = {
        "batch_id": batch_id,
        "pool_id": pool_id,
        "source_mode": source_mode,
        "computed_at": datetime.now(timezone.utc).isoformat(),
        **_compute_subcategory_priorities(dataset_path),
    }
    if focus_mode:
        priorities.update(
            {
                "focus_mode": True,
                "focus_subcategories": focus_list,
                "subcategory_weight_targets": {
                    sub: FOCUS_SUBCATEGORY_WEIGHTS[sub] for sub in focus_list
                },
                "tier_ratio_common": ratio_common,
                "tier_counts": tier_counts,
                "tier_swaps": tier_swaps,
            }
        )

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
            "focus_mode": focus_mode,
            "focus_subcategories": focus_list,
            "ratio_common": ratio_common if focus_mode else None,
            "lexicon_warnings": [],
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
        "focus_mode": focus_mode,
        "focus_subcategories": focus_list,
        "ratio_common": ratio_common if focus_mode else None,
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
        "focus_mode": focus_mode,
        "focus_subcategories": focus_list,
        "tier_counts": tier_counts,
        "tier_swaps": tier_swaps,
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
    microbatch_size: int | None = None,
    include_candidates: bool = True,
    staging_dir: Path = STAGING_DIR,
    state_path: Path = PIPELINE_STATE_PATH,
    counts_path: Path = PHRASE_COUNTS_PATH,
    fp_path: Path = FORBIDDEN_FALSE_POSITIVES_PATH,
    lexicon_path: Path = PERSIAN_LEXICON_PATH,
    homophones_path: Path = HOMOPHONES_MAP_PATH,
    exceptions_path: Path = COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
) -> dict[str, Any]:
    """Return the next unprocessed sentences; focused batches add prefiltered candidates."""
    if microbatch_size is not None:
        size = microbatch_size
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
    next_slice = [dict(item) for item in unprocessed[:size]]

    top_priorities: list[dict[str, Any]] = []
    priorities_data: dict[str, Any] = {}
    if priorities_path.exists():
        priorities_data = json.loads(priorities_path.read_text(encoding="utf-8"))
        top_priorities = priorities_data.get("subcategories_ascending_priority", [])[:6]

    focus_list = list(batch_meta.get("focus_subcategories") or [])
    focus_mode = bool(focus_list)
    if focus_mode and include_candidates:
        lexicon = load_lexicon(Path(lexicon_path))
        homophones = load_homophones(Path(homophones_path))
        exceptions = load_spelling_exceptions(Path(exceptions_path))
        committed_pairs, committed_inc = load_phrase_counts(counts_path)
        pending_pairs, pending_inc = load_pending_counts(staging_dir / f"{batch_id}_pending_counts.json")
        phrase_counts_inc: Counter[str] = Counter(committed_inc)
        phrase_counts_inc.update(pending_inc)
        disallowed_fp, forbidden_subs = load_forbidden_false_positives(fp_path)
        reserved_offer: Counter[str] = Counter()

        for idx, item in enumerate(next_slice):
            tier = item.get("target_tier", "common_80")
            res = generate_candidates_for_sentence(
                item["correct_text"],
                tier,
                focus_list,
                dict(phrase_counts_inc),
                dict(reserved_offer),
                max_candidates=5,
                lexicon=lexicon,
                homophones=homophones,
                exceptions=exceptions,
            )
            candidates = res["candidates"]
            tier_fallback = False
            if not candidates and tier == "rare_20":
                res_fb = generate_candidates_for_sentence(
                    item["correct_text"],
                    "common_80",
                    focus_list,
                    dict(phrase_counts_inc),
                    dict(reserved_offer),
                    max_candidates=5,
                    lexicon=lexicon,
                    homophones=homophones,
                    exceptions=exceptions,
                )
                candidates = res_fb["candidates"]
                if candidates:
                    tier_fallback = True
                    for c in candidates:
                        c["tier_fallback"] = True

            filtered: list[dict[str, Any]] = []
            seen_inc: set[str] = set()
            for cand in candidates:
                inc = cand["incorrect_phrase"]
                cor = cand["correct_phrase"]
                if (inc, cor) in disallowed_fp:
                    continue
                if any(sub in cor for sub in forbidden_subs):
                    continue
                if inc in seen_inc:
                    continue
                seen_inc.add(inc)
                filtered.append(cand)
            for inc in seen_inc:
                reserved_offer[inc] += 1

            item["candidates"] = filtered
            if tier_fallback:
                item["tier_fallback"] = True
            if not filtered:
                item["defer_recommended"] = True
            next_slice[idx] = item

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
        "focus_mode": focus_mode,
        "focus_subcategories": focus_list,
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

    extra_rec_keys = set(record.keys()) - set(REQUIRED_RECORD_KEYS) - {"sentence_id", "decision", "style", "source"}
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
            extra_err_keys = set(err.keys()) - set(REQUIRED_ERROR_KEYS) - {"style", "source", "tier"}
            if extra_err_keys:
                failures.append(
                    f"{sentence_id}: UNEXPECTED_ERROR_KEYS: errors[{idx}] has {sorted(extra_err_keys)}"
                )
            source_val = err.get("source", record.get("source", "candidate"))
            if source_val not in {"candidate", "agent_override"}:
                failures.append(
                    f"{sentence_id}: INVALID_ERROR_SOURCE: errors[{idx}] source {source_val!r} not in ['candidate', 'agent_override']"
                )
            tier_val = err.get("tier")
            if tier_val is not None and tier_val not in TARGET_TIERS:
                failures.append(
                    f"{sentence_id}: INVALID_ERROR_TIER: errors[{idx}] tier {tier_val!r} not in {list(TARGET_TIERS)}"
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


def _focused_gate_failures(
    clean_rec: dict[str, Any],
    *,
    sentence_id: str,
    focus_list: list[str],
    lexicon: Any,
    homophone_words: set[str],
    exception_incs: set[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Apply focused-mode boundary gates and per-sentence error cap."""
    failures: list[str] = []
    warnings: list[dict[str, Any]] = []
    errors = clean_rec.get("errors") or []
    for idx, err in enumerate(errors):
        sub = err.get("error_subcategory")
        inc = str(err.get("incorrect_phrase", ""))
        cor = str(err.get("correct_phrase", ""))
        if sub not in focus_list:
            failures.append(
                f"{sentence_id}: OUT_OF_FOCUS_SUBCATEGORY: errors[{idx}] {sub!r} is not in the focused 3 subcategories"
            )
            continue
        if sub == SUB_SPELLING:
            if inc in lexicon and inc not in exception_incs:
                failures.append(
                    f"{sentence_id}: BOUNDARY_HOMOPHONE_VS_SPELLING: errors[{idx}] spelling incorrect_phrase {inc!r} exists in persian_lexicon.txt"
                )
        elif sub == SUB_HOMOPHONE:
            if inc not in homophone_words and inc not in lexicon:
                warnings.append(
                    {
                        "sentence_id": sentence_id,
                        "incorrect_phrase": inc,
                        "correct_phrase": cor,
                        "error_subcategory": sub,
                        "warning": "LEXICON_WARNING",
                        "detected_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
        elif sub == SUB_ORTHOGRAPHY:
            if not orthography_skeletons_match(inc, cor):
                failures.append(
                    f"{sentence_id}: ORTHOGRAPHY_SKELETON_MISMATCH: errors[{idx}] letter skeleton of {inc!r} differs from {cor!r}"
                )
    has_homophone = any(
        isinstance(e, dict) and e.get("error_subcategory") == SUB_HOMOPHONE for e in errors
    )
    if has_homophone and len(errors) > FOCUSED_MAX_ERRORS_WITH_HOMOPHONE:
        failures.append(
            f"{sentence_id}: FOCUSED_ERROR_CAP_EXCEEDED: homophone sentence allows 1-{FOCUSED_MAX_ERRORS_WITH_HOMOPHONE} errors, got {len(errors)}"
        )
    return failures, warnings


def _extract_rejection_code(message: str, sentence_id: str | None) -> tuple[str, str]:
    rest = message
    if sentence_id and message.startswith(f"{sentence_id}: "):
        rest = message[len(f"{sentence_id}: "):]
    if ":" in rest:
        code, detail = rest.split(":", 1)
        code = code.strip()
        if code and code.replace("_", "").isalnum() and code.upper() == code:
            return code, detail.strip()
    return "VALIDATION_ERROR", rest.strip()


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
    lexicon_path: Path = PERSIAN_LEXICON_PATH,
    homophones_path: Path = HOMOPHONES_MAP_PATH,
    exceptions_path: Path = COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
) -> dict[str, Any]:
    """Validate a Phase-2 error-injected micro-batch and checkpoint valid records into Staging/."""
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
    focus_list = list(batch_meta.get("focus_subcategories") or [])
    focus_mode = bool(focus_list)

    input_path = staging_dir / f"{batch_id}_input.json"
    staging_path = staging_dir / f"{batch_id}_staging.json"
    pending_path = staging_dir / f"{batch_id}_pending_counts.json"
    meta_path = staging_dir / f"{batch_id}_meta.json"
    flagged_path = staging_dir / f"{batch_id}_flagged_source.json"
    cap_rejections_path = staging_dir / f"{batch_id}_cap_rejections.json"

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

    batch_input = json.loads(input_path.read_text(encoding="utf-8"))
    input_map = {item["sentence_id"]: item for item in batch_input}
    existing_meta = (
        json.loads(meta_path.read_text(encoding="utf-8"))
        if meta_path.exists()
        else {
            "batch_id": batch_id,
            "pool_id": batch_meta.get("pool_id"),
            "source_mode": source_mode,
            "focus_mode": focus_mode,
            "focus_subcategories": focus_list,
            "lexicon_warnings": [],
            "sentence_records": {},
            "deferred_records": {},
            "flagged_records": {},
        }
    )
    sentence_records: dict[str, dict[str, Any]] = dict(existing_meta.get("sentence_records", {}))
    deferred_records: dict[str, dict[str, Any]] = dict(existing_meta.get("deferred_records", {}))
    flagged_records: dict[str, dict[str, Any]] = dict(existing_meta.get("flagged_records", {}))

    disallowed_fp, forbidden_subs = load_forbidden_false_positives(fp_path)
    committed_pairs, committed_inc = load_phrase_counts(counts_path)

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

    def _replacement_candidates(sid: str, inp: dict[str, Any]) -> list[dict[str, Any]]:
        if not focus_mode:
            return []
        try:
            counts_inc: Counter[str] = Counter(committed_inc)
            for (inc_phrase, _cor), cnt in running_pending.items():
                counts_inc[inc_phrase] += cnt
            res = generate_candidates_for_sentence(
                inp["correct_text"],
                inp.get("target_tier", "common_80"),
                focus_list,
                dict(counts_inc),
                {},
                max_candidates=5,
                lexicon=lexicon,
                homophones=load_homophones(Path(homophones_path)),
                exceptions=load_spelling_exceptions(Path(exceptions_path)),
            )
            return res["candidates"]
        except Exception:
            return []

    seen_in_batch: set[str] = set()
    failures: list[str] = []
    rejections: list[dict[str, Any]] = []
    cap_rejection_events: list[dict[str, Any]] = []
    staged_updates: dict[str, dict[str, Any]] = {}
    deferred_updates: dict[str, dict[str, Any]] = {}
    flagged_updates: dict[str, dict[str, Any]] = {}
    all_lexicon_warnings: list[dict[str, Any]] = []

    def _record_rejection(
        sid: str | None,
        msgs: list[str],
        *,
        inp: dict[str, Any] | None = None,
    ) -> None:
        failures.extend(msgs)
        err_rows: list[dict[str, Any]] = []
        codes: list[str] = []
        for msg in msgs:
            code, detail = _extract_rejection_code(msg, sid)
            err_rows.append({"code": code, "message": msg, "detail": detail})
            if code not in codes:
                codes.append(code)
        rejection: dict[str, Any] = {
            "sentence_id": sid,
            "codes": codes,
            "errors": err_rows,
        }
        if inp is not None:
            rejection["replacement_candidates"] = _replacement_candidates(sid or "", inp)
        rejections.append(rejection)

    for pos, entry in enumerate(microbatch_items):
        if not isinstance(entry, dict):
            msg = f"item[{pos}]: INVALID_ENTRY: entry must be a JSON object"
            _record_rejection(None, [msg])
            continue

        sid = entry.get("sentence_id")
        if not isinstance(sid, str) or sid not in input_map:
            msg = f"item[{pos}]: UNKNOWN_SENTENCE_ID: {sid!r} not in {batch_id}"
            _record_rejection(sid if isinstance(sid, str) else None, [msg])
            continue
        if sid in seen_in_batch:
            _record_rejection(sid, [f"{sid}: DUPLICATE_SENTENCE_ID_IN_MICROBATCH"])
            continue
        seen_in_batch.add(sid)

        decision = entry.get("decision", "INJECT")
        if decision not in GEN_DECISIONS:
            _record_rejection(
                sid,
                [f"{sid}: INVALID_DECISION: {decision!r} not in {sorted(GEN_DECISIONS)}"],
                inp=input_map[sid],
            )
            continue

        inp = input_map[sid]
        if decision == "DEFER":
            reason = str(entry.get("reason", "")).strip()
            if not reason:
                _record_rejection(
                    sid, [f"{sid}: MISSING_DEFER_REASON: DEFER requires non-empty reason"], inp=inp
                )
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
                _record_rejection(
                    sid,
                    [f"{sid}: MISSING_FLAG_REASON: FLAGGED_DIRTY_SOURCE requires non-empty reason"],
                    inp=inp,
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
        raw_errors = entry.get("errors") if isinstance(entry.get("errors"), list) else []
        item_failures, clean_rec, err_styles = validate_phase2_record(
            candidate,
            expected_correct_text=inp["correct_text"],
            sentence_id=sid,
            disallowed_fp=disallowed_fp,
            forbidden_subs=forbidden_subs,
        )
        gate_warnings: list[dict[str, Any]] = []
        if clean_rec is not None and focus_mode:
            gate_failures, gate_warnings = _focused_gate_failures(
                clean_rec,
                sentence_id=sid,
                focus_list=focus_list,
                lexicon=lexicon,
                homophone_words=homophone_words,
                exception_incs=exception_incs,
            )
            for gf in gate_failures:
                if gf not in item_failures:
                    item_failures.append(gf)
        if item_failures or clean_rec is None:
            _record_rejection(sid, item_failures or [f"{sid}: VALIDATION_ERROR"], inp=inp)
            continue

        # Check cap-20 across committed + active pending + earlier items in this micro-batch
        local_pairs: Counter[tuple[str, str]] = Counter()
        cap_failures: list[str] = []
        cap_failed = False
        for err in clean_rec["errors"]:
            pair = (err["incorrect_phrase"], err["correct_phrase"])
            local_pairs[pair] += 1
            projected = committed_pairs.get(pair, 0) + running_pending.get(pair, 0) + local_pairs[pair]
            if projected > cap:
                cap_failures.append(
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
            _record_rejection(sid, cap_failures, inp=inp)
            continue

        for pair, cnt in local_pairs.items():
            running_pending[pair] += cnt

        error_meta: list[dict[str, Any]] = []
        for idx, err in enumerate(clean_rec["errors"]):
            raw_err = raw_errors[idx] if idx < len(raw_errors) and isinstance(raw_errors[idx], dict) else {}
            error_meta.append(
                {
                    "tier": raw_err.get("tier", inp.get("target_tier", "common_80")),
                    "source": raw_err.get("source", entry.get("source", "candidate")),
                }
            )
        for w in gate_warnings:
            w = dict(w)
            w["sentence_id"] = sid
            all_lexicon_warnings.append(w)

        staged_updates[sid] = {
            "sentence_id": sid,
            "error_styles": err_styles,
            "record": clean_rec,
            "target_tier": inp.get("target_tier"),
            "error_meta": error_meta,
            "lexicon_warnings": gate_warnings,
        }

    if cap_rejection_events:
        existing_rejs: list[dict[str, Any]] = []
        if cap_rejections_path.exists():
            existing_rejs = json.loads(cap_rejections_path.read_text(encoding="utf-8"))
        existing_rejs.extend(cap_rejection_events)
        atomic_write_json(cap_rejections_path, existing_rejs, indent=2, trailing_newline=True)

    if failures and not focus_mode:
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
            if focus_mode:
                new_entry["target_tier"] = "common_80"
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

    merged_warnings: list[dict[str, Any]] = list(existing_meta.get("lexicon_warnings", []))
    seen_warn = {
        (w.get("sentence_id"), w.get("incorrect_phrase"), w.get("correct_phrase"), w.get("warning"))
        for w in merged_warnings
        if isinstance(w, dict)
    }
    for w in all_lexicon_warnings:
        key = (w.get("sentence_id"), w.get("incorrect_phrase"), w.get("correct_phrase"), w.get("warning"))
        if key not in seen_warn:
            seen_warn.add(key)
            merged_warnings.append(w)

    existing_meta["sentence_records"] = sentence_records
    existing_meta["deferred_records"] = deferred_records
    existing_meta["flagged_records"] = flagged_records
    existing_meta["focus_mode"] = focus_mode
    existing_meta["focus_subcategories"] = focus_list
    existing_meta["lexicon_warnings"] = merged_warnings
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
        "focus_mode": focus_mode,
        "staged_count": len(staged_list),
        "deferred_count": len(deferred_records),
        "flagged_count": len(flagged_records),
        "backfilled_count": len(backfilled_items),
        "handled_count": handled_count,
        "total_input": len(batch_input),
        "error_style_counts": dict(style_counts),
        "realistic_ratio": round(realistic_ratio, 4),
        "rejected_count": len(rejections),
        "rejected_records": rejections,
        "lexicon_warnings": all_lexicon_warnings,
        "staging_path": str(staging_path),
        "pending_counts_path": str(pending_path),
        "flagged_source_path": str(flagged_path),
        "warnings": backfill_warnings,
    }
