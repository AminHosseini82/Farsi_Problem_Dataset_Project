"""Unit tests for Phase 3 batch-diff, approval gate, manual edit rollback, and partial-deletion commit."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from generation_pipeline.core.committer import (
    commit_generation_batch,
    generate_batch_diff,
    get_pipeline_status,
)
from generation_pipeline.core.config import POOL_STATUS_CONSUMED, POOL_STATUS_LOCKED_CLEAN
from generation_pipeline.core.state import compute_raw_hash, load_or_init_pipeline_state, save_pipeline_state
from generation_pipeline.core.staging_engine import (
    prepare_generation_batch,
    validate_gen_microbatch,
)


def _seed_staged_batch(root: Path, total_sentences: int = 5, batch_size: int = 4) -> dict[str, Path]:
    raw_dir = root / "Raw_Dataset"
    raw_dir.mkdir(parents=True, exist_ok=True)
    cleaned_dir = root / "Cleaned_Pool"
    staging_dir = root / "Staging"
    dataset_path = root / "final_dataset_in_V4.json"
    counts_path = root / "old_data_error_phrase_counts.json"
    fp_path = root / "forbidden_false_positives.json"
    state_path = root / "pipeline_state.json"
    backups_dir = root / "backups"

    dataset_path.write_text(
        json.dumps(
            [
                {
                    "incorrect_text": "این جملهٔ پایه در دیتاست اسد.",
                    "correct_text": "این جملهٔ پایه در دیتاست است.",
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
            indent=4,
        ),
        encoding="utf-8",
    )
    counts_path.write_text(
        json.dumps(
            [{"incorrect_phrase": "تستغلط", "correct_phrase": "درست", "count": 17}],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    fp_path.write_text(json.dumps({"disallowed_pairs": [], "forbidden_correct_substrings": []}), encoding="utf-8")

    sentences = [
        f"تحلیل علمی شماره {idx} نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد."
        for idx in range(1, total_sentences + 1)
    ]
    cleaned_dir.mkdir(parents=True, exist_ok=True)
    clean_records = [
        {
            "sentence_id": f"P001-S{i:04d}",
            "action": "KEEP",
            "clean_text": s,
            "correct_text": s,
            "raw_text": s,
            "raw_hash": compute_raw_hash(s),
            "source_title": "پایه",
            "text_domain": "علمی",
            "consumed": False,
        }
        for i, s in enumerate(sentences, start=1)
    ]
    (cleaned_dir / "pool_001_clean.json").write_text(
        json.dumps(clean_records, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    state = load_or_init_pipeline_state(state_path)
    state["next_pool_number"] = 2
    state["pools"]["pool_001"] = {
        "pool_id": "pool_001",
        "status": POOL_STATUS_LOCKED_CLEAN,
        "clean_count": len(clean_records),
        "remaining_clean_count": len(clean_records),
        "consumed_sentence_ids": [],
    }
    save_pipeline_state(state, state_path)
    prepare_generation_batch(
        "pool_001",
        batch_size=batch_size,
        cleaned_pool_dir=cleaned_dir,
        staging_dir=staging_dir,
        dataset_path=dataset_path,
        state_path=state_path,
    )

    staging_items = [
        {
            "sentence_id": f"P001-S{i:04d}",
            "style": "edge_case" if i == batch_size else "realistic",
            "incorrect_text": sentences[i - 1].replace("بسیار", "بسّیار"),
            "correct_text": sentences[i - 1],
            "errors": [
                {
                    "incorrect_phrase": "بسّیار",
                    "correct_phrase": "بسیار",
                    "error_category": CANONICAL_ERROR_CATEGORY,
                    "error_subcategory": "تشدیدگذاری نادرست یا غیرضروری",
                    "explanation": "در واژهٔ «بسّیار»، تشدید افزوده نادرست است و صورت درست «بسیار» است.",
                }
            ],
        }
        for i in range(1, batch_size + 1)
    ]
    validate_gen_microbatch(
        "batch_001",
        staging_items,
        staging_dir=staging_dir,
        counts_path=counts_path,
        fp_path=fp_path,
        deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
        state_path=state_path,
    )
    return {
        "staging_dir": staging_dir,
        "dataset_path": dataset_path,
        "counts_path": counts_path,
        "fp_path": fp_path,
        "state_path": state_path,
        "backups_dir": backups_dir,
    }


class TestPhase3Committer(unittest.TestCase):
    def test_batch_diff_approval_gate_and_malformed_manual_edit_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_staged_batch(Path(tmp), total_sentences=5, batch_size=4)
            diff_res = generate_batch_diff(
                "batch_001",
                staging_dir=paths["staging_dir"],
                counts_path=paths["counts_path"],
                state_path=paths["state_path"],
            )
            self.assertEqual(diff_res["staged_count"], 4)
            diff_md = Path(diff_res["diff_path"]).read_text(encoding="utf-8")
            self.assertIn("14-Subcategory Distribution", diff_md)
            self.assertIn("realistic", diff_md)

            before_dataset_bytes = paths["dataset_path"].read_bytes()
            before_counts_bytes = paths["counts_path"].read_bytes()

            # Unapproved commit aborted immediately
            with self.assertRaises(PermissionError):
                commit_generation_batch(
                    "batch_001",
                    user_approved=False,
                    **paths,
                )
            self.assertEqual(paths["dataset_path"].read_bytes(), before_dataset_bytes)
            self.assertEqual(paths["counts_path"].read_bytes(), before_counts_bytes)

            # Malformed manual JSON edit aborts with line/column error and zero modified bytes
            staging_file = paths["staging_dir"] / "batch_001_staging.json"
            orig_staging_text = staging_file.read_text(encoding="utf-8")
            staging_file.write_text('[\n  {"broken": \n]', encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                commit_generation_batch("batch_001", user_approved=True, **paths)
            self.assertIn("INVALID_STAGING_JSON", str(ctx.exception))
            self.assertIn("line", str(ctx.exception))
            self.assertEqual(paths["dataset_path"].read_bytes(), before_dataset_bytes)
            self.assertEqual(paths["counts_path"].read_bytes(), before_counts_bytes)

            # Restore valid staging JSON, then corrupt correct_text manually -> rollback cleanly
            records = json.loads(orig_staging_text)
            records[0]["correct_text"] = records[0]["correct_text"] + " تغییر"
            staging_file.write_text(json.dumps(records, ensure_ascii=False, indent=4), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                commit_generation_batch("batch_001", user_approved=True, **paths)
            self.assertIn("IMMUTABLE_CORRECT_TEXT_VIOLATION", str(ctx.exception))
            self.assertEqual(paths["dataset_path"].read_bytes(), before_dataset_bytes)

    def test_partial_deletion_manual_edit_atomic_commit_and_pool_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_staged_batch(Path(tmp), total_sentences=5, batch_size=4)
            staging_file = paths["staging_dir"] / "batch_001_staging.json"
            records = json.loads(staging_file.read_text(encoding="utf-8"))

            # User deletes 1 weak record (leaving 3) and updates 1 explanation manually
            records = records[:3]
            records[0]["errors"][0]["explanation"] = (
                "در واژهٔ «بسّیار»، تشدید روی «س» نادرست است و شکل درست «بسیار» بدون تشدید نوشته می‌شود."
            )
            staging_file.write_text(json.dumps(records, ensure_ascii=False, indent=4), encoding="utf-8")

            res = commit_generation_batch("batch_001", user_approved=True, **paths)
            self.assertEqual(res["previous_dataset_count"], 1)
            self.assertEqual(res["committed_records_count"], 3)
            self.assertEqual(res["new_dataset_count"], 4)
            self.assertEqual(res["committed_errors_count"], 3)
            self.assertEqual(res["pool_consumed_count"], 4)
            self.assertEqual(res["pool_remaining_clean_count"], 1)
            self.assertEqual(res["pool_status"], POOL_STATUS_LOCKED_CLEAN)
            self.assertTrue(Path(res["dataset_backup_path"]).exists())
            self.assertTrue(Path(res["counts_backup_path"]).exists())

            # Verify phrase counts incremented strictly by 3 (not 4!)
            counts = json.loads(paths["counts_path"].read_text(encoding="utf-8"))
            pair_map = {(r["incorrect_phrase"], r["correct_phrase"]): r["count"] for r in counts}
            self.assertEqual(pair_map[("بسّیار", "بسیار")], 3)
            self.assertEqual(pair_map[("تستغلط", "درست")], 17)

            # Status reports committed batch and remaining 1 sentence
            status = get_pipeline_status(paths["state_path"])
            self.assertEqual(status["committed_batches"], ["batch_001"])
            self.assertEqual(status["pools"]["pool_001"]["remaining_clean_count"], 1)
            self.assertNotEqual(status["pools"]["pool_001"]["status"], POOL_STATUS_CONSUMED)

            # Summary regenerated automatically after commit
            summary_file = paths["dataset_path"].parent / "dataset_summary.json"
            self.assertEqual(res["summary_path"], str(summary_file))
            self.assertIsNone(res["summary_error"])
            self.assertTrue(summary_file.exists())
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
            self.assertEqual(summary["overview"]["total_sentences"], 4)
            self.assertEqual(summary["overview"]["total_errors"], 4)

    def test_summary_updated_after_commit_and_failure_is_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_staged_batch(Path(tmp), total_sentences=5, batch_size=4)
            summary_file = paths["dataset_path"].parent / "dataset_summary.json"
            summary_file.write_text(
                json.dumps({"metadata": {"generated_at": "2000-01-01T00:00:00"}}),
                encoding="utf-8",
            )

            res = commit_generation_batch("batch_001", user_approved=True, **paths)
            self.assertEqual(res["summary_path"], str(summary_file))
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
            self.assertNotEqual(summary["metadata"]["generated_at"], "2000-01-01T00:00:00")
            self.assertEqual(summary["overview"]["total_sentences"], 5)
            self.assertEqual(summary["overview"]["total_errors"], 5)

        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed_staged_batch(Path(tmp), total_sentences=5, batch_size=4)
            locked_dir = paths["dataset_path"].parent / "locked_summary_dir"
            locked_dir.mkdir()
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                res = commit_generation_batch(
                    "batch_001",
                    user_approved=True,
                    summary_path=locked_dir,
                    **paths,
                )
            self.assertIsNone(res["summary_path"])
            self.assertTrue(res["summary_error"])
            self.assertEqual(res["new_dataset_count"], 5)
            self.assertIn("WARNING", stderr_buf.getvalue())
            dataset = json.loads(paths["dataset_path"].read_text(encoding="utf-8"))
            self.assertEqual(len(dataset), 5)


if __name__ == "__main__":
    unittest.main()
