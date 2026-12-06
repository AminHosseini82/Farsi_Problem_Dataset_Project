"""Unit tests for micro-batch validation, checkpointing, and diff generation."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.auditor import audit_dataset, prepare_cleaning_batch
from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from cleaning_pipeline.core.repairer import validate_and_save_cleaned_microbatch


def _rec(inc_t: str, cor_t: str, inc_p: str, cor_p: str, exp: str) -> dict:
    return {
        "incorrect_text": inc_t,
        "correct_text": cor_t,
        "errors": [
            {
                "incorrect_phrase": inc_p,
                "correct_phrase": cor_p,
                "error_category": CANONICAL_ERROR_CATEGORY,
                "error_subcategory": "غلط املایی متداول",
                "explanation": exp,
            }
        ],
        "text_domain": "عمومی",
        "language": "Persian",
    }


class TestRepairer(unittest.TestCase):
    def _setup_batch(self, root: Path) -> tuple[Path, Path]:
        dataset_path = root / "final_dataset_in_V4.json"
        cleaning_dir = root / "cleaning"
        report_path = cleaning_dir / "audit_report.json"
        state_path = root / "cleaning_state.json"

        records = [
            _rec(
                "این كتاب خوب اسد.",
                "این كتاب خوب است.",
                "اسد",
                "است",
                "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
            ),
            _rec(
                "جستارهای وابسته اسد.",
                "جستارهای وابسته است.",
                "اسد",
                "است",
                "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
            ),
        ]
        dataset_path.write_text(json.dumps(records, ensure_ascii=False, indent=4), encoding="utf-8")
        audit_dataset(dataset_path=dataset_path, report_path=report_path)
        prepare_cleaning_batch(
            batch_size=2,
            priority="flagged_first",
            dataset_path=dataset_path,
            report_path=report_path,
            state_path=state_path,
            cleaning_dir=cleaning_dir,
        )
        return cleaning_dir, state_path

    def test_rejects_unsynchronized_edit_and_letter_contradiction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cleaning_dir, state_path = self._setup_batch(Path(tmp))
            bad_items = [
                {
                    "record_id": "REC-0000",
                    "action": "REPAIR",
                    "reason": "Fix Arabic kaf",
                    "record": _rec(
                        "این کتاب خوب اسد.",
                        "این کتاب بسیار خوب است.",  # unsynchronized!
                        "اسد",
                        "است",
                        "حرف «ذ» نادرست است.",  # letter contradiction!
                    ),
                }
            ]
            with self.assertRaises(ValueError) as ctx:
                validate_and_save_cleaned_microbatch(
                    "batch_001", bad_items, cleaning_dir=cleaning_dir, state_path=state_path
                )
            msg = str(ctx.exception)
            self.assertIn("reconstruction_mismatch", msg)
            self.assertIn("explanation_letter_mismatch", msg)
            self.assertFalse((cleaning_dir / "batch_001_staging.json").exists())

    def test_rejects_empty_errors_and_missing_zwnj_on_keep_or_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cleaning_dir, state_path = self._setup_batch(Path(tmp))
            empty_err_rec = _rec("متن ساده.", "متن ساده.", "ا", "ا", "توضیح")
            empty_err_rec["errors"] = []
            with self.assertRaises(ValueError) as ctx:
                validate_and_save_cleaned_microbatch(
                    "batch_001",
                    [
                        {
                            "record_id": "REC-0000",
                            "action": "REPAIR",
                            "reason": "Cleared errors",
                            "record": empty_err_rec,
                        }
                    ],
                    cleaning_dir=cleaning_dir,
                    state_path=state_path,
                )
            self.assertIn("empty_errors_forbidden", str(ctx.exception))

            bad_zwnj_rec = _rec(
                "این کتاب به صورت خوب اسد.",
                "این کتاب به صورت خوب است.",
                "اسد",
                "است",
                "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
            )
            with self.assertRaises(ValueError) as ctx2:
                validate_and_save_cleaned_microbatch(
                    "batch_001",
                    [
                        {
                            "record_id": "REC-0000",
                            "action": "REPAIR",
                            "reason": "Unfixed ZWNJ",
                            "record": bad_zwnj_rec,
                        }
                    ],
                    cleaning_dir=cleaning_dir,
                    state_path=state_path,
                )
            self.assertIn("strict_zwnj_orthography", str(ctx2.exception))

    def test_resume_after_interruption_merges_microbatches_and_writes_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cleaning_dir, state_path = self._setup_batch(Path(tmp))

            # Micro-batch 1: REPAIR REC-0000
            res1 = validate_and_save_cleaned_microbatch(
                "batch_001",
                [
                    {
                        "record_id": "REC-0000",
                        "action": "REPAIR",
                        "reason": "Normalized Arabic kaf",
                        "record": _rec(
                            "این کتاب خوب اسد.",
                            "این کتاب خوب است.",
                            "اسد",
                            "است",
                            "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
                        ),
                    }
                ],
                cleaning_dir=cleaning_dir,
                state_path=state_path,
            )
            self.assertEqual(res1["status"], "partial")
            self.assertEqual(res1["staged_count"], 1)

            # Micro-batch 2: DROP REC-0001
            res2 = validate_and_save_cleaned_microbatch(
                "batch_001",
                [
                    {
                        "record_id": "REC-0001",
                        "action": "DROP",
                        "reason": "Boilerplate wiki fragment",
                        "record": None,
                    }
                ],
                cleaning_dir=cleaning_dir,
                state_path=state_path,
            )
            self.assertEqual(res2["status"], "staged")
            self.assertEqual(res2["staged_count"], 2)
            diff_text = (cleaning_dir / "batch_001_diff.md").read_text(encoding="utf-8")
            self.assertIn("REC-0000", diff_text)
            self.assertIn("REC-0001", diff_text)
            self.assertIn("DROP", diff_text)


if __name__ == "__main__":
    unittest.main()
