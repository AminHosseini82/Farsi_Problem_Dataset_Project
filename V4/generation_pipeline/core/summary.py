"""Zero-token deterministic dataset summary generator (prd3.2)."""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.auditor import load_dataset_safe

from generation_pipeline.core.config import (
    CANONICAL_ERROR_CATEGORY,
    CANONICAL_SUBCATEGORIES,
    DATASET_SUMMARY_PATH,
    FINAL_DATASET_PATH,
)

UNKNOWN_LABEL = "نامشخص"


def _write_atomic(path: Path, text: str) -> None:
    """Write text to a sibling .tmp file, then atomically replace path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def generate_dataset_summary(
    dataset_path: Path = FINAL_DATASET_PATH,
    output_path: Path = DATASET_SUMMARY_PATH,
) -> dict[str, Any]:
    """Read final dataset read-only and write dataset_summary.json atomically."""
    dataset_path = Path(dataset_path)
    output_path = Path(output_path)
    records = load_dataset_safe(dataset_path)

    total_sentences = len(records)
    sentences_with_errors = 0
    error_free_sentences = 0
    total_errors = 0

    category_totals: Counter[str] = Counter()
    sub_counts: dict[str, Counter[str]] = {}
    by_language: Counter[str] = Counter()
    by_text_domain: Counter[str] = Counter()
    unrecognized: Counter[str] = Counter()

    missing_failures: Counter[str] = Counter()

    for rec in records:
        if not isinstance(rec, dict):
            rec = {}
        errors = rec.get("errors")
        if not isinstance(errors, list):
            errors = []
            missing_failures["errors"] += 1
        if errors:
            sentences_with_errors += 1
        else:
            error_free_sentences += 1

        language = rec.get("language")
        if not isinstance(language, str) or not language.strip():
            language = UNKNOWN_LABEL
            missing_failures["language"] += 1
        by_language[language] += 1

        text_domain = rec.get("text_domain")
        if not isinstance(text_domain, str) or not text_domain.strip():
            text_domain = UNKNOWN_LABEL
            missing_failures["text_domain"] += 1
        by_text_domain[text_domain] += 1

        for err in errors:
            total_errors += 1
            if not isinstance(err, dict):
                err = {}
            category = err.get("error_category")
            if not isinstance(category, str) or not category.strip():
                category = UNKNOWN_LABEL
            sub = err.get("error_subcategory")
            if not isinstance(sub, str) or not sub.strip():
                sub = UNKNOWN_LABEL

            category_totals[category] += 1
            cat_subs = sub_counts.setdefault(category, Counter())
            cat_subs[sub] += 1

            if category == CANONICAL_ERROR_CATEGORY and sub not in CANONICAL_SUBCATEGORIES:
                unrecognized[sub] += 1

    # Canonical category is always present with all 14 subcategories seeded to 0
    canonical_subs = sub_counts.setdefault(CANONICAL_ERROR_CATEGORY, Counter())
    seeded = {name: canonical_subs.get(name, 0) for name in CANONICAL_SUBCATEGORIES}
    for name, count in canonical_subs.items():
        if name not in seeded:
            seeded[name] = count

    def _sorted_map(counts: dict[str, int]) -> dict[str, int]:
        return {
            key: int(val)
            for key, val in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        }

    errors_by_category: dict[str, dict[str, Any]] = {
        CANONICAL_ERROR_CATEGORY: {
            "total_errors": int(category_totals.get(CANONICAL_ERROR_CATEGORY, 0)),
            "subcategories": _sorted_map(seeded),
        }
    }
    other_categories = sorted(
        (c for c in category_totals if c != CANONICAL_ERROR_CATEGORY),
        key=lambda c: (-category_totals[c], c),
    )
    for category in other_categories:
        errors_by_category[category] = {
            "total_errors": int(category_totals[category]),
            "subcategories": _sorted_map(dict(sub_counts.get(category, {}))),
        }

    summary: dict[str, Any] = {
        "metadata": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "source_file": dataset_path.name,
        },
        "overview": {
            "total_sentences": total_sentences,
            "sentences_with_errors": sentences_with_errors,
            "error_free_sentences": error_free_sentences,
            "total_errors": total_errors,
            "avg_errors_per_sentence": (
                round(total_errors / total_sentences, 2) if total_sentences else 0.0
            ),
        },
        "errors_by_category": errors_by_category,
        "distribution": {
            "by_language": _sorted_map(dict(by_language)),
            "by_text_domain": _sorted_map(dict(by_text_domain)),
        },
        "unrecognized_subcategories": _sorted_map(dict(unrecognized)),
    }

    for field, count in sorted(missing_failures.items()):
        if count:
            print(
                f"WARNING: {count} record(s) in {dataset_path.name} have missing or empty '{field}'; counted under '{UNKNOWN_LABEL}'.",
                file=sys.stderr,
            )

    text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    _write_atomic(output_path, text)
    return summary
