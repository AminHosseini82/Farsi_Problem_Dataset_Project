"""Unit tests for the clean_samples pipeline: prepare, micro-batches, build, summary, guards, and commit."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from generation_pipeline.core.clean_samples import (
    build_and_append_clean_microbatch,
    commit_clean_batch,
    finalize_clean_batch_summary,
    get_next_microbatch,
    prepare_clean_batch,
)
from generation_pipeline.core.committer import commit_generation_batch
from generation_pipeline.core.state import load_or_init_pipeline_state, save_pipeline_state
from generation_pipeline.core.staging_engine import (
    get_next_microbatch as get_next_error_microbatch,
    validate_gen_microbatch,
)


SOURCE_SENTENCES_1 = [
    "این جملهٔ پایه در دیتاست قبلاً با خطا ثبت شده است.",
    "تحلیل علمی شماره یک نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد.",
    "تحلیل علمی شماره دو نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد.",
]
SOURCE_SENTENCES_2 = [
    "تحلیل علمی شماره سه نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد.",
    "تحلیل علمی شماره چهار نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد.",
    "تحلیل علمی شماره پنج نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد.",
    "تحلیل علمی شماره شش نشان می‌دهد که سیستم عملکرد بسیار دقیق دارد.",
]


def _seed(root: Path) -> dict[str, Path]:
    source_dir = root / "Clean_Gemini_Sentenses"
    staging_dir = root / "Staging"
    dataset_path = root / "final_dataset_in_V4.json"
    counts_path = root / "old_data_error_phrase_counts.json"
    state_path = root / "pipeline_state.json"
    backups_dir = root / "backups"

    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "Cleaned_0001.json").write_text(
        json.dumps(SOURCE_SENTENCES_1, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (source_dir / "Cleaned_0002.json").write_text(
        json.dumps(SOURCE_SENTENCES_2, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    dataset = [
        {
            "incorrect_text": "این جملهٔ پایه در دیتاست قبلاً با خطا ثبت شده اسد.",
            "correct_text": "این جملهٔ پایه در دیتاست قبلاً با خطا ثبت شده است.",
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
    ]
    dataset_path.write_text(json.dumps(dataset, ensure_ascii=False, indent=4), encoding="utf-8")
    counts_path.write_text(
        json.dumps([{"incorrect_phrase": "اسد", "correct_phrase": "است", "count": 1}], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    state = load_or_init_pipeline_state(state_path)
    state["next_batch_number"] = 1
    save_pipeline_state(state, state_path)

    return {
        "root": root,
        "source_dir": source_dir,
        "staging_dir": staging_dir,
        "dataset_path": dataset_path,
        "counts_path": counts_path,
        "state_path": state_path,
        "backups_dir": backups_dir,
    }


def _kw(paths: dict[str, Path]) -> dict[str, Path]:
    return {
        "source_dir": paths["source_dir"],
        "staging_dir": paths["staging_dir"],
        "dataset_path": paths["dataset_path"],
        "state_path": paths["state_path"],
    }


def _batch_kw(paths: dict[str, Path]) -> dict[str, Path]:
    return {
        "staging_dir": paths["staging_dir"],
        "dataset_path": paths["dataset_path"],
        "state_path": paths["state_path"],
    }


def _commit_kw(paths: dict[str, Path]) -> dict[str, Path]:
    return {
        "staging_dir": paths["staging_dir"],
        "dataset_path": paths["dataset_path"],
        "state_path": paths["state_path"],
        "backups_dir": paths["backups_dir"],
    }


class TestCleanSamplesPrepareAndMicrobatch(unittest.TestCase):
    def test_prepare_cross_file_dedup_and_allowed_domains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            before_sources = {
                p.name: p.read_bytes() for p in sorted(paths["source_dir"].glob("*.json"))
            }
            res = prepare_clean_batch(batch_size=5, **_kw(paths))
            self.assertEqual(res["batch_id"], "batch_001")
            self.assertEqual(res["mode"], "clean_samples")
            self.assertEqual(res["sliced_count"], 5)
            self.assertIn("Cleaned_0001.json", res["files_touched"])
            self.assertIn("Cleaned_0002.json", res["files_touched"])
            self.assertEqual(res["duplicate_count"], 1)
            self.assertIn("علمی", res["recommended_domains"])

            input_payload = json.loads(Path(res["input_path"]).read_text(encoding="utf-8"))
            self.assertEqual(input_payload["mode"], "clean_samples")
            self.assertEqual(len(input_payload["items"]), 5)
            domains = {d["domain"] for d in input_payload["allowed_domains"]}
            self.assertIn("علمی", domains)
            texts = [it["text"] for it in input_payload["items"]]
            self.assertNotIn(SOURCE_SENTENCES_1[0], texts)
            self.assertTrue(Path(res["staging_path"]).exists())
            self.assertEqual(json.loads(Path(res["staging_path"]).read_text(encoding="utf-8")), [])
            self.assertEqual(json.loads(Path(res["flagged_source_path"]).read_text(encoding="utf-8")), [])

            after_sources = {p.name: p.read_bytes() for p in sorted(paths["source_dir"].glob("*.json"))}
            self.assertEqual(before_sources, after_sources)

            # Uncommitted batch warning when preparing again
            res2 = prepare_clean_batch(batch_size=2, **_kw(paths))
            self.assertTrue(any("Uncommitted" in w for w in res2["warnings"]))

    def test_prepare_source_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            res = prepare_clean_batch(batch_size=20, **_kw(paths))
            self.assertEqual(res["sliced_count"], 6)
            self.assertTrue(res["source_exhausted"])
            self.assertTrue(any("SOURCE_EXHAUSTED" in w for w in res["warnings"]))
            with self.assertRaises(ValueError):
                prepare_clean_batch(batch_size=20, **_kw(paths))

    def test_microbatch_size_validation_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            prepare_clean_batch(batch_size=5, **_kw(paths))
            next_kw = {"staging_dir": paths["staging_dir"], "state_path": paths["state_path"]}
            with self.assertRaises(ValueError):
                get_next_microbatch("batch_001", microbatch_size=20, **next_kw)
            with self.assertRaises(ValueError):
                get_next_microbatch("batch_001", microbatch_size=41, **next_kw)

            first = get_next_microbatch("batch_001", microbatch_size=25, **next_kw)
            self.assertEqual(first["returned_count"], 5)
            self.assertFalse(first["done"])
            self.assertEqual(set(first["items"][0].keys()), {"sentence_id", "text"})

            sids = [it["sentence_id"] for it in first["items"]]
            decisions = [
                {"sentence_id": sids[0], "status": "CLEAN", "text_domain": "علمی"},
                {"sentence_id": sids[1], "status": "FLAGGED_DIRTY_SOURCE", "flag_reason": "نیم‌فاصله در «می شود»"},
            ]
            build_res = build_and_append_clean_microbatch("batch_001", decisions, **_kw(paths))
            self.assertEqual(build_res["clean_added_count"], 1)
            self.assertEqual(build_res["flagged_added_count"], 1)
            self.assertEqual(build_res["backfilled_count"], 1)
            self.assertEqual(build_res["status"], "partial")

            nxt = get_next_microbatch("batch_001", microbatch_size=25, **next_kw)
            self.assertEqual(nxt["processed_count"], 2)
            self.assertEqual(nxt["items"][0]["sentence_id"], sids[2])
            all_returned = [it["sentence_id"] for it in nxt["items"]]
            self.assertNotIn(sids[0], all_returned)
            self.assertNotIn(sids[1], all_returned)


class TestCleanSamplesBuildAndSummary(unittest.TestCase):
    def test_build_record_shape_and_flagged_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            prepare_clean_batch(batch_size=5, **_kw(paths))
            items = json.loads((paths["staging_dir"] / "batch_001_input.json").read_text(encoding="utf-8"))["items"]
            sid0, sid1 = items[0]["sentence_id"], items[1]["sentence_id"]
            build_and_append_clean_microbatch(
                "batch_001",
                [
                    {"sentence_id": sid0, "status": "CLEAN", "text_domain": "علمی"},
                    {"sentence_id": sid1, "status": "FLAGGED_DIRTY_SOURCE", "flag_reason": "غلط املایی"},
                ],
                **_kw(paths),
            )
            staging_text = (paths["staging_dir"] / "batch_001_staging.json").read_text(encoding="utf-8")
            self.assertIn("علمی", staging_text)  # ensure_ascii=False
            staging = json.loads(staging_text)
            self.assertEqual(len(staging), 1)
            rec = staging[0]
            self.assertEqual(
                list(rec.keys()),
                ["incorrect_text", "correct_text", "errors", "text_domain", "language"],
            )
            self.assertEqual(rec["incorrect_text"], items[0]["text"])
            self.assertEqual(rec["correct_text"], items[0]["text"])
            self.assertEqual(rec["errors"], [])
            self.assertEqual(rec["language"], "Persian")
            flagged = json.loads((paths["staging_dir"] / "batch_001_flagged_source.json").read_text(encoding="utf-8"))
            self.assertEqual(len(flagged), 1)
            self.assertEqual(flagged[0]["sentence_id"], sid1)
            self.assertEqual(flagged[0]["reason"], "غلط املایی")

    def test_build_rejects_invalid_decisions_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            prepare_clean_batch(batch_size=5, **_kw(paths))
            items = json.loads((paths["staging_dir"] / "batch_001_input.json").read_text(encoding="utf-8"))["items"]
            sid0 = items[0]["sentence_id"]
            staging_path = paths["staging_dir"] / "batch_001_staging.json"
            flagged_path = paths["staging_dir"] / "batch_001_flagged_source.json"

            bad_batches = [
                [{"sentence_id": sid0, "status": "CLEAN", "text_domain": "علمی", "text": "متن جعلی"}],
                [{"sentence_id": sid0, "status": "CLEAN", "text_domain": "حوزهٔ ناموجود"}],
                [{"sentence_id": sid0, "status": "CLEAN"}],
                [{"sentence_id": "B001-S9999", "status": "CLEAN", "text_domain": "علمی"}],
                [{"sentence_id": sid0, "status": "FLAGGED_DIRTY_SOURCE", "flag_reason": "  "}],
                [{"sentence_id": sid0, "status": "OTHER", "text_domain": "علمی"}],
            ]
            for bad in bad_batches:
                before_staging = staging_path.read_bytes()
                before_flagged = flagged_path.read_bytes()
                with self.assertRaises(ValueError):
                    build_and_append_clean_microbatch("batch_001", bad, **_kw(paths))
                self.assertEqual(staging_path.read_bytes(), before_staging)
                self.assertEqual(flagged_path.read_bytes(), before_flagged)

            # Duplicate against dataset after prepare (dataset changed externally)
            dataset = json.loads(paths["dataset_path"].read_text(encoding="utf-8"))
            dataset.append(
                {
                    "incorrect_text": items[0]["text"],
                    "correct_text": items[0]["text"],
                    "errors": [],
                    "text_domain": "علمی",
                    "language": "Persian",
                }
            )
            paths["dataset_path"].write_text(json.dumps(dataset, ensure_ascii=False, indent=4), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                build_and_append_clean_microbatch(
                    "batch_001", [{"sentence_id": sid0, "status": "CLEAN", "text_domain": "علمی"}], **_kw(paths)
                )
            self.assertIn("DUPLICATE_SENTENCE_TEXT", str(ctx.exception))

    def test_missing_reason_and_already_processed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            prepare_clean_batch(batch_size=5, **_kw(paths))
            items = json.loads((paths["staging_dir"] / "batch_001_input.json").read_text(encoding="utf-8"))["items"]
            sid0 = items[0]["sentence_id"]
            build_and_append_clean_microbatch(
                "batch_001", [{"sentence_id": sid0, "status": "CLEAN", "text_domain": "علمی"}], **_kw(paths)
            )
            with self.assertRaises(ValueError) as ctx:
                build_and_append_clean_microbatch(
                    "batch_001", [{"sentence_id": sid0, "status": "CLEAN", "text_domain": "علمی"}], **_kw(paths)
                )
            self.assertIn("ALREADY_PROCESSED", str(ctx.exception))

    def test_review_summary_contains_flagged_domains_and_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            prepare_clean_batch(batch_size=5, **_kw(paths))
            items = json.loads((paths["staging_dir"] / "batch_001_input.json").read_text(encoding="utf-8"))["items"]
            decisions = [
                {"sentence_id": items[0]["sentence_id"], "status": "CLEAN", "text_domain": "علمی"},
                {"sentence_id": items[1]["sentence_id"], "status": "FLAGGED_DIRTY_SOURCE", "flag_reason": "خطای نگارشی"},
            ]
            build_and_append_clean_microbatch("batch_001", decisions, **_kw(paths))
            res = finalize_clean_batch_summary("batch_001", **_batch_kw(paths))
            md = Path(res["review_summary_path"]).read_text(encoding="utf-8")
            self.assertIn("Confirmed Clean Records", md)
            self.assertIn("خطای نگارشی", md)
            self.assertIn("| Text Domain | Count |", md)
            self.assertIn("| علمی | 1 |", md)
            self.assertIn("Projected Clean Share After Commit", md)
            self.assertEqual(res["clean_count"], 1)
            self.assertEqual(res["flagged_count"], 1)
            self.assertEqual(res["projected_clean_percentage"], 50.0)


class TestCleanSamplesCommitAndGuards(unittest.TestCase):
    def _prepare_all_clean(self, paths: dict[str, Path]) -> dict:
        prepare_clean_batch(batch_size=5, **_kw(paths))
        items = json.loads((paths["staging_dir"] / "batch_001_input.json").read_text(encoding="utf-8"))["items"]
        decisions = [
            {"sentence_id": it["sentence_id"], "status": "CLEAN", "text_domain": "علمی"}
            for it in items
        ]
        return build_and_append_clean_microbatch("batch_001", decisions, **_kw(paths))

    def test_commit_requires_approval_and_revalidates_manual_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            self._prepare_all_clean(paths)
            before_dataset = paths["dataset_path"].read_bytes()
            before_counts = paths["counts_path"].read_bytes()

            with self.assertRaises(PermissionError):
                commit_clean_batch("batch_001", user_approved=False, **_commit_kw(paths))
            self.assertEqual(paths["dataset_path"].read_bytes(), before_dataset)
            self.assertEqual(paths["counts_path"].read_bytes(), before_counts)

            staging_path = paths["staging_dir"] / "batch_001_staging.json"
            good_text = staging_path.read_text(encoding="utf-8")
            records = json.loads(good_text)
            broken = [dict(r) for r in records]
            broken[0]["incorrect_text"] = broken[0]["incorrect_text"] + " تغییر"
            staging_path.write_text(json.dumps(broken, ensure_ascii=False, indent=4), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                commit_clean_batch("batch_001", user_approved=True, **_commit_kw(paths))
            self.assertIn("TEXT_IDENTITY_VIOLATION", str(ctx.exception))
            self.assertEqual(paths["dataset_path"].read_bytes(), before_dataset)
            self.assertEqual(paths["counts_path"].read_bytes(), before_counts)

            staging_path.write_text(good_text, encoding="utf-8")
            res = commit_clean_batch("batch_001", user_approved=True, **_commit_kw(paths))
            self.assertEqual(res["committed_records_count"], 5)
            self.assertEqual(res["new_dataset_count"], 6)
            self.assertEqual(res["clean_records_total"], 5)
            self.assertEqual(res["errorful_records_total"], 1)
            self.assertTrue(Path(res["dataset_backup_path"]).exists())
            self.assertEqual(paths["counts_path"].read_bytes(), before_counts)

            state = json.loads(paths["state_path"].read_text(encoding="utf-8"))
            self.assertEqual(state["batches"]["batch_001"]["status"], "committed")
            self.assertEqual(state["batches"]["batch_001"]["mode"], "clean_samples")
            stats = state["clean_samples_stats"]
            self.assertEqual(stats["total_records"], 6)
            self.assertEqual(stats["total_clean_records"], 5)
            self.assertEqual(stats["total_errorful_records"], 1)
            self.assertAlmostEqual(stats["clean_percentage"], 83.33, places=2)
            self.assertEqual(stats["text_domain_distribution"]["علمی"], 6)
            self.assertEqual(state["clean_source_state"]["last_source_file"], "Cleaned_0002.json")
            self.assertIn("batch_001", state["committed_batches"])

            summary_file = paths["dataset_path"].parent / "dataset_summary.json"
            self.assertEqual(res["summary_path"], str(summary_file))
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
            self.assertEqual(summary["overview"]["total_sentences"], 6)
            self.assertEqual(summary["overview"]["error_free_sentences"], 5)

            with self.assertRaises(RuntimeError):
                commit_clean_batch("batch_001", user_approved=True, **_commit_kw(paths))

    def test_summary_failure_after_clean_commit_is_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            self._prepare_all_clean(paths)
            locked = paths["root"] / "locked_summary"
            locked.mkdir()
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                res = commit_clean_batch("batch_001", user_approved=True, summary_path=locked, **_commit_kw(paths))
            self.assertIsNone(res["summary_path"])
            self.assertIsNotNone(res["summary_error"])
            self.assertEqual(res["new_dataset_count"], 6)
            self.assertIn("WARNING", buf.getvalue())
            self.assertEqual(len(json.loads(paths["dataset_path"].read_text(encoding="utf-8"))), 6)

    def test_error_mode_commands_reject_clean_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = _seed(Path(tmp))
            prepare_clean_batch(batch_size=5, **_kw(paths))
            before_dataset = paths["dataset_path"].read_bytes()
            before_state = paths["state_path"].read_bytes()
            before_counts = paths["counts_path"].read_bytes()

            with self.assertRaises(ValueError) as ctx:
                get_next_error_microbatch(
                    "batch_001", size=15, staging_dir=paths["staging_dir"], state_path=paths["state_path"]
                )
            self.assertIn("clean", str(ctx.exception).lower())
            with self.assertRaises(ValueError):
                validate_gen_microbatch(
                    "batch_001",
                    [{"sentence_id": "x"}],
                    staging_dir=paths["staging_dir"],
                    state_path=paths["state_path"],
                )
            with self.assertRaises(ValueError):
                commit_generation_batch(
                    "batch_001",
                    user_approved=True,
                    staging_dir=paths["staging_dir"],
                    dataset_path=paths["dataset_path"],
                    counts_path=paths["counts_path"],
                    state_path=paths["state_path"],
                    backups_dir=paths["backups_dir"],
                )
            self.assertEqual(paths["dataset_path"].read_bytes(), before_dataset)
            self.assertEqual(paths["state_path"].read_bytes(), before_state)
            self.assertEqual(paths["counts_path"].read_bytes(), before_counts)


if __name__ == "__main__":
    unittest.main()
