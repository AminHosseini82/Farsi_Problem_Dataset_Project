"""Phase 1: Deterministic raw extraction, academic cleansing validation, top-up, diffing, and lock gate."""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import atomic_write_json, load_dataset_safe
from cleaning_pipeline.core.checks import (
    check_boilerplate_and_sentence,
    check_forbidden_correct_chars,
    check_strict_persian_orthography,
    normalize_key,
)
from cleaning_pipeline.core.repairer import _word_diff_markdown

from generation_pipeline.core.config import (
    BOILERPLATE_MARKERS,
    CLEANED_POOL_DIR,
    CLEAN_ACTIONS,
    DEFAULT_POOL_SIZE,
    DEFAULT_REVIEW_SAMPLE_SIZE,
    FINAL_DATASET_PATH,
    PIPELINE_STATE_PATH,
    POOL_STATUS_CONSUMED,
    POOL_STATUS_IN_PROGRESS,
    POOL_STATUS_LOCKED_CLEAN,
    POOL_STATUS_READY_FOR_REVIEW,
    RAW_DATASET_DIR,
)

_WHITESPACE_RE = re.compile(r"\s+")
_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")


def normalize_raw_text(text: str) -> str:
    """Normalize Arabic Yeh/Kaf to Persian and collapse redundant whitespace."""
    normalized = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9")
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def compute_raw_hash(text: str) -> str:
    """Return a deterministic SHA-256 hash using folded Persian comparison key."""
    return hashlib.sha256(normalize_key(text).encode("utf-8")).hexdigest()


def load_or_init_pipeline_state(state_path: Path = PIPELINE_STATE_PATH) -> dict[str, Any]:
    """Load pipeline_state.json or return an initialized structure."""
    if state_path.exists():
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("next_pool_number", 1)
            data.setdefault("next_batch_number", 1)
            data.setdefault("consumed_raw_hashes", [])
            data.setdefault("pools", {})
            data.setdefault("batches", {})
            data.setdefault("committed_batches", [])
            return data
    return {
        "next_pool_number": 1,
        "next_batch_number": 1,
        "consumed_raw_hashes": [],
        "pools": {},
        "batches": {},
        "committed_batches": [],
    }


def _collect_dataset_keys_and_hashes(dataset_path: Path) -> tuple[set[str], set[str]]:
    """Collect normalized keys and raw hashes of all sentences already in final_dataset_in_V4.json."""
    keys: set[str] = set()
    hashes: set[str] = set()
    if not dataset_path.exists():
        return keys, hashes
    for rec in load_dataset_safe(dataset_path):
        if not isinstance(rec, dict):
            continue
        for field in ("correct_text", "incorrect_text"):
            val = rec.get(field)
            if isinstance(val, str) and val.strip():
                k = normalize_key(val)
                keys.add(k)
                hashes.add(hashlib.sha256(k.encode("utf-8")).hexdigest())
    return keys, hashes


def _is_valid_raw_candidate(text: str) -> bool:
    """Pre-filter obvious boilerplate, non-Persian lines, and non-sentence fragments."""
    stripped = text.strip()
    if len(stripped) < 25 or len(stripped) > 600:
        return False
    if len(stripped.split()) < 4:
        return False
    if "|" in stripped or "•" in stripped:
        return False
    if any(marker in stripped for marker in BOILERPLATE_MARKERS):
        return False
    persian_count = len(_PERSIAN_CHAR_RE.findall(stripped))
    if persian_count < 10:
        return False
    latin_count = len(_LATIN_CHAR_RE.findall(stripped))
    if latin_count > max(12, int(0.30 * len(stripped))):
        return False
    return True


def _iter_raw_candidates(raw_dir: Path) -> list[dict[str, Any]]:
    """Deterministically load raw candidate sentences across Raw_Dataset JSON files."""
    if not raw_dir.exists():
        return []
    candidates: list[dict[str, Any]] = []
    for json_file in sorted(raw_dir.glob("*.json")):
        payload = json.loads(json_file.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            continue
        for art_idx, entry in enumerate(payload):
            if isinstance(entry, str):
                candidates.append(
                    {
                        "source_file": json_file.name,
                        "article_id": str(art_idx),
                        "article_title": "",
                        "text": entry,
                    }
                )
            elif isinstance(entry, dict):
                article_id = str(entry.get("id", art_idx))
                article_title = str(entry.get("title", ""))
                sentences = entry.get("sentences")
                if isinstance(sentences, list):
                    for sent in sentences:
                        if isinstance(sent, str):
                            candidates.append(
                                {
                                    "source_file": json_file.name,
                                    "article_id": article_id,
                                    "article_title": article_title,
                                    "text": sent,
                                }
                            )
                else:
                    for key in ("text", "sentence", "correct_text"):
                        if isinstance(entry.get(key), str):
                            candidates.append(
                                {
                                    "source_file": json_file.name,
                                    "article_id": article_id,
                                    "article_title": article_title,
                                    "text": entry[key],
                                }
                            )
                            break
    return candidates


def _extract_unseen_candidates(
    *,
    needed: int,
    pool_id: str,
    start_seq: int,
    raw_dir: Path,
    dataset_path: Path,
    seen_hashes: set[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Scan Raw_Dataset deterministically and return up to `needed` deduplicated candidates."""
    _, dataset_hashes = _collect_dataset_keys_and_hashes(dataset_path)
    blocked_hashes = set(seen_hashes) | dataset_hashes

    stats = {
        "scanned": 0,
        "filtered_non_sentence": 0,
        "dedup_skipped": 0,
    }
    extracted: list[dict[str, Any]] = []
    seq = start_seq
    pool_prefix = pool_id.replace("pool_", "P")

    for cand in _iter_raw_candidates(raw_dir):
        if len(extracted) >= needed:
            break
        stats["scanned"] += 1
        norm_text = normalize_raw_text(cand["text"])
        if not _is_valid_raw_candidate(norm_text):
            stats["filtered_non_sentence"] += 1
            continue
        r_hash = compute_raw_hash(norm_text)
        if r_hash in blocked_hashes:
            stats["dedup_skipped"] += 1
            continue
        blocked_hashes.add(r_hash)
        extracted.append(
            {
                "sentence_id": f"{pool_prefix}-S{seq:04d}",
                "pool_id": pool_id,
                "source_file": cand["source_file"],
                "article_id": cand["article_id"],
                "article_title": cand["article_title"],
                "raw_text": norm_text,
                "raw_hash": r_hash,
            }
        )
        seq += 1
    return extracted, stats


def _find_unconsumed_pools(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Return pool metadata dicts that still have unfinished or unconsumed sentences."""
    active: list[dict[str, Any]] = []
    for pool_id, meta in sorted(state.get("pools", {}).items()):
        status = meta.get("status", "")
        if status == POOL_STATUS_CONSUMED:
            continue
        clean_count = int(meta.get("clean_count", 0))
        consumed_count = len(meta.get("consumed_sentence_ids", []))
        if status in {POOL_STATUS_IN_PROGRESS, POOL_STATUS_READY_FOR_REVIEW} or (
            status == POOL_STATUS_LOCKED_CLEAN and consumed_count < clean_count
        ):
            active.append(
                {
                    "pool_id": pool_id,
                    "status": status,
                    "clean_count": clean_count,
                    "consumed_count": consumed_count,
                    "remaining_clean": max(0, clean_count - consumed_count),
                }
            )
    return active


def extract_raw_pool(
    *,
    pool_size: int = DEFAULT_POOL_SIZE,
    force: bool = False,
    raw_dir: Path = RAW_DATASET_DIR,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Extract `pool_size` unseen raw candidates into Cleaned_Pool/pool_XXX_raw_input.json."""
    if pool_size <= 0:
        raise ValueError(f"pool_size must be positive, got {pool_size}")

    state = load_or_init_pipeline_state(state_path)
    unconsumed = _find_unconsumed_pools(state)
    if unconsumed and not force:
        details = ", ".join(
            f"{p['pool_id']} (status={p['status']}, remaining_clean={p['remaining_clean']})"
            for p in unconsumed
        )
        raise RuntimeError(
            f"Unconsumed/incomplete clean pool already exists: {details}. "
            "Finish consuming existing pool or pass --force to confirm extracting a new pool."
        )

    pool_num = int(state.get("next_pool_number", 1))
    pool_id = f"pool_{pool_num:03d}"
    seen_hashes = set(state.get("consumed_raw_hashes", []))

    extracted, stats = _extract_unseen_candidates(
        needed=pool_size,
        pool_id=pool_id,
        start_seq=1,
        raw_dir=raw_dir,
        dataset_path=dataset_path,
        seen_hashes=seen_hashes,
    )
    if not extracted:
        raise ValueError(f"No unseen valid candidate sentences remain in {raw_dir}")

    cleaned_pool_dir.mkdir(parents=True, exist_ok=True)
    raw_input_path = cleaned_pool_dir / f"{pool_id}_raw_input.json"
    clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
    drop_archive_path = cleaned_pool_dir / f"{pool_id}_drops.json"
    diff_path = cleaned_pool_dir / f"{pool_id}_cleansing_diff.md"

    atomic_write_json(raw_input_path, extracted, indent=2, trailing_newline=True)
    if not clean_path.exists():
        atomic_write_json(clean_path, [], indent=2, trailing_newline=True)
    if not drop_archive_path.exists():
        atomic_write_json(drop_archive_path, [], indent=2, trailing_newline=True)

    low_source_warning = len(extracted) < pool_size
    warnings: list[str] = []
    if low_source_warning:
        warnings.append(
            f"LOW_SOURCE_WARNING: Requested {pool_size} sentences, but only {len(extracted)} unseen valid "
            f"candidates remained in {raw_dir}."
        )

    all_hashes = list(state.get("consumed_raw_hashes", []))
    all_hashes.extend(item["raw_hash"] for item in extracted)
    state["consumed_raw_hashes"] = all_hashes
    state["next_pool_number"] = pool_num + 1
    state.setdefault("pools", {})[pool_id] = {
        "pool_id": pool_id,
        "status": POOL_STATUS_IN_PROGRESS,
        "target_pool_size": pool_size,
        "extracted_count": len(extracted),
        "clean_count": 0,
        "drop_count": 0,
        "next_sentence_seq": len(extracted) + 1,
        "source_exhausted": low_source_warning,
        "consumed_sentence_ids": [],
        "raw_input_path": str(raw_input_path),
        "clean_path": str(clean_path),
        "drop_archive_path": str(drop_archive_path),
        "diff_path": str(diff_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "pool_id": pool_id,
        "status": POOL_STATUS_IN_PROGRESS,
        "target_pool_size": pool_size,
        "extracted_count": len(extracted),
        "raw_input_path": str(raw_input_path),
        "stats": stats,
        "low_source_warning": low_source_warning,
        "warnings": warnings,
    }


def get_unprocessed_raw_candidates(
    pool_id: str,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
) -> list[dict[str, Any]]:
    """Return unprocessed raw candidates in deterministic order for session resumption."""
    raw_path = cleaned_pool_dir / f"{pool_id}_raw_input.json"
    clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
    drop_path = cleaned_pool_dir / f"{pool_id}_drops.json"
    if not raw_path.exists():
        raise FileNotFoundError(f"Raw pool file not found: {raw_path}")

    raw_items = json.loads(raw_path.read_text(encoding="utf-8"))
    clean_ids = {
        item["sentence_id"]
        for item in (json.loads(clean_path.read_text(encoding="utf-8")) if clean_path.exists() else [])
    }
    drop_ids = {
        item["sentence_id"]
        for item in (json.loads(drop_path.read_text(encoding="utf-8")) if drop_path.exists() else [])
    }
    done_ids = clean_ids | drop_ids
    return [item for item in raw_items if item["sentence_id"] not in done_ids]


def topup_pool(
    pool_id: str,
    *,
    raw_dir: Path = RAW_DATASET_DIR,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Extract replacement raw candidates for DROP deficit up to pool's target_pool_size."""
    state = load_or_init_pipeline_state(state_path)
    pool_meta = state.get("pools", {}).get(pool_id)
    if not pool_meta:
        raise KeyError(f"Unknown pool_id {pool_id!r} in {state_path}")
    if pool_meta.get("status") in {POOL_STATUS_LOCKED_CLEAN, POOL_STATUS_CONSUMED}:
        raise RuntimeError(f"Cannot top up {pool_id}: status is {pool_meta.get('status')}")

    raw_path = cleaned_pool_dir / f"{pool_id}_raw_input.json"
    clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
    drop_path = cleaned_pool_dir / f"{pool_id}_drops.json"

    raw_items = json.loads(raw_path.read_text(encoding="utf-8"))
    clean_items = json.loads(clean_path.read_text(encoding="utf-8")) if clean_path.exists() else []
    drop_items = json.loads(drop_path.read_text(encoding="utf-8")) if drop_path.exists() else []

    done_ids = {x["sentence_id"] for x in clean_items} | {x["sentence_id"] for x in drop_items}
    unprocessed_count = sum(1 for item in raw_items if item["sentence_id"] not in done_ids)
    target_size = int(pool_meta.get("target_pool_size", DEFAULT_POOL_SIZE))
    deficit = max(0, target_size - len(clean_items) - unprocessed_count)

    if deficit == 0:
        return {
            "pool_id": pool_id,
            "target_pool_size": target_size,
            "clean_count": len(clean_items),
            "unprocessed_count": unprocessed_count,
            "deficit_needed": 0,
            "added_count": 0,
            "low_source_warning": False,
            "warnings": [],
        }

    seen_hashes = set(state.get("consumed_raw_hashes", []))
    start_seq = int(pool_meta.get("next_sentence_seq", len(raw_items) + 1))
    extracted, stats = _extract_unseen_candidates(
        needed=deficit,
        pool_id=pool_id,
        start_seq=start_seq,
        raw_dir=raw_dir,
        dataset_path=dataset_path,
        seen_hashes=seen_hashes,
    )

    low_source_warning = len(extracted) < deficit
    warnings: list[str] = []
    if low_source_warning:
        warnings.append(
            f"LOW_SOURCE_WARNING: Deficit was {deficit}, but only {len(extracted)} unseen valid "
            f"candidates remained in {raw_dir}."
        )

    if extracted:
        raw_items.extend(extracted)
        atomic_write_json(raw_path, raw_items, indent=2, trailing_newline=True)
        all_hashes = list(state.get("consumed_raw_hashes", []))
        all_hashes.extend(item["raw_hash"] for item in extracted)
        state["consumed_raw_hashes"] = all_hashes

    pool_meta["extracted_count"] = len(raw_items)
    pool_meta["next_sentence_seq"] = start_seq + len(extracted)
    pool_meta["source_exhausted"] = bool(pool_meta.get("source_exhausted") or low_source_warning)
    pool_meta["status"] = POOL_STATUS_IN_PROGRESS
    pool_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "pool_id": pool_id,
        "target_pool_size": target_size,
        "clean_count": len(clean_items),
        "unprocessed_count": unprocessed_count,
        "deficit_needed": deficit,
        "added_count": len(extracted),
        "new_total_extracted": len(raw_items),
        "stats": stats,
        "low_source_warning": low_source_warning,
        "warnings": warnings,
    }


def _validate_phase1_clean_text(
    clean_text: str,
    *,
    sentence_id: str,
    dataset_keys: set[str],
    seen_pool_keys: dict[str, str],
) -> list[str]:
    """Run strict Phase-1 research-paper orthography and deduplication checks on clean_text."""
    errors: list[str] = []
    if not isinstance(clean_text, str) or not clean_text.strip():
        return [f"{sentence_id}: EMPTY_CLEAN_TEXT: clean_text must be a non-empty string"]

    if clean_text != clean_text.strip() or "  " in clean_text:
        errors.append(f"{sentence_id}: WHITESPACE_VIOLATION: leading/trailing or repeated spaces in clean_text")

    for issue in check_forbidden_correct_chars(clean_text, "clean_text"):
        if issue["severity"] == "high" or issue["code"] == "diacritic_or_tanween_in_correct":
            errors.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")

    for issue in check_strict_persian_orthography(clean_text, "clean_text"):
        errors.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")

    for issue in check_boilerplate_and_sentence({"correct_text": clean_text}):
        errors.append(f"{sentence_id}: {issue['code'].upper()}: {issue['detail']}")

    norm_k = normalize_key(clean_text)
    if norm_k in dataset_keys:
        errors.append(f"{sentence_id}: DUPLICATE_IN_FINAL_DATASET: clean_text already exists in final_dataset_in_V4.json")
    elif norm_k in seen_pool_keys and seen_pool_keys[norm_k] != sentence_id:
        errors.append(
            f"{sentence_id}: DUPLICATE_IN_CLEANED_POOL: clean_text duplicates {seen_pool_keys[norm_k]}"
        )
    return errors


def validate_clean_microbatch(
    pool_id: str,
    microbatch_items: list[dict[str, Any]],
    *,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Validate a Phase-1 KEEP/EDITED/DROP micro-batch and checkpoint into Cleaned_Pool."""
    if not isinstance(microbatch_items, list) or not microbatch_items:
        raise ValueError("microbatch_items must be a non-empty JSON list")

    state = load_or_init_pipeline_state(state_path)
    pool_meta = state.get("pools", {}).get(pool_id)
    if not pool_meta:
        raise KeyError(f"Unknown pool_id {pool_id!r} in {state_path}")
    if pool_meta.get("status") in {POOL_STATUS_LOCKED_CLEAN, POOL_STATUS_CONSUMED}:
        raise RuntimeError(f"Cannot modify locked/consumed pool {pool_id}")

    raw_path = cleaned_pool_dir / f"{pool_id}_raw_input.json"
    clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
    drop_path = cleaned_pool_dir / f"{pool_id}_drops.json"
    raw_items = json.loads(raw_path.read_text(encoding="utf-8"))
    raw_map = {item["sentence_id"]: item for item in raw_items}
    raw_order = {item["sentence_id"]: idx for idx, item in enumerate(raw_items)}

    existing_clean = json.loads(clean_path.read_text(encoding="utf-8")) if clean_path.exists() else []
    existing_drops = json.loads(drop_path.read_text(encoding="utf-8")) if drop_path.exists() else []

    dataset_keys, _ = _collect_dataset_keys_and_hashes(dataset_path)
    seen_pool_keys: dict[str, str] = {
        normalize_key(rec["clean_text"]): rec["sentence_id"] for rec in existing_clean
    }

    batch_seen_ids: set[str] = set()
    failures: list[str] = []
    accepted_clean: list[dict[str, Any]] = []
    accepted_drops: list[dict[str, Any]] = []

    for pos, entry in enumerate(microbatch_items):
        if not isinstance(entry, dict):
            failures.append(f"item[{pos}]: INVALID_ENTRY: entry must be a JSON object")
            continue
        sid = entry.get("sentence_id")
        if sid not in raw_map:
            failures.append(f"item[{pos}]: UNKNOWN_SENTENCE_ID: {sid!r} not in {pool_id}")
            continue
        if sid in batch_seen_ids:
            failures.append(f"{sid}: DUPLICATE_SENTENCE_ID_IN_MICROBATCH")
            continue
        batch_seen_ids.add(sid)

        action = entry.get("action")
        if action not in CLEAN_ACTIONS:
            failures.append(f"{sid}: INVALID_ACTION: {action!r} not in {sorted(CLEAN_ACTIONS)}")
            continue

        reason = entry.get("reason", "")
        if not isinstance(reason, str):
            reason = ""
        reason = reason.strip()
        raw_entry = raw_map[sid]

        if action == "DROP":
            if not reason:
                failures.append(f"{sid}: MISSING_DROP_REASON: DROP requires non-empty reason")
                continue
            accepted_drops.append(
                {
                    "sentence_id": sid,
                    "pool_id": pool_id,
                    "action": "DROP",
                    "raw_text": raw_entry["raw_text"],
                    "raw_hash": raw_entry["raw_hash"],
                    "reason": reason,
                    "article_id": raw_entry.get("article_id", ""),
                    "article_title": raw_entry.get("article_title", ""),
                    "source_file": raw_entry.get("source_file", ""),
                }
            )
            continue

        if action == "EDITED" and not reason:
            failures.append(f"{sid}: MISSING_EDIT_REASON: EDITED requires non-empty reason")
            continue

        clean_text = entry.get("clean_text")
        if action == "KEEP" and clean_text is None:
            clean_text = raw_entry["raw_text"]

        item_failures = _validate_phase1_clean_text(
            clean_text,
            sentence_id=sid,
            dataset_keys=dataset_keys,
            seen_pool_keys=seen_pool_keys,
        )
        if item_failures:
            failures.extend(item_failures)
            continue

        if action == "KEEP" and normalize_key(clean_text) != normalize_key(raw_entry["raw_text"]):
            failures.append(
                f"{sid}: KEEP_TEXT_MODIFIED: clean_text differs from raw_text; use action='EDITED' with reason"
            )
            continue

        text_domain = entry.get("text_domain") or "علمی"
        if not isinstance(text_domain, str) or not text_domain.strip():
            text_domain = "علمی"

        norm_clean_k = normalize_key(clean_text)
        seen_pool_keys[norm_clean_k] = sid
        accepted_clean.append(
            {
                "sentence_id": sid,
                "pool_id": pool_id,
                "action": action,
                "raw_text": raw_entry["raw_text"],
                "clean_text": clean_text,
                "raw_hash": raw_entry["raw_hash"],
                "clean_hash": hashlib.sha256(norm_clean_k.encode("utf-8")).hexdigest(),
                "text_domain": text_domain.strip(),
                "reason": reason,
                "article_id": raw_entry.get("article_id", ""),
                "article_title": raw_entry.get("article_title", ""),
                "source_file": raw_entry.get("source_file", ""),
            }
        )

    if failures:
        raise ValueError("Phase-1 micro-batch validation failed:\n- " + "\n- ".join(failures))

    clean_map = {rec["sentence_id"]: rec for rec in existing_clean}
    drop_map = {rec["sentence_id"]: rec for rec in existing_drops}
    for rec in accepted_clean:
        drop_map.pop(rec["sentence_id"], None)
        clean_map[rec["sentence_id"]] = rec
    for rec in accepted_drops:
        clean_map.pop(rec["sentence_id"], None)
        drop_map[rec["sentence_id"]] = rec

    merged_clean = sorted(clean_map.values(), key=lambda x: raw_order[x["sentence_id"]])
    merged_drops = sorted(drop_map.values(), key=lambda x: raw_order[x["sentence_id"]])

    atomic_write_json(clean_path, merged_clean, indent=2, trailing_newline=True)
    atomic_write_json(drop_path, merged_drops, indent=2, trailing_newline=True)

    target_size = int(pool_meta.get("target_pool_size", DEFAULT_POOL_SIZE))
    done_ids = set(clean_map) | set(drop_map)
    unprocessed_remaining = sum(1 for item in raw_items if item["sentence_id"] not in done_ids)
    deficit = max(0, target_size - len(merged_clean))
    new_status = POOL_STATUS_READY_FOR_REVIEW if len(merged_clean) >= target_size else POOL_STATUS_IN_PROGRESS

    pool_meta["clean_count"] = len(merged_clean)
    pool_meta["drop_count"] = len(merged_drops)
    pool_meta["status"] = new_status
    pool_meta["last_processed_sentence_id"] = microbatch_items[-1]["sentence_id"]
    pool_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "pool_id": pool_id,
        "status": new_status,
        "batch_accepted_clean": len(accepted_clean),
        "batch_accepted_drops": len(accepted_drops),
        "total_clean_count": len(merged_clean),
        "total_drop_count": len(merged_drops),
        "target_pool_size": target_size,
        "deficit": deficit,
        "unprocessed_raw_remaining": unprocessed_remaining,
        "clean_path": str(clean_path),
        "drop_archive_path": str(drop_path),
    }


def generate_pool_diff(
    pool_id: str,
    *,
    seed: int = 42,
    sample_size: int = DEFAULT_REVIEW_SAMPLE_SIZE,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Generate pool_XXX_cleansing_diff.md with summary stats, EDITED/DROP entries, and 50-sample."""
    state = load_or_init_pipeline_state(state_path)
    pool_meta = state.get("pools", {}).get(pool_id)
    if not pool_meta:
        raise KeyError(f"Unknown pool_id {pool_id!r} in {state_path}")

    raw_path = cleaned_pool_dir / f"{pool_id}_raw_input.json"
    clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
    drop_path = cleaned_pool_dir / f"{pool_id}_drops.json"
    diff_path = cleaned_pool_dir / f"{pool_id}_cleansing_diff.md"

    raw_items = json.loads(raw_path.read_text(encoding="utf-8"))
    clean_items = json.loads(clean_path.read_text(encoding="utf-8")) if clean_path.exists() else []
    drop_items = json.loads(drop_path.read_text(encoding="utf-8")) if drop_path.exists() else []

    action_counts = Counter(item["action"] for item in clean_items)
    edited_items = [item for item in clean_items if item["action"] == "EDITED"]
    keep_count = action_counts.get("KEEP", 0)
    edited_count = len(edited_items)
    drop_count = len(drop_items)
    processed_total = len(clean_items) + drop_count
    yield_pct = (len(clean_items) / processed_total * 100.0) if processed_total else 0.0

    rng = random.Random(seed)
    actual_sample_n = min(sample_size, len(clean_items))
    sampled_clean = rng.sample(clean_items, actual_sample_n) if actual_sample_n else []

    lines: list[str] = [
        f"# Phase-1 Academic Cleansing Review — {pool_id}",
        "",
        "## Summary Statistics",
        f"- **Pool Status:** `{pool_meta.get('status')}`",
        f"- **Target Clean Size:** {pool_meta.get('target_pool_size', DEFAULT_POOL_SIZE)}",
        f"- **Raw Extracted Total:** {len(raw_items)}",
        f"- **Processed Total:** {processed_total}",
        f"- **Valid Clean Total:** {len(clean_items)} (`KEEP`: {keep_count}, `EDITED`: {edited_count})",
        f"- **Dropped Total:** {drop_count}",
        f"- **Clean Yield:** {yield_pct:.1f}%",
        "",
        f"## All EDITED Sentences ({edited_count})",
        "",
    ]

    if not edited_items:
        lines.append("_(No EDITED entries)_")
        lines.append("")
    for item in edited_items:
        lines.extend(
            [
                f"### {item['sentence_id']} (`EDITED`)",
                f"- **Reason:** {item.get('reason', '')}",
                f"- **Domain:** `{item.get('text_domain', 'علمی')}`",
                f"- **Diff:** {_word_diff_markdown(item['raw_text'], item['clean_text'])}",
                f"- **Raw:** {item['raw_text']}",
                f"- **Clean:** {item['clean_text']}",
                "",
            ]
        )

    lines.extend([f"## All DROP Sentences ({drop_count})", ""])
    if not drop_items:
        lines.append("_(No DROP entries)_")
        lines.append("")
    for item in drop_items:
        lines.extend(
            [
                f"- **{item['sentence_id']}** — **Reason:** {item.get('reason', '')}",
                f"  - Raw: {item['raw_text']}",
            ]
        )
    lines.append("")

    lines.extend([f"## Random Clean Sample ({actual_sample_n} sentences, seed={seed})", ""])
    if not sampled_clean:
        lines.append("_(No clean sentences yet)_")
    for idx, item in enumerate(sampled_clean, start=1):
        lines.append(
            f"{idx}. **{item['sentence_id']}** (`{item['action']}`, `{item.get('text_domain', 'علمی')}`): "
            f"{item['clean_text']}"
        )

    diff_path.parent.mkdir(parents=True, exist_ok=True)
    with open(diff_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")

    pool_meta["diff_path"] = str(diff_path)
    pool_meta["review_sample_count"] = actual_sample_n
    if len(clean_items) >= int(pool_meta.get("target_pool_size", DEFAULT_POOL_SIZE)):
        pool_meta["status"] = POOL_STATUS_READY_FOR_REVIEW
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "pool_id": pool_id,
        "status": pool_meta["status"],
        "diff_path": str(diff_path),
        "clean_count": len(clean_items),
        "edited_count": edited_count,
        "drop_count": drop_count,
        "sample_count": actual_sample_n,
    }


def lock_pool(
    pool_id: str,
    *,
    user_approved: bool = False,
    allow_partial_exhausted: bool = False,
    raw_dir: Path = RAW_DATASET_DIR,
    cleaned_pool_dir: Path = CLEANED_POOL_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state_path: Path = PIPELINE_STATE_PATH,
) -> dict[str, Any]:
    """Transition a validated pool from READY_FOR_REVIEW/partial to LOCKED_CLEAN."""
    if not user_approved:
        raise PermissionError(
            "LOCK GATE ABORTED: locking Cleaned_Pool requires explicit human approval (--approve)."
        )

    state = load_or_init_pipeline_state(state_path)
    pool_meta = state.get("pools", {}).get(pool_id)
    if not pool_meta:
        raise KeyError(f"Unknown pool_id {pool_id!r} in {state_path}")
    if pool_meta.get("status") == POOL_STATUS_LOCKED_CLEAN:
        return {
            "pool_id": pool_id,
            "status": POOL_STATUS_LOCKED_CLEAN,
            "clean_count": int(pool_meta.get("clean_count", 0)),
            "already_locked": True,
        }

    clean_path = cleaned_pool_dir / f"{pool_id}_clean.json"
    clean_items = json.loads(clean_path.read_text(encoding="utf-8")) if clean_path.exists() else []
    target_size = int(pool_meta.get("target_pool_size", DEFAULT_POOL_SIZE))

    if len(clean_items) == 0:
        raise ValueError(f"Cannot lock {pool_id}: 0 validated clean sentences present.")

    if len(clean_items) < target_size:
        if not allow_partial_exhausted:
            raise ValueError(
                f"Cannot lock {pool_id}: has {len(clean_items)}/{target_size} clean sentences. "
                "Run topup-pool and validate-clean-microbatch to reach 500, or pass "
                "--allow-partial-exhausted if Raw_Dataset is empty."
            )
        seen_hashes = set(state.get("consumed_raw_hashes", []))
        remaining_extra, _ = _extract_unseen_candidates(
            needed=1,
            pool_id=pool_id,
            start_seq=int(pool_meta.get("next_sentence_seq", 1)),
            raw_dir=raw_dir,
            dataset_path=dataset_path,
            seen_hashes=seen_hashes,
        )
        if remaining_extra:
            raise ValueError(
                f"Cannot lock partial {pool_id} with --allow-partial-exhausted: unseen candidates still "
                f"exist in {raw_dir}. Run topup-pool first."
            )

    pool_meta["status"] = POOL_STATUS_LOCKED_CLEAN
    pool_meta["clean_count"] = len(clean_items)
    pool_meta["locked_at"] = datetime.now(timezone.utc).isoformat()
    pool_meta.setdefault("consumed_sentence_ids", [])
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "pool_id": pool_id,
        "status": POOL_STATUS_LOCKED_CLEAN,
        "clean_count": len(clean_items),
        "target_pool_size": target_size,
        "clean_path": str(clean_path),
    }
