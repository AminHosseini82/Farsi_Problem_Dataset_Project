"""Unit tests for the zero-token dataset summary generator (prd3.2)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY, CANONICAL_SUBCATEGORIES
from generation_pipeline.core.summary import generate_dataset_summary


def _error(sub: str, category: str = CANONICAL_ERROR_CATEGORY) -> dict:
    return {
        "incorrect_phrase": "غلط",
        "correct_phrase": "درست",
        "error_category": category,
        "error_subcategory": sub,
        "explanation": "توضیح نمونه.",
    }


def _sample_records() -> list[dict]:
    return [
        {
            "incorrect_text": "متن یک",
            "correct_text": "متن یک درست",
            "errors": [
                _error("غلط املایی متداول"),
                _error("غلط املایی متداول"),
                _error("خطای همزهٔ میانی"),
                _error("زیرخطای ناشناس"),
            ],
            "text_domain": "علمی",
            "language": "Persian",
        },
        {
            "incorrect_text": "متن دو",
            "correct_text": "متن دو درست",
            "errors": [_error("اشکالات نگارشی", "اشکالات نگارشی")],
            "text_domain": "ادبی",
            "language": "Persian",
        },
        {
            "incorrect_text": "متن سه",
            "correct_text": "متن سه درست",
            "errors": [],
            "language": "Persian",
        },
    ]


class TestDatasetSummary(unittest.TestCase):
    def test_schema_totals_and_canonical_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / "final_dataset_in_V4.json"
            out = root / "dataset_summary.json"
            records = _sample_records()
            dataset.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
            before = dataset.read_bytes()

            summary = generate_dataset_summary(dataset, out)

            self.assertEqual(dataset.read_bytes(), before)
            self.assertEqual(
                set(summary.keys()),
                {"metadata", "overview", "errors_by_category", "distribution", "unrecognized_subcategories"},
            )
            self.assertEqual(summary["metadata"]["source_file"], "final_dataset_in_V4.json")
            self.assertEqual(summary["overview"]["total_sentences"], 3)
            self.assertEqual(summary["overview"]["sentences_with_errors"], 2)
            self.assertEqual(summary["overview"]["error_free_sentences"], 1)
            self.assertEqual(summary["overview"]["total_errors"], 5)
            self.assertEqual(summary["overview"]["avg_errors_per_sentence"], 1.67)

            canonical = summary["errors_by_category"][CANONICAL_ERROR_CATEGORY]
            self.assertEqual(canonical["total_errors"], 4)
            self.assertEqual(set(canonical["subcategories"].keys()), set(CANONICAL_SUBCATEGORIES) | {"زیرخطای ناشناس"})
            self.assertEqual(canonical["subcategories"]["غلط املایی متداول"], 2)
            self.assertEqual(canonical["subcategories"]["خطای همزهٔ میانی"], 1)
            self.assertEqual(canonical["subcategories"]["تشدیدگذاری نادرست یا غیرضروری"], 0)
            for sub in CANONICAL_SUBCATEGORIES - {"غلط املایی متداول", "خطای همزهٔ میانی"}:
                self.assertEqual(canonical["subcategories"][sub], 0)
            self.assertEqual(sum(canonical["subcategories"].values()), canonical["total_errors"])

            # descending order: highest count first
            counts = list(canonical["subcategories"].values())
            self.assertEqual(counts, sorted(counts, reverse=True))

            other = summary["errors_by_category"]["اشکالات نگارشی"]
            self.assertEqual(other["total_errors"], 1)
            self.assertEqual(other["subcategories"], {"اشکالات نگارشی": 1})

            self.assertEqual(
                sum(c["total_errors"] for c in summary["errors_by_category"].values()),
                summary["overview"]["total_errors"],
            )
            self.assertEqual(summary["unrecognized_subcategories"], {"زیرخطای ناشناس": 1})
            self.assertEqual(summary["distribution"]["by_language"], {"Persian": 3})
            self.assertEqual(summary["distribution"]["by_text_domain"], {"ادبی": 1, "علمی": 1, "نامشخص": 1})

            raw = out.read_text(encoding="utf-8")
            self.assertIn("اشکالات املایی و واژگانی", raw)
            self.assertNotIn("\\u", raw)
            self.assertEqual(json.loads(raw), summary)

    def test_empty_dataset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / "final_dataset_in_V4.json"
            out = root / "dataset_summary.json"
            dataset.write_text("[]", encoding="utf-8")
            summary = generate_dataset_summary(dataset, out)
            self.assertEqual(summary["overview"]["total_sentences"], 0)
            self.assertEqual(summary["overview"]["total_errors"], 0)
            self.assertEqual(summary["overview"]["avg_errors_per_sentence"], 0.0)
            canonical = summary["errors_by_category"][CANONICAL_ERROR_CATEGORY]
            self.assertEqual(canonical["total_errors"], 0)
            self.assertEqual(set(canonical["subcategories"].keys()), set(CANONICAL_SUBCATEGORIES))
            self.assertTrue(all(v == 0 for v in canonical["subcategories"].values()))
            self.assertEqual(summary["unrecognized_subcategories"], {})
            self.assertTrue(out.exists())

    def test_deterministic_except_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / "final_dataset_in_V4.json"
            out1 = root / "s1.json"
            out2 = root / "s2.json"
            dataset.write_text(json.dumps(_sample_records(), ensure_ascii=False), encoding="utf-8")
            first = generate_dataset_summary(dataset, out1)
            second = generate_dataset_summary(dataset, out2)
            first["metadata"].pop("generated_at")
            second["metadata"].pop("generated_at")
            self.assertEqual(first, second)

    def test_invalid_or_missing_input_aborts_without_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "dataset_summary.json"

            with self.assertRaises(FileNotFoundError):
                generate_dataset_summary(root / "missing.json", out)
            self.assertFalse(out.exists())

            bad = root / "bad.json"
            bad.write_text('[{"broken": ]', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                generate_dataset_summary(bad, out)
            self.assertIn("line", str(ctx.exception))
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
