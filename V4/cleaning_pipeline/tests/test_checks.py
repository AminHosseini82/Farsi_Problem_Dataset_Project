"""Unit tests for deterministic checks in cleaning_pipeline.core.checks."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.checks import (
    audit_single_record,
    check_strict_persian_orthography,
    normalize_key,
    reconstruct_correct_text,
)
from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY


def _valid_record() -> dict:
    return {
        "incorrect_text": "این پژوهش بر اساس داده‌های عینی انجام شُد.",
        "correct_text": "این پژوهش بر اساس داده‌های عینی انجام شد.",
        "errors": [
            {
                "incorrect_phrase": "شُد",
                "correct_phrase": "شد",
                "error_category": CANONICAL_ERROR_CATEGORY,
                "error_subcategory": "حرکت‌گذاری نادرست یا غیرضروری",
                "explanation": "در واژهٔ «شُد» حرکت ضمه غیرضروری است و باید «شد» نوشته شود.",
            }
        ],
        "text_domain": "پژوهش",
        "language": "Persian",
    }


class TestChecks(unittest.TestCase):
    def test_clean_record_passes_with_zero_issues(self) -> None:
        issues = audit_single_record(_valid_record())
        self.assertEqual(issues, [])

    def test_normalize_key_folds_kaf_yeh_only(self) -> None:
        self.assertEqual(normalize_key("كتاب  عربي"), "کتاب عربی")
        self.assertNotEqual(normalize_key("نعمت"), normalize_key("نعمة"))
        self.assertNotEqual(normalize_key("می‌روم"), normalize_key("میروم"))

    def test_reconstruct_detects_unsynchronized_edit(self) -> None:
        rec = _valid_record()
        rec["correct_text"] = "این پژوهش بر اساس داده‌های علمی انجام شد."
        issues = audit_single_record(rec)
        codes = {i["code"] for i in issues}
        self.assertIn("reconstruction_mismatch", codes)

    def test_detects_forbidden_arabic_chars_in_correct_text(self) -> None:
        rec = _valid_record()
        rec["incorrect_text"] = "این كتاب شُد."
        rec["correct_text"] = "این كتاب شد."
        issues = audit_single_record(rec)
        codes = {i["code"] for i in issues}
        self.assertIn("forbidden_char", codes)

    def test_detects_explanation_letter_mismatch_and_latin_noise(self) -> None:
        rec = _valid_record()
        rec["errors"][0]["explanation"] = "حرف «ذ» اشتباه است; باید اصلاح شود."
        issues = audit_single_record(rec)
        codes = {i["code"] for i in issues}
        self.assertIn("explanation_letter_mismatch", codes)
        self.assertIn("explanation_latin_or_semicolon_noise", codes)

    def test_detects_boilerplate_and_prohibited_arabic_plural_or_zwnj(self) -> None:
        rec = _valid_record()
        rec["incorrect_text"] = "مقالات علمی به صورت کتابها جستارهای وابسته."
        rec["correct_text"] = "مقالات علمی به صورت کتابها جستارهای وابسته."
        rec["errors"] = [
            {
                "incorrect_phrase": "مقالات",
                "correct_phrase": "مقالات",
                "error_category": CANONICAL_ERROR_CATEGORY,
                "error_subcategory": "جمع بستن واژهٔ فارسی با نشانهٔ عربی",
                "explanation": "جمع فارسی باید با «ها» ساخته شود.",
            }
        ]
        ok, _, _ = reconstruct_correct_text(rec["incorrect_text"], rec["errors"])
        self.assertTrue(ok)
        issues = audit_single_record(rec)
        codes = {i["code"] for i in issues}
        self.assertIn("boilerplate_marker", codes)
        self.assertIn("prohibited_arabic_plural_in_correct", codes)
        self.assertIn("strict_zwnj_orthography", codes)
        self.assertIn("noop_error_phrase", codes)

    def test_allows_valid_tanween_and_arabic_plural_to_persian_repairs(self) -> None:
        rec = _valid_record()
        rec["incorrect_text"] = "این مقالات صرفاً علمی است."
        rec["correct_text"] = "این مقاله‌ها تنها علمی است."
        rec["errors"] = [
            {
                "incorrect_phrase": "مقالات",
                "correct_phrase": "مقاله‌ها",
                "error_category": CANONICAL_ERROR_CATEGORY,
                "error_subcategory": "جمع بستن واژهٔ فارسی با نشانهٔ عربی",
                "explanation": "واژهٔ «مقالات» جمع عربی است و شکل فارسی «مقاله‌ها» درست است.",
            },
            {
                "incorrect_phrase": "صرفاً",
                "correct_phrase": "تنها",
                "error_category": CANONICAL_ERROR_CATEGORY,
                "error_subcategory": "تنوین‌گذاری نادرست ترتیب‌ها و ترکیب‌ها",
                "explanation": "به‌جای قید تنوین‌دار «صرفاً» از قید فارسی «تنها» استفاده می‌شود.",
            },
        ]
        issues = audit_single_record(rec)
        self.assertEqual(issues, [])

    def test_glued_plural_check_exempts_non_plural_words(self) -> None:
        # Non-plural words ending in «ها» must not be flagged
        self.assertEqual(check_strict_persian_orthography("این سها است."), [])
        self.assertEqual(check_strict_persian_orthography("او تنها آمد."), [])
        # True glued plurals without ZWNJ must still be flagged
        for word in ("کتابها", "درگیریها", "مقامها"):
            issues = check_strict_persian_orthography(f"این {word} مهم است.")
            self.assertTrue(
                any("glued plural" in i["detail"] for i in issues),
                msg=f"expected glued-plural issue for {word!r}, got {issues}",
            )


if __name__ == "__main__":
    unittest.main()
