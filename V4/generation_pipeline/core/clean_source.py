"""Zero-token read-only ingestion from pre-cleaned Clean_Gemini_Sentenses JSON files."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import load_dataset_safe

from generation_pipeline.core.config import (
    CLEAN_GEMINI_SOURCE_DIR,
    FINAL_DATASET_PATH,
    FORBIDDEN_CORRECT_CHARS,
)
from generation_pipeline.core.state import compute_raw_hash

_NUMERIC_RE = re.compile(r"(\d+)")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TEXT_FIELD_CANDIDATES = ("text", "correct_text", "sentence")


def _file_sort_key(path: Path) -> tuple[int, str]:
    match = _NUMERIC_RE.search(path.stem)
    return (int(match.group(1)) if match else 10**9, path.name)


def list_clean_source_files(source_dir: Path = CLEAN_GEMINI_SOURCE_DIR) -> list[Path]:
    """Return all Cleaned_*.json files sorted in numeric filename order."""
    if not source_dir.exists():
        raise FileNotFoundError(f"Clean source directory not found: {source_dir}")
    files = sorted(
        (p for p in source_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json"),
        key=_file_sort_key,
    )
    if not files:
        raise FileNotFoundError(f"No JSON files found in clean source directory: {source_dir}")
    return files


def _check_mechanical_warnings(text: str) -> list[str]:
    warnings: list[str] = []
    if "\ufffd" in text:
        warnings.append("replacement_char_ufffd")
    if _CONTROL_CHAR_RE.search(text):
        warnings.append("control_character")
    for ch in FORBIDDEN_CORRECT_CHARS:
        if ch in text:
            warnings.append(f"forbidden_char_{ord(ch):04x}")
            break
    return warnings


def load_clean_source_file(file_path: Path) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """Parse one Cleaned_XXXX.json file strictly with zero AI tokens.

    Supports either a JSON array of plain strings or a JSON array of objects
    containing one of `text`, `correct_text`, or `sentence`.

    Returns: (entries, empty_count, warnings)
    """
    raw = file_path.read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"INVALID_CLEAN_SOURCE_JSON: {file_path.name} syntax error at "
            f"line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc

    if not isinstance(payload, list):
        raise ValueError(
            f"INVALID_CLEAN_SOURCE_STRUCTURE: {file_path.name} root must be a JSON array, got {type(payload).__name__}"
        )

    entries: list[dict[str, Any]] = []
    empty_count = 0
    warnings: list[dict[str, Any]] = []

    for idx, item in enumerate(payload, start=1):
        text_domain = "علمی"
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            text_val = None
            for key in _TEXT_FIELD_CANDIDATES:
                if key in item and isinstance(item[key], str):
                    text_val = item[key]
                    break
            if text_val is None:
                raise ValueError(
                    f"INVALID_CLEAN_SOURCE_RECORD: {file_path.name}[{idx}] object missing string text field "
                    f"(expected one of {_TEXT_FIELD_CANDIDATES})"
                )
            text = text_val
            if isinstance(item.get("text_domain"), str) and item["text_domain"].strip():
                text_domain = item["text_domain"].strip()
            elif isinstance(item.get("domain"), str) and item["domain"].strip():
                text_domain = item["domain"].strip()
        else:
            raise ValueError(
                f"INVALID_CLEAN_SOURCE_RECORD: {file_path.name}[{idx}] must be string or object, "
                f"got {type(item).__name__}"
            )

        if not text.strip():
            empty_count += 1
            continue

        item_warnings = _check_mechanical_warnings(text)
        if item_warnings:
            warnings.append(
                {
                    "source_file": file_path.name,
                    "source_index": idx,
                    "warnings": item_warnings,
                    "preview": text[:80],
                }
            )

        entries.append(
            {
                "source_file": file_path.name,
                "source_index": idx,
                "text_hash": compute_raw_hash(text),
                "correct_text": text,
                "text_domain": text_domain,
            }
        )

    return entries, empty_count, warnings


def collect_existing_hashes(
    dataset_path: Path = FINAL_DATASET_PATH,
    state: dict[str, Any] | None = None,
) -> set[str]:
    """Collect normalized SHA-256 hashes from final_dataset_in_V4.json and pipeline state."""
    hashes: set[str] = set()
    if dataset_path.exists():
        for rec in load_dataset_safe(dataset_path):
            if not isinstance(rec, dict):
                continue
            for field in ("correct_text", "incorrect_text"):
                val = rec.get(field)
                if isinstance(val, str) and val.strip():
                    hashes.add(compute_raw_hash(val))
    if isinstance(state, dict):
        for h in state.get("consumed_raw_hashes", []):
            if isinstance(h, str) and h:
                hashes.add(h)
        clean_state = state.get("clean_source_state", {})
        if isinstance(clean_state, dict):
            for h in clean_state.get("consumed_clean_hashes", []):
                if isinstance(h, str) and h:
                    hashes.add(h)
    return hashes


def slice_unconsumed_clean_sentences(
    count: int,
    *,
    source_dir: Path = CLEAN_GEMINI_SOURCE_DIR,
    dataset_path: Path = FINAL_DATASET_PATH,
    state: dict[str, Any] | None = None,
    exclude_hashes: set[str] | None = None,
) -> dict[str, Any]:
    """Extract up to `count` unconsumed sentences sequentially across Clean_Gemini_Sentenses files."""
    if count <= 0:
        raise ValueError(f"count must be positive, got {count}")

    files = list_clean_source_files(source_dir)
    known_hashes = collect_existing_hashes(dataset_path=dataset_path, state=state)
    if exclude_hashes:
        known_hashes.update(exclude_hashes)

    selected: list[dict[str, Any]] = []
    seen_in_scan: set[str] = set()
    duplicate_count = 0
    empty_count = 0
    warnings: list[dict[str, Any]] = []
    files_touched: list[str] = []
    remaining_unconsumed = 0

    for file_path in files:
        entries, file_empty, file_warnings = load_clean_source_file(file_path)
        empty_count += file_empty
        warnings.extend(file_warnings)
        touched = False
        for entry in entries:
            h = entry["text_hash"]
            if h in known_hashes or h in seen_in_scan:
                duplicate_count += 1
                continue
            seen_in_scan.add(h)
            if len(selected) < count:
                selected.append(entry)
                touched = True
            else:
                remaining_unconsumed += 1
        if touched:
            files_touched.append(file_path.name)

    return {
        "items": selected,
        "selected_count": len(selected),
        "requested_count": count,
        "source_exhausted": len(selected) < count,
        "remaining_unconsumed_count": remaining_unconsumed,
        "duplicate_count": duplicate_count,
        "empty_count": empty_count,
        "warning_count": len(warnings),
        "warnings": warnings[:25],
        "files_touched": files_touched,
    }
