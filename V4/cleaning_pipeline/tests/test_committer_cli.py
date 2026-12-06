"""Integration tests for atomic commit, DROP archival, reconciliation, and CLI."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.auditor import audit_dataset, prepare_cleaning_batch
from cleaning_pipeline.core.committer import commit_cleaned_batch, reconcile_phrase_counts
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


class TestCommitterAndCLI(unittest.TestCase):
    def test_commit_requires_approval_archives_drops_and_reconciles_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset_path = root / "final_dataset_in_V4.json"
            counts_path = root / "old_data_error_phrase_counts.json"
            old_dir = root / "the_old_data"
            old_dir.mkdir()
            gen_path = root / "generated_errors_dataset.json"
            cleaning_dir = root / "cleaning"
            report_path = cleaning_dir / "audit_report.json"
            state_path = root / "cleaning_state.json"
            archive_path = cleaning_dir / "dropped_records_archive.json"
            backups_dir = root / "backups"

            records = [
                _rec(
                    "این كتاب اسد.",
                    "این كتاب است.",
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
            (old_dir / "part1.json").write_text(
                json.dumps(
                    [
                        _rec(
                            "او به خانه رقت.",
                            "او به خانه رفت.",
                            "رقت",
                            "رفت",
                            "واژهٔ «رقت» نادرست است و باید «رفت» نوشته شود.",
                        )
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            gen_path.write_text("[]", encoding="utf-8")

            audit_dataset(dataset_path=dataset_path, report_path=report_path)
            prepare_cleaning_batch(
                batch_size=2,
                priority="flagged_first",
                dataset_path=dataset_path,
                report_path=report_path,
                state_path=state_path,
                cleaning_dir=cleaning_dir,
            )
            validate_and_save_cleaned_microbatch(
                "batch_001",
                [
                    {
                        "record_id": "REC-0000",
                        "action": "REPAIR",
                        "reason": "Fix Arabic kaf",
                        "record": _rec(
                            "این کتاب اسد.",
                            "این کتاب است.",
                            "اسد",
                            "است",
                            "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
                        ),
                    },
                    {
                        "record_id": "REC-0001",
                        "action": "DROP",
                        "reason": "Boilerplate fragment",
                        "record": None,
                    },
                ],
                cleaning_dir=cleaning_dir,
                state_path=state_path,
            )

            with self.assertRaises(PermissionError):
                commit_cleaned_batch(
                    "batch_001",
                    user_approved=False,
                    dataset_path=dataset_path,
                    cleaning_dir=cleaning_dir,
                    state_path=state_path,
                    archive_path=archive_path,
                    backups_dir=backups_dir,
                )

            commit_res = commit_cleaned_batch(
                "batch_001",
                user_approved=True,
                dataset_path=dataset_path,
                cleaning_dir=cleaning_dir,
                state_path=state_path,
                archive_path=archive_path,
                backups_dir=backups_dir,
            )
            self.assertEqual(commit_res["previous_count"], 2)
            self.assertEqual(commit_res["new_count"], 1)
            self.assertEqual(commit_res["dropped_count"], 1)
            self.assertTrue(archive_path.exists())
            self.assertTrue(Path(commit_res["backup_path"]).exists())

            rec_res = reconcile_phrase_counts(
                dataset_path=dataset_path,
                counts_path=counts_path,
                the_old_data_dir=old_dir,
                generated_dataset_path=gen_path,
                backups_dir=backups_dir,
            )
            self.assertEqual(rec_res["unique_pairs"], 2)
            self.assertEqual(rec_res["total_count"], 2)

    def test_cli_help_and_status(self) -> None:
        cli_path = Path(__file__).resolve().parents[1] / "clean_tool.py"
        proc = subprocess.run(
            [sys.executable, str(cli_path), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("audit-dataset", proc.stdout)
        self.assertIn("reconcile-counts", proc.stdout)


if __name__ == "__main__":
    unittest.main()
