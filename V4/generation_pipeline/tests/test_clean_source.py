"""Unit and integration tests for pre-cleaned Clean_Gemini_Sentenses ingestion and 200-batch pipeline."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from generation_pipeline.core.clean_source import (
    list_clean_source_files,
    load_clean_source_file,
    slice_unconsumed_clean_sentences,
)
from generation_pipeline.core.committer import (
    commit_generation_batch,
    generate_batch_diff,
)
from generation_pipeline.core.config import DEFAULT_BATCH_SIZE
from generation_pipeline.core.staging_engine import (
    get_next_microbatch,
    prepare_generation_batch,
    validate_gen_microbatch,
)
from generation_pipeline.core.state import load_or_init_pipeline_state


def _make_dataset_and_counts(root: Path) -> tuple[Path, Path, Path]:
    dataset_path = root / "final_dataset_in_V4.json"
    counts_path = root / "old_data_error_phrase_counts.json"
    fp_path = root / "forbidden_false_positives.json"
    dataset_path.write_text(
        json.dumps(
            [
                {
                    "incorrect_text": "این جمله تکراری اسد.",
                    "correct_text": "این جمله تکراری است.",
                    "errors": [
                        {
                            "incorrect_phrase": "اسد",
                            "correct_phrase": "است",
                            "error_category": CANONICAL_ERROR_CATEGORY,
                            "error_subcategory": "غلط املایی متداول",
                            "explanation": "واژهٔ «اسد» نادرست است و باید «است» نوشته شود.",
                        }
                    ],
                    "text_domain": "علمی",
                    "language": "Persian",
                }
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    counts_path.write_text(
        json.dumps(
            [{"incorrect_phrase": "سقف‌بیست", "correct_phrase": "بیست", "count": 20}],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    fp_path.write_text(
        json.dumps({"disallowed_pairs": [], "forbidden_correct_substrings": []}),
        encoding="utf-8",
    )
    return dataset_path, counts_path, fp_path


class TestCleanSourceAndBatchPipeline(unittest.TestCase):
    def test_default_batch_size_is_200(self) -> None:
        self.assertEqual(DEFAULT_BATCH_SIZE, 200)

    def test_numeric_ordering_and_format_support(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            (src / "Cleaned_0010.json").write_text(json.dumps(["ده"], ensure_ascii=False), encoding="utf-8")
            (src / "Cleaned_0002.json").write_text(
                json.dumps([{"text": "دو", "domain": "مهندسی"}], ensure_ascii=False),
                encoding="utf-8",
            )
            (src / "Cleaned_0001.json").write_text(json.dumps(["یک", "  "], ensure_ascii=False), encoding="utf-8")

            files = list_clean_source_files(src)
            self.assertEqual([f.name for f in files], ["Cleaned_0001.json", "Cleaned_0002.json", "Cleaned_0010.json"])

            entries, empty_count, _ = load_clean_source_file(src / "Cleaned_0001.json")
            self.assertEqual(len(entries), 1)
            self.assertEqual(empty_count, 1)
            self.assertEqual(entries[0]["source_index"], 1)

            entries2, _, _ = load_clean_source_file(src / "Cleaned_0002.json")
            self.assertEqual(entries2[0]["text_domain"], "مهندسی")

    def test_malformed_json_reports_filename_and_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "Cleaned_0001.json"
            bad.write_text('["ok",\n  "missing_end]', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_clean_source_file(bad)
            self.assertIn("Cleaned_0001.json", str(ctx.exception))
            self.assertIn("line", str(ctx.exception))

    def test_cross_file_spanning_dedup_and_exhaustion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Clean_Gemini_Sentenses"
            src.mkdir()
            dataset_path, _, _ = _make_dataset_and_counts(root)

            f1 = ["این جمله تکراری است."] + [f"جمله علمی فایل اول شماره {i} است." for i in range(1, 61)]
            f2 = [f"جمله علمی فایل دوم شماره {i} است." for i in range(1, 151)]
            (src / "Cleaned_0001.json").write_text(json.dumps(f1, ensure_ascii=False), encoding="utf-8")
            (src / "Cleaned_0002.json").write_text(json.dumps(f2, ensure_ascii=False), encoding="utf-8")

            res = slice_unconsumed_clean_sentences(200, source_dir=src, dataset_path=dataset_path)
            self.assertEqual(res["selected_count"], 200)
            self.assertEqual(res["duplicate_count"], 1)
            self.assertEqual(res["remaining_unconsumed_count"], 10)
            self.assertFalse(res["source_exhausted"])
            self.assertEqual(res["files_touched"], ["Cleaned_0001.json", "Cleaned_0002.json"])

            res2 = slice_unconsumed_clean_sentences(
                200,
                source_dir=src,
                dataset_path=dataset_path,
                exclude_hashes={x["text_hash"] for x in res["items"]},
            )
            self.assertEqual(res2["selected_count"], 10)
            self.assertTrue(res2["source_exhausted"])

    def test_end_to_end_flagged_backfill_resume_summary_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Clean_Gemini_Sentenses"
            src.mkdir()
            staging_dir = root / "Staging"
            backups_dir = root / "backups"
            state_path = root / "pipeline_state.json"
            dataset_path, counts_path, fp_path = _make_dataset_and_counts(root)

            sentences = [
                f"تحلیل علمی شماره {i} نشان می‌دهد که سامانه بسیار دقیق عمل می‌کند."
                for i in range(1, 6)
            ]
            (src / "Cleaned_0001.json").write_text(
                json.dumps(sentences, ensure_ascii=False),
                encoding="utf-8",
            )
            before_bytes = (src / "Cleaned_0001.json").read_bytes()

            prep = prepare_generation_batch(
                batch_size=3,
                source_dir=src,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            batch_id = prep["batch_id"]
            self.assertEqual(prep["source_mode"], "clean_gemini_source")
            self.assertEqual(prep["sliced_count"], 3)

            # First micro-batch: 1 INJECT + 1 FLAGGED_DIRTY_SOURCE -> triggers auto-backfill (sentence 4)
            mb1 = get_next_microbatch(batch_id, size=2, staging_dir=staging_dir, state_path=state_path)
            self.assertEqual(mb1["returned_count"], 2)
            s1, s2 = mb1["items"]

            res1 = validate_gen_microbatch(
                batch_id,
                [
                    {
                        "sentence_id": s1["sentence_id"],
                        "decision": "INJECT",
                        "style": "realistic",
                        "incorrect_text": s1["correct_text"].replace("بسیار", "بسّیار"),
                        "correct_text": s1["correct_text"],
                        "errors": [
                            {
                                "incorrect_phrase": "بسّیار",
                                "correct_phrase": "بسیار",
                                "error_category": CANONICAL_ERROR_CATEGORY,
                                "error_subcategory": "تشدیدگذاری نادرست یا غیرضروری",
                                "explanation": "در واژهٔ «بسّیار»، تشدید اضافی نادرست است و صورت درست «بسیار» است.",
                            }
                        ],
                    },
                    {
                        "sentence_id": s2["sentence_id"],
                        "decision": "FLAGGED_DIRTY_SOURCE",
                        "reason": "ایراد باقی‌مانده در منبع تمیز",
                    },
                ],
                staging_dir=staging_dir,
                source_dir=src,
                dataset_path=dataset_path,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
            )
            self.assertEqual(res1["flagged_count"], 1)
            self.assertEqual(res1["backfilled_count"], 1)
            self.assertEqual(res1["total_input"], 4)

            # Resume check: next microbatch returns s3 + backfilled s4
            mb2 = get_next_microbatch(batch_id, size=15, staging_dir=staging_dir, state_path=state_path)
            self.assertEqual(mb2["processed_count"], 2)
            self.assertEqual(mb2["returned_count"], 2)

            # Trigger a cap-20 rejection and verify it is logged
            s3, s4 = mb2["items"]
            with self.assertRaises(ValueError):
                validate_gen_microbatch(
                    batch_id,
                    [
                        {
                            "sentence_id": s3["sentence_id"],
                            "decision": "INJECT",
                            "style": "realistic",
                            "incorrect_text": s3["correct_text"].replace("بسیار", "سقف‌بیست"),
                            "correct_text": s3["correct_text"],
                            "errors": [
                                {
                                    "incorrect_phrase": "سقف‌بیست",
                                    "correct_phrase": "بیست",
                                    "error_category": CANONICAL_ERROR_CATEGORY,
                                    "error_subcategory": "غلط املایی متداول",
                                    "explanation": "تست سقف ۲۰",
                                }
                            ],
                        }
                    ],
                    staging_dir=staging_dir,
                    source_dir=src,
                    dataset_path=dataset_path,
                    counts_path=counts_path,
                    fp_path=fp_path,
                    deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                    state_path=state_path,
                )

            # Complete s3 and s4 cleanly (1 edge_case)
            res2 = validate_gen_microbatch(
                batch_id,
                [
                    {
                        "sentence_id": s3["sentence_id"],
                        "decision": "INJECT",
                        "style": "realistic",
                        "incorrect_text": s3["correct_text"].replace("بسیار", "بسّیار"),
                        "correct_text": s3["correct_text"],
                        "errors": [
                            {
                                "incorrect_phrase": "بسّیار",
                                "correct_phrase": "بسیار",
                                "error_category": CANONICAL_ERROR_CATEGORY,
                                "error_subcategory": "تشدیدگذاری نادرست یا غیرضروری",
                                "explanation": "در واژهٔ «بسّیار»، تشدید اضافی نادرست است و صورت درست «بسیار» است.",
                            }
                        ],
                    },
                    {
                        "sentence_id": s4["sentence_id"],
                        "decision": "INJECT",
                        "style": "edge_case",
                        "incorrect_text": s4["correct_text"].replace("دقیق", "دغیق"),
                        "correct_text": s4["correct_text"],
                        "errors": [
                            {
                                "incorrect_phrase": "دغیق",
                                "correct_phrase": "دقیق",
                                "error_category": CANONICAL_ERROR_CATEGORY,
                                "error_subcategory": "غلط املایی متداول",
                                "explanation": "در واژهٔ «دغیق»، حرف «غ» به‌جای «ق» نوشته شده و صورت درست «دقیق» است.",
                            }
                        ],
                    },
                ],
                staging_dir=staging_dir,
                source_dir=src,
                dataset_path=dataset_path,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
            )
            self.assertEqual(res2["status"], "staged")
            self.assertEqual(res2["staged_count"], 3)

            # Generate review summary
            diff_res = generate_batch_diff(
                batch_id,
                staging_dir=staging_dir,
                counts_path=counts_path,
                state_path=state_path,
            )
            summary_path = Path(diff_res["review_summary_path"])
            self.assertTrue(summary_path.exists())
            summary_text = summary_path.read_text(encoding="utf-8")
            self.assertIn("Edge-Case Errors Highlight", summary_text)
            self.assertIn("FLAGGED_DIRTY_SOURCE", summary_text)
            self.assertIn("Cap-20 Rejections Logged", summary_text)

            # Commit with approval
            commit_res = commit_generation_batch(
                batch_id,
                user_approved=True,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                counts_path=counts_path,
                fp_path=fp_path,
                state_path=state_path,
                backups_dir=backups_dir,
            )
            self.assertEqual(commit_res["committed_records_count"], 3)
            self.assertEqual(commit_res["new_dataset_count"], 4)

            state = load_or_init_pipeline_state(state_path)
            cs = state["clean_source_state"]
            self.assertEqual(cs["last_source_file"], "Cleaned_0001.json")
            self.assertEqual(cs["last_source_index"], 4)
            self.assertEqual(len(cs["consumed_clean_hashes"]), 4)

            # Read-only source guarantee
            self.assertEqual((src / "Cleaned_0001.json").read_bytes(), before_bytes)


if __name__ == "__main__":
    unittest.main()
