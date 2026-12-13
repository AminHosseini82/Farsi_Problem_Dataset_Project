"""Unit tests for Phase 2 LOCKED_CLEAN gate, cap-20 limits, and error-injection staging."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from generation_pipeline.core.config import POOL_STATUS_LOCKED_CLEAN, POOL_STATUS_READY_FOR_REVIEW
from generation_pipeline.core.state import compute_raw_hash, load_or_init_pipeline_state, save_pipeline_state
from generation_pipeline.core.staging_engine import (
    check_phrase_limits,
    prepare_generation_batch,
    validate_gen_microbatch,
)


def _lock_pool_fixture(pool_id: str, state_path: Path, **_: object) -> None:
    state = load_or_init_pipeline_state(state_path)
    state["pools"][pool_id]["status"] = POOL_STATUS_LOCKED_CLEAN
    save_pipeline_state(state, state_path)


def _setup_locked_pool(root: Path, sentences: list[str]) -> tuple[Path, Path, Path, Path, Path, Path]:
    raw_dir = root / "Raw_Dataset"
    raw_dir.mkdir(parents=True, exist_ok=True)
    cleaned_dir = root / "Cleaned_Pool"
    staging_dir = root / "Staging"
    dataset_path = root / "final_dataset_in_V4.json"
    counts_path = root / "old_data_error_phrase_counts.json"
    state_path = root / "pipeline_state.json"

    dataset_path.write_text(
        json.dumps(
            [
                {
                    "incorrect_text": "این پژوهش دقیق اسد.",
                    "correct_text": "این پژوهش دقیق است.",
                    "errors": [
                        {
                            "incorrect_phrase": "اسد",
                            "correct_phrase": "است",
                            "error_category": CANONICAL_ERROR_CATEGORY,
                            "error_subcategory": "غلط املایی متداول",
                            "explanation": "واژهٔ «اسد» نادرست است و صورت درست «است» می‌باشد.",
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
            [
                {"incorrect_phrase": "بیست‌تایی", "correct_phrase": "بیست", "count": 20},
                {"incorrect_phrase": "نوزده‌تایی", "correct_phrase": "نوزده", "count": 19},
                {"incorrect_phrase": "نوزده‌تایی", "correct_phrase": "دیگر", "count": 3},
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    cleaned_dir.mkdir(parents=True, exist_ok=True)
    clean_records = [
        {
            "sentence_id": f"P001-S{i:04d}",
            "action": "KEEP",
            "clean_text": s,
            "correct_text": s,
            "raw_text": s,
            "raw_hash": compute_raw_hash(s),
            "source_title": "آزمون",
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
        "status": POOL_STATUS_READY_FOR_REVIEW,
        "clean_count": len(clean_records),
        "remaining_clean_count": len(clean_records),
        "consumed_sentence_ids": [],
    }
    save_pipeline_state(state, state_path)
    return raw_dir, cleaned_dir, staging_dir, dataset_path, counts_path, state_path


class TestPhase2StagingEngine(unittest.TestCase):
    def test_prepare_batch_fails_on_unlocked_pool_and_succeeds_when_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentences = [
                f"تحلیل علمی شماره {idx} نشان می‌دهد که سیستم عملکرد پایداری دارد."
                for idx in range(1, 6)
            ]
            raw_dir, cleaned_dir, staging_dir, dataset_path, _, state_path = _setup_locked_pool(root, sentences)

            # Pool is READY_FOR_REVIEW (not LOCKED_CLEAN) -> must fail cleanly
            with self.assertRaises(RuntimeError):
                prepare_generation_batch(
                    "pool_001",
                    batch_size=3,
                    cleaned_pool_dir=cleaned_dir,
                    staging_dir=staging_dir,
                    dataset_path=dataset_path,
                    state_path=state_path,
                )
            self.assertFalse(staging_dir.exists())

            _lock_pool_fixture(
                "pool_001",
                user_approved=True,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            res = prepare_generation_batch(
                "pool_001",
                batch_size=3,
                cleaned_pool_dir=cleaned_dir,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertEqual(res["batch_id"], "batch_001")
            self.assertEqual(res["sliced_count"], 3)
            self.assertTrue((staging_dir / "batch_001_input.json").exists())
            priorities = json.loads((staging_dir / "batch_001_priorities.json").read_text(encoding="utf-8"))
            self.assertEqual(len(priorities["subcategories_ascending_priority"]), 14)

    def test_check_phrase_limits_cap_20_and_19_once_then_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentences = ["این بررسی علمی با دقت فراوان در آزمایشگاه انجام شده است."]
            raw_dir, cleaned_dir, staging_dir, dataset_path, counts_path, state_path = _setup_locked_pool(
                root, sentences
            )
            _lock_pool_fixture(
                "pool_001",
                user_approved=True,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            prepare_generation_batch(
                "pool_001",
                batch_size=1,
                cleaned_pool_dir=cleaned_dir,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )

            check = check_phrase_limits(
                "batch_001",
                [
                    {"incorrect_phrase": "بیست‌تایی", "correct_phrase": "بیست"},
                    {"incorrect_phrase": "نوزده‌تایی", "correct_phrase": "نوزده"},
                    {"incorrect_phrase": "نوزده‌تایی", "correct_phrase": "نوزده"},
                ],
                staging_dir=staging_dir,
                counts_path=counts_path,
            )
            self.assertEqual(check["results"][0]["status"], "REJECTED")
            self.assertEqual(check["results"][0]["reason"], "limit_exceeded")
            self.assertEqual(check["results"][1]["status"], "ACCEPTED")
            self.assertEqual(check["results"][1]["projected_pair_count"], 20)
            self.assertEqual(check["results"][1]["cumulative_incorrect_phrase_total"], 23)  # 19+3+1
            self.assertEqual(check["results"][2]["status"], "REJECTED")

    def test_validate_gen_microbatch_failure_codes_defer_and_checkpointing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fp_path = root / "forbidden_false_positives.json"
            fp_path.write_text(
                json.dumps(
                    {
                        "disallowed_pairs": [
                            {"incorrect_phrase": "دربارهٔ", "correct_phrase": "درباره", "reason": "false positive"}
                        ],
                        "forbidden_correct_substrings": ["\u064a", "\u064b"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            sentences = [
                "این پژوهش درباره ساختار نوزده مدل علمی انجام شده است.",
                "تحلیل نهایی داده‌ها برای ارزیابی دقیق نوزده مدل کافی است.",
                "این گزارهٔ کوتاه برای سایر دسته‌های خطا مناسب‌تر است.",
            ]
            raw_dir, cleaned_dir, staging_dir, dataset_path, counts_path, state_path = _setup_locked_pool(
                root, sentences
            )
            _lock_pool_fixture(
                "pool_001",
                user_approved=True,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            prepare_generation_batch(
                "pool_001",
                batch_size=3,
                cleaned_pool_dir=cleaned_dir,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )

            # 1) Immutable correct_text violation
            with self.assertRaises(ValueError) as ctx:
                validate_gen_microbatch(
                    "batch_001",
                    [
                        {
                            "sentence_id": "P001-S0001",
                            "incorrect_text": "این پژوهش درباره ساختار بیست‌تایی مدل علمی انجام شده است.",
                            "correct_text": "این پژوهش درباره ساختار بیست مدل علمی تغییر یافته است.",
                            "errors": [
                                {
                                    "error_category": CANONICAL_ERROR_CATEGORY,
                                    "error_subcategory": "غلط املایی متداول",
                                    "incorrect_phrase": "بیست‌تایی",
                                    "correct_phrase": "بیست",
                                    "explanation": "عبارت «بیست» درست است.",
                                }
                            ],
                        }
                    ],
                    staging_dir=staging_dir,
                    counts_path=counts_path,
                    fp_path=fp_path,
                    deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                    state_path=state_path,
                )
            self.assertIn("IMMUTABLE_CORRECT_TEXT_VIOLATION", str(ctx.exception))

            # 2) Empty errors rejected without decision='DEFER'
            with self.assertRaises(ValueError) as ctx:
                validate_gen_microbatch(
                    "batch_001",
                    [
                        {
                            "sentence_id": "P001-S0002",
                            "incorrect_text": sentences[1],
                            "correct_text": sentences[1],
                            "errors": [],
                        }
                    ],
                    staging_dir=staging_dir,
                    counts_path=counts_path,
                    fp_path=fp_path,
                    deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                    state_path=state_path,
                )
            self.assertIn("EMPTY_ERRORS_FORBIDDEN", str(ctx.exception))

            # 3a) Invalid subcategory
            with self.assertRaises(ValueError) as ctx:
                validate_gen_microbatch(
                    "batch_001",
                    [
                        {
                            "sentence_id": "P001-S0001",
                            "incorrect_text": "این پژوهش درباره ساختار نوزده مدل علمی انجام شده است.",
                            "correct_text": sentences[0],
                            "errors": [
                                {
                                    "error_category": CANONICAL_ERROR_CATEGORY,
                                    "error_subcategory": "زیرشاخهٔ نامعتبر",
                                    "incorrect_phrase": "نوزده",
                                    "correct_phrase": "هجده",
                                    "explanation": "تغییر آزمایشی.",
                                }
                            ],
                        }
                    ],
                    staging_dir=staging_dir,
                    counts_path=counts_path,
                    fp_path=fp_path,
                    deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                    state_path=state_path,
                )
            self.assertIn("INVALID_ERROR_SUBCATEGORY", str(ctx.exception))

            # 3b) Explanation letter mismatch + false positive
            with self.assertRaises(ValueError) as ctx:
                validate_gen_microbatch(
                    "batch_001",
                    [
                        {
                            "sentence_id": "P001-S0001",
                            "incorrect_text": "این پژوهش دربارهٔ ساختار نوزده مدل علمی انجام شده است.",
                            "correct_text": sentences[0],
                            "errors": [
                                {
                                    "error_category": CANONICAL_ERROR_CATEGORY,
                                    "error_subcategory": "غلط املایی متداول",
                                    "incorrect_phrase": "دربارهٔ",
                                    "correct_phrase": "درباره",
                                    "explanation": "حرف «ض» در واژه اشتباه است.",  # letter mismatch
                                }
                            ],
                        }
                    ],
                    staging_dir=staging_dir,
                    counts_path=counts_path,
                    fp_path=fp_path,
                    deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                    state_path=state_path,
                )
            self.assertIn("FORBIDDEN_FALSE_POSITIVE", str(ctx.exception))
            self.assertIn("EXPLANATION_LETTER_MISMATCH", str(ctx.exception))

            # 4) Valid micro-batch 1: uses 19->20 once and DEFERs S0003
            res1 = validate_gen_microbatch(
                "batch_001",
                [
                    {
                        "sentence_id": "P001-S0001",
                        "style": "realistic",
                        "incorrect_text": "این پژوهش درباره ساختار نوزده‌تایی مدل علمی انجام شده است.",
                        "correct_text": sentences[0],
                        "errors": [
                            {
                                "error_category": CANONICAL_ERROR_CATEGORY,
                                "error_subcategory": "غلط املایی متداول",
                                "incorrect_phrase": "نوزده‌تایی",
                                "correct_phrase": "نوزده",
                                "explanation": "صورت درست در متن پژوهشی «نوزده» است نه «نوزده‌تایی».",
                            }
                        ],
                    },
                    {
                        "sentence_id": "P001-S0003",
                        "decision": "DEFER",
                        "reason": "مناسب دسته‌های نگارشی",
                    },
                ],
                staging_dir=staging_dir,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
            )
            self.assertEqual(res1["status"], "partial")
            self.assertEqual(res1["staged_count"], 1)
            self.assertEqual(res1["deferred_count"], 1)
            deferred_list = json.loads(
                (staging_dir / "deferred_for_other_categories.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(deferred_list), 1)

            # 5) Micro-batch 2 trying to reuse (نوزده‌تایی, نوزده) -> CAP_20_EXCEEDED
            with self.assertRaises(ValueError) as ctx:
                validate_gen_microbatch(
                    "batch_001",
                    [
                        {
                            "sentence_id": "P001-S0002",
                            "incorrect_text": "تحلیل نهایی داده‌ها برای ارزیابی دقیق نوزده‌تایی مدل کافی است.",
                            "correct_text": sentences[1],
                            "errors": [
                                {
                                    "error_category": CANONICAL_ERROR_CATEGORY,
                                    "error_subcategory": "غلط املایی متداول",
                                    "incorrect_phrase": "نوزده‌تایی",
                                    "correct_phrase": "نوزده",
                                    "explanation": "واژهٔ «نوزده» درست است.",
                                }
                            ],
                        }
                    ],
                    staging_dir=staging_dir,
                    counts_path=counts_path,
                    fp_path=fp_path,
                    deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                    state_path=state_path,
                )
            self.assertIn("CAP_20_EXCEEDED", str(ctx.exception))

            # Clean valid checkpoint completes batch cleanly with realistic + edge_case ~80/20 tracking:
            res2 = validate_gen_microbatch(
                "batch_001",
                [
                    {
                        "sentence_id": "P001-S0002",
                        "style": "edge_case",
                        "incorrect_text": "تحلیل نهای داده‌ها برای ارزیابی دقیق نوزده مدل کافی است.",
                        "correct_text": sentences[1],
                        "errors": [
                            {
                                "error_category": CANONICAL_ERROR_CATEGORY,
                                "error_subcategory": "غلط املایی متداول",
                                "incorrect_phrase": "نهای",
                                "correct_phrase": "نهایی",
                                "explanation": "در واژهٔ «نهای»، یک حرف «ی» افتاده است و صورت درست «نهایی» است.",
                            }
                        ],
                    }
                ],
                staging_dir=staging_dir,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
            )
            self.assertEqual(res2["status"], "staged")
            self.assertEqual(res2["staged_count"], 2)
            staged_data = json.loads((staging_dir / "batch_001_staging.json").read_text(encoding="utf-8"))
            self.assertEqual(len(staged_data), 2)
            self.assertEqual(set(staged_data[0].keys()), {"incorrect_text", "correct_text", "errors", "text_domain", "language"})


if __name__ == "__main__":
    unittest.main()
