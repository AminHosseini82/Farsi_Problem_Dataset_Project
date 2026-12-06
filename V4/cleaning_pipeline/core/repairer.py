"""Micro-batch validation, staging checkpointing, and human-readable diff generation."""

from __future__ import annotations

import difflib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import atomic_write_json, load_or_init_state
from cleaning_pipeline.core.checks import (
    check_explanation_sanity,
    check_forbidden_correct_chars,
    check_strict_persian_orthography,
    reconstruct_correct_text,
    validate_record_schema,
)
from cleaning_pipeline.core.config import CLEANING_DIR, CLEANING_STATE_PATH, VALID_ACTIONS


def validate_repaired_record(record: dict[str, Any]) -> list[str]:
    """Run strict validation required for KEEP/REPAIR records before staging/commit."""
    errors_found: list[str] = []
    for issue in validate_record_schema(record):
        errors_found.append(f"{issue['code']}: {issue['detail']}")

    if errors_found:
        return errors_found

    if not record["errors"]:
        errors_found.append(
            "empty_errors_forbidden: records with 0 errors must be assigned action DROP"
        )
        return errors_found

    ok, rebuilt, msg = reconstruct_correct_text(record["incorrect_text"], record["errors"])
    if not ok:
        errors_found.append(f"reconstruction_failed: {msg}")
    elif rebuilt != record["correct_text"]:
        errors_found.append(
            "reconstruction_mismatch: rebuilding incorrect_text via errors does not equal correct_text"
        )

    for issue in check_forbidden_correct_chars(record["correct_text"], "correct_text"):
        if issue["severity"] == "high" or issue["code"] == "diacritic_or_tanween_in_correct":
            errors_found.append(f"{issue['code']}: {issue['detail']}")

    for issue in check_strict_persian_orthography(record["correct_text"], "correct_text"):
        errors_found.append(f"{issue['code']}: {issue['detail']}")

    for idx, err in enumerate(record["errors"]):
        if err["incorrect_phrase"] == err["correct_phrase"]:
            errors_found.append(
                f"noop_error_phrase: errors[{idx}] has identical incorrect_phrase and correct_phrase"
            )
        cor_phrase = err.get("correct_phrase", "")
        for issue in check_forbidden_correct_chars(cor_phrase, f"errors[{idx}].correct_phrase"):
            if issue["severity"] == "high" or issue["code"] == "diacritic_or_tanween_in_correct":
                errors_found.append(f"{issue['code']}: {issue['detail']}")
        for issue in check_strict_persian_orthography(cor_phrase, f"errors[{idx}].correct_phrase"):
            errors_found.append(f"{issue['code']}: {issue['detail']}")
        for issue in check_explanation_sanity(err, idx):
            errors_found.append(f"{issue['code']}: {issue['detail']}")

    return errors_found


def _word_diff_markdown(before: str, after: str) -> str:
    """Render a compact word-level diff with strikethrough and bold highlights."""
    if before == after:
        return "_(بدون تغییر)_"
    a_words = before.split()
    b_words = after.split()
    matcher = difflib.SequenceMatcher(a=a_words, b=b_words)
    tokens: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            tokens.extend(a_words[i1:i2])
        elif tag == "delete":
            tokens.append("~~" + " ".join(a_words[i1:i2]) + "~~")
        elif tag == "insert":
            tokens.append("**" + " ".join(b_words[j1:j2]) + "**")
        elif tag == "replace":
            tokens.append("~~" + " ".join(a_words[i1:i2]) + "~~")
            tokens.append("**" + " ".join(b_words[j1:j2]) + "**")
    return " ".join(tokens)


def generate_batch_diff_markdown(
    batch_id: str,
    input_items: list[dict[str, Any]],
    staged_items: list[dict[str, Any]],
    diff_path: Path,
) -> None:
    """Write batch_XXX_diff.md for human-in-the-loop review before commit."""
    orig_map = {item["record_id"]: item for item in input_items}
    action_counts = Counter(item["action"] for item in staged_items)

    lines: list[str] = [
        f"# Diff Report — {batch_id}",
        "",
        f"- **Total in Batch:** {len(input_items)}",
        f"- **Staged:** {len(staged_items)}",
        f"- **KEEP:** {action_counts.get('KEEP', 0)}",
        f"- **REPAIR:** {action_counts.get('REPAIR', 0)}",
        f"- **DROP:** {action_counts.get('DROP', 0)}",
        "",
    ]

    for item in staged_items:
        rec_id = item["record_id"]
        action = item["action"]
        if action == "KEEP":
            continue
        reason = item.get("reason", "")
        orig_rec = orig_map[rec_id]["record"]
        new_rec = item["record"]

        lines.append(f"## {rec_id} — `{action}`")
        if reason:
            lines.append(f"- **Reason:** {reason}")
        if action == "DROP":
            lines.append(f"- **Original `correct_text`:** {orig_rec.get('correct_text', '')}")
            lines.append("")
            continue

        lines.append(
            f"- **correct_text diff:** {_word_diff_markdown(orig_rec.get('correct_text', ''), new_rec.get('correct_text', ''))}"
        )
        lines.append(
            f"- **incorrect_text diff:** {_word_diff_markdown(orig_rec.get('incorrect_text', ''), new_rec.get('incorrect_text', ''))}"
        )
        lines.append(
            f"- **Errors:** {len(orig_rec.get('errors', []))} -> {len(new_rec.get('errors', []))}"
        )
        lines.append("")

    diff_path.parent.mkdir(parents=True, exist_ok=True)
    with open(diff_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")


def validate_and_save_cleaned_microbatch(
    batch_id: str,
    microbatch_items: list[dict[str, Any]],
    cleaning_dir: Path = CLEANING_DIR,
    state_path: Path = CLEANING_STATE_PATH,
) -> dict[str, Any]:
    """Validate a micro-batch of KEEP/REPAIR/DROP decisions and checkpoint to staging."""
    input_path = cleaning_dir / f"{batch_id}_input.json"
    if not input_path.exists():
        raise FileNotFoundError(f"Batch input file not found: {input_path}")

    input_items = json.loads(input_path.read_text(encoding="utf-8"))
    input_order = {item["record_id"]: idx for idx, item in enumerate(input_items)}

    validation_failures: list[str] = []
    validated_entries: list[dict[str, Any]] = []

    for pos, entry in enumerate(microbatch_items):
        if not isinstance(entry, dict):
            validation_failures.append(f"item[{pos}] is not an object")
            continue
        rec_id = entry.get("record_id")
        action = entry.get("action")
        reason = entry.get("reason", "")
        record = entry.get("record")

        if rec_id not in input_order:
            validation_failures.append(f"item[{pos}] unknown record_id {rec_id!r} for {batch_id}")
            continue
        if action not in VALID_ACTIONS:
            validation_failures.append(f"{rec_id}: invalid action {action!r}")
            continue
        if action == "DROP" and (not isinstance(reason, str) or not reason.strip()):
            validation_failures.append(f"{rec_id}: DROP action requires a non-empty reason")
            continue
        if action in {"KEEP", "REPAIR"}:
            rec_errs = validate_repaired_record(record)
            if rec_errs:
                for msg in rec_errs:
                    validation_failures.append(f"{rec_id}: {msg}")
                continue

        validated_entries.append(
            {
                "record_id": rec_id,
                "action": action,
                "reason": reason.strip() if isinstance(reason, str) else "",
                "record": record,
            }
        )

    if validation_failures:
        raise ValueError("Micro-batch validation failed:\n- " + "\n- ".join(validation_failures))

    staging_path = cleaning_dir / f"{batch_id}_staging.json"
    existing_map: dict[str, dict[str, Any]] = {}
    if staging_path.exists():
        for existing in json.loads(staging_path.read_text(encoding="utf-8")):
            existing_map[existing["record_id"]] = existing

    for entry in validated_entries:
        existing_map[entry["record_id"]] = entry

    merged_staged = sorted(existing_map.values(), key=lambda e: input_order[e["record_id"]])
    atomic_write_json(staging_path, merged_staged, indent=2, trailing_newline=True)

    diff_path = cleaning_dir / f"{batch_id}_diff.md"
    generate_batch_diff_markdown(batch_id, input_items, merged_staged, diff_path)

    action_counts = Counter(item["action"] for item in merged_staged)
    state = load_or_init_state(state_path)
    batch_meta = state.setdefault("batches", {}).setdefault(batch_id, {"batch_id": batch_id})
    batch_meta["status"] = "staged" if len(merged_staged) == len(input_items) else "partial"
    batch_meta["staged_count"] = len(merged_staged)
    batch_meta["total_count"] = len(input_items)
    batch_meta["action_counts"] = dict(action_counts)
    batch_meta["staging_path"] = str(staging_path)
    batch_meta["diff_path"] = str(diff_path)
    batch_meta["updated_at"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(state_path, state, indent=2, trailing_newline=True)

    return {
        "batch_id": batch_id,
        "staged_count": len(merged_staged),
        "total_count": len(input_items),
        "status": batch_meta["status"],
        "action_counts": dict(action_counts),
        "staging_path": str(staging_path),
        "diff_path": str(diff_path),
    }
