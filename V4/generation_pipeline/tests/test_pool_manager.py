"""Unit tests for Phase 1 raw pool extraction, cleansing validation, top-up, diff, and lock gate."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from generation_pipeline.core.config import (
    POOL_STATUS_IN_PROGRESS,
    POOL_STATUS_LOCKED_CLEAN,
    POOL_STATUS_READY_FOR_REVIEW,
)
from generation_pipeline.core.pool_manager import (
    extract_raw_pool,
    generate_pool_diff,
    get_unprocessed_raw_candidates,
    lock_pool,
    topup_pool,
    validate_clean_microbatch,
)


def _write_dataset(path: Path, sentences: list[str]) -> None:
    records = [
        {
            "incorrect_text": s.replace("است.", "اسد."),
            "correct_text": s,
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
        for s in sentences
    ]
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


class TestPhase1PoolManager(unittest.TestCase):
    def test_extract_dedup_low_source_unconsumed_guard_and_topup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "Raw_Dataset"
            raw_dir.mkdir()
            cleaned_dir = root / "Cleaned_Pool"
            dataset_path = root / "final_dataset_in_V4.json"
            state_path = root / "pipeline_state.json"

            _write_dataset(dataset_path, ["این پژوهش نشان می‌دهد که الگوریتم جدید کارآمد است."])

            raw_articles = [
                {
                    "id": "1",
                    "title": "مقالهٔ اول",
                    "sentences": [
                        "این پژوهش نشان مي دهد که الگوریتم جدید کارآمد است.",  # duplicate (after ي/whitespace norm? exact space diffs -> test identical raw)
                        "این پژوهش نشان می‌دهد که الگوریتم جدید کارآمد است.",  # exact duplicate of dataset
                        "رده‌ها: تاریخ ایران | [[الگو]]",  # boilerplate -> filtered
                        "كوتاه",  # short fragment -> filtered
                        "این كتاب و مقاله علمي درباره ساختار داده است.",  # Arabic kaf/yeh -> normalized
                        "تحلیل داده‌های آماری در این مطالعه دقیق انجام شده است.",
                        "ساختار شبکه عصبی در پردازش زبان فارسی بسیار مؤثر است.",
                        "ارزیابی روش پیشنهادی بر روی پیکره استاندارد انجام شد.",
                    ],
                }
            ]
            (raw_dir / "part_0001.json").write_text(
                json.dumps(raw_articles, ensure_ascii=False), encoding="utf-8"
            )

            # Request pool_size=4 first (4 valid sentences exist after skipping duplicate + boilerplate + short)
            # Wait: notice sentence 0 had 'مي دهد' without ZWNJ so normalize_key != 'می‌دهد', so 5 valid exist!
            res = extract_raw_pool(
                pool_size=3,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertEqual(res["pool_id"], "pool_001")
            self.assertEqual(res["extracted_count"], 3)
            self.assertFalse(res["low_source_warning"])

            raw_items = json.loads((cleaned_dir / "pool_001_raw_input.json").read_text(encoding="utf-8"))
            self.assertIn("کتاب", raw_items[1]["raw_text"])  # Arabic kaf normalized

            # Unconsumed pool guard blocks creating pool_002 unless force=True
            with self.assertRaises(RuntimeError):
                extract_raw_pool(
                    pool_size=2,
                    raw_dir=raw_dir,
                    cleaned_pool_dir=cleaned_dir,
                    dataset_path=dataset_path,
                    state_path=state_path,
                )

            # Force extraction of remaining (< pool_size) triggers low_source_warning
            res2 = extract_raw_pool(
                pool_size=10,
                force=True,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertTrue(res2["low_source_warning"])
            self.assertEqual(res2["extracted_count"], 2)

            # Now simulate DROP on pool_001 leaving deficit=1 -> topup fails to find more (exhausted)
            # Wait: test fresh topup deficit calculation on pool_001 if 1 unseen remains
            (raw_dir / "part_0002.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "2",
                            "title": "مقالهٔ دوم",
                            "sentences": [
                                "مدل‌های زبانی برای تحلیل متون دانشگاهی توسعه یافته‌اند.",
                            ],
                        }
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            validate_clean_microbatch(
                "pool_001",
                [
                    {
                        "sentence_id": "P001-S0001",
                        "action": "EDITED",
                        "clean_text": "این پژوهش نشان می‌دهد که الگوریتم جدید کارآمد است و دقت بالاتری دارد.",
                        "reason": "تکمیل نیم‌فاصله و ارتقای علمی",
                    },
                    {
                        "sentence_id": "P001-S0002",
                        "action": "DROP",
                        "reason": "نیازمند بازنویسی کامل",
                    },
                    {
                        "sentence_id": "P001-S0003",
                        "action": "KEEP",
                    },
                ],
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            top_res = topup_pool(
                "pool_001",
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertEqual(top_res["deficit_needed"], 1)
            self.assertEqual(top_res["added_count"], 1)
            self.assertEqual(len(get_unprocessed_raw_candidates("pool_001", cleaned_dir)), 1)

    def test_validate_clean_microbatch_rejects_orthography_tanween_and_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "Raw_Dataset"
            raw_dir.mkdir()
            cleaned_dir = root / "Cleaned_Pool"
            dataset_path = root / "final_dataset_in_V4.json"
            state_path = root / "pipeline_state.json"

            existing_clean = "داده‌های پژوهشی با دقت بالا بررسی می‌شوند."
            _write_dataset(dataset_path, [existing_clean])

            (raw_dir / "part_0001.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "10",
                            "title": "آزمون",
                            "sentences": [
                                "این روش علمی نتایج دقیقی را در تحلیل متون ارائه می‌دهد.",
                                "نتایج این آزمایش برای ارزیابی مدل بسیار ارزشمند است.",
                                "پژوهشگران روش جدید را روی داده‌های واقعی بررسی کردند.",
                                "ساختار الگوریتم پیشنهادی در این مقاله تحلیل شده است.",
                            ],
                        }
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            extract_raw_pool(
                pool_size=4,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )

            # Reject stray Arabic char / tanween / broken ZWNJ / prohibited -at / duplicate
            bad_cases = [
                ("P001-S0001", "این روش علمي نتایج دقیقی دارد.", "عربی"),
                ("P001-S0001", "این روش قطعاً نتایج دقیقی دارد.", "تنوین"),
                ("P001-S0001", "این روش می شود نتایج دقیقی داشته باشد.", "نیم‌فاصله"),
                ("P001-S0001", "مقالات علمی این حوزه بسیار دقیق هستند.", "جمع ممنوع"),
                ("P001-S0001", existing_clean, "تکراری"),
            ]
            for sid, bad_text, why in bad_cases:
                with self.assertRaises(ValueError, msg=f"Should reject {why}"):
                    validate_clean_microbatch(
                        "pool_001",
                        [{"sentence_id": sid, "action": "EDITED", "clean_text": bad_text, "reason": "test"}],
                        cleaned_pool_dir=cleaned_dir,
                        dataset_path=dataset_path,
                        state_path=state_path,
                    )

            # Confirm clean json remains empty after rejected microbatches
            self.assertEqual(json.loads((cleaned_dir / "pool_001_clean.json").read_text(encoding="utf-8")), [])

            # Resume capability: validate 2 first, check remaining == 2
            res_part = validate_clean_microbatch(
                "pool_001",
                [
                    {"sentence_id": "P001-S0001", "action": "KEEP"},
                    {
                        "sentence_id": "P001-S0002",
                        "action": "EDITED",
                        "clean_text": "نتایج این آزمایش برای ارزیابی دقیق مدل پژوهشی ارزشمند است.",
                        "reason": "ارتقا به لحن مقالهٔ پژوهشی",
                    },
                ],
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertEqual(res_part["status"], POOL_STATUS_IN_PROGRESS)
            remaining = get_unprocessed_raw_candidates("pool_001", cleaned_dir)
            self.assertEqual([r["sentence_id"] for r in remaining], ["P001-S0003", "P001-S0004"])

    def test_pool_diff_50_sample_and_lock_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "Raw_Dataset"
            raw_dir.mkdir()
            cleaned_dir = root / "Cleaned_Pool"
            dataset_path = root / "final_dataset_in_V4.json"
            state_path = root / "pipeline_state.json"

            _write_dataset(dataset_path, ["این یک جملهٔ پایهٔ آزمایشی در دیتاست قبلی است."])

            sentences = [
                f"بررسی علمی شماره {idx} نشان می‌دهد که این سامانه عملکرد پایداری دارد."
                for idx in range(1, 56)
            ]
            (raw_dir / "part_0001.json").write_text(
                json.dumps([{"id": "20", "title": "پنجاه و پنج", "sentences": sentences}], ensure_ascii=False),
                encoding="utf-8",
            )

            extract_raw_pool(
                pool_size=55,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            items = [
                {
                    "sentence_id": f"P001-S{i:04d}",
                    "action": "EDITED" if i == 1 else ("DROP" if i == 2 else "KEEP"),
                    **(
                        {
                            "clean_text": "تحلیل علمی شماره ۱ نشان می‌دهد که این سامانه عملکردی بسیار پایدار دارد.",
                            "reason": "ارتقای واژگانی به لحن مقالهٔ پژوهشی",
                        }
                        if i == 1
                        else ({"reason": "حذف برای آزمایش گزارش"} if i == 2 else {})
                    ),
                }
                for i in range(1, 56)
            ]
            validate_clean_microbatch(
                "pool_001",
                items,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )

            diff_res = generate_pool_diff(
                "pool_001",
                seed=7,
                cleaned_pool_dir=cleaned_dir,
                state_path=state_path,
            )
            self.assertEqual(diff_res["clean_count"], 54)
            self.assertEqual(diff_res["sample_count"], 50)
            diff_text = Path(diff_res["diff_path"]).read_text(encoding="utf-8")
            self.assertIn("## All EDITED Sentences (1)", diff_text)
            self.assertIn("## All DROP Sentences (1)", diff_text)
            self.assertIn("## Random Clean Sample (50 sentences", diff_text)

            # Lock fails without approval
            with self.assertRaises(PermissionError):
                lock_pool(
                    "pool_001",
                    user_approved=False,
                    raw_dir=raw_dir,
                    cleaned_pool_dir=cleaned_dir,
                    dataset_path=dataset_path,
                    state_path=state_path,
                )

            # Lock fails below 55 target without allow_partial_exhausted
            with self.assertRaises(ValueError):
                lock_pool(
                    "pool_001",
                    user_approved=True,
                    allow_partial_exhausted=False,
                    raw_dir=raw_dir,
                    cleaned_pool_dir=cleaned_dir,
                    dataset_path=dataset_path,
                    state_path=state_path,
                )

            # Lock succeeds when raw_dir exhausted + allow_partial_exhausted=True
            lock_res = lock_pool(
                "pool_001",
                user_approved=True,
                allow_partial_exhausted=True,
                raw_dir=raw_dir,
                cleaned_pool_dir=cleaned_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertEqual(lock_res["status"], POOL_STATUS_LOCKED_CLEAN)


if __name__ == "__main__":
    unittest.main()
