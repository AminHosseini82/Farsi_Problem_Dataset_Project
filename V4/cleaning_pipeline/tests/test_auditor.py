"""Unit tests for dataset pre-auditor and batch preparation."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.auditor import audit_dataset, prepare_cleaning_batch
from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY


def _make_record(text_inc: str, text_cor: str, inc_p: str, cor_p: str, exp: str) -> dict:
    return {
        "incorrect_text": text_inc,
        "correct_text": text_cor,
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


class TestAuditor(unittest.TestCase):
    def test_audit_does_not_mutate_dataset_and_prioritizes_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_path = root / "final_dataset_in_V4.json"
            cleaning_dir = root / "cleaning"
            report_path = cleaning_dir / "audit_report.json"
            state_path = root / "cleaning_state.json"

            records = [
                _make_record(
                    "این یک جملهٔ سالم و درست اسد.",
                    "این یک جملهٔ سالم و درست است.",
                    "اسد",
                    "است",
                    "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
                ),
                _make_record(
                    "این یک كتاب خوب اسد.",
                    "این یک كتاب خوب است.",
                    "اسد",
                    "است",
                    "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
                ),
            ]
            dataset_path.write_text(json.dumps(records, ensure_ascii=False, indent=4), encoding="utf-8")
            before_sha = hashlib.sha256(dataset_path.read_bytes()).hexdigest()

            report = audit_dataset(dataset_path=dataset_path, report_path=report_path)
            after_sha = hashlib.sha256(dataset_path.read_bytes()).hexdigest()

            self.assertEqual(before_sha, after_sha)
            self.assertEqual(report["total_records"], 2)
            self.assertEqual(report["flagged_records_count"], 1)
            self.assertEqual(report["flagged_records"][0]["record_id"], "REC-0001")

            batch = prepare_cleaning_batch(
                batch_size=1,
                priority="flagged_first",
                dataset_path=dataset_path,
                report_path=report_path,
                state_path=state_path,
                cleaning_dir=cleaning_dir,
            )
            self.assertEqual(batch["batch_id"], "batch_001")
            self.assertEqual(batch["flagged_count"], 1)
            batch_items = json.loads(Path(batch["input_path"]).read_text(encoding="utf-8"))
            self.assertEqual(batch_items[0]["record_id"], "REC-0001")


if __name__ == "__main__":
    unittest.main()
