"""Path contracts, constants, and formatting rules for V4 cleaning_pipeline."""

from pathlib import Path

V4_ROOT = Path(__file__).resolve().parents[2]
DATASET_FINAL_DIR = V4_ROOT / "dataset_final"

FINAL_DATASET_PATH = DATASET_FINAL_DIR / "final_dataset_in_V4.json"
PHRASE_COUNTS_PATH = DATASET_FINAL_DIR / "old_data_error_phrase_counts.json"
THE_OLD_DATA_DIR = DATASET_FINAL_DIR / "the_old_data"
GENERATED_DATASET_PATH = V4_ROOT / "academic_cleaned" / "generated_errors_dataset.json"

AI_MEMORY_DIR = DATASET_FINAL_DIR / "AI_Memory"
CLEANING_DIR = AI_MEMORY_DIR / "cleaning"
CLEANING_STATE_PATH = AI_MEMORY_DIR / "cleaning_state.json"
AUDIT_REPORT_PATH = CLEANING_DIR / "audit_report.json"
DROPPED_ARCHIVE_PATH = CLEANING_DIR / "dropped_records_archive.json"
BACKUPS_DIR = AI_MEMORY_DIR / "backups"

REQUIRED_RECORD_KEYS = (
    "incorrect_text",
    "correct_text",
    "errors",
    "text_domain",
    "language",
)
REQUIRED_ERROR_KEYS = (
    "incorrect_phrase",
    "correct_phrase",
    "error_category",
    "error_subcategory",
    "explanation",
)
EXPECTED_LANGUAGE = "Persian"
CANONICAL_ERROR_CATEGORY = "اشکالات املایی و واژگانی"

CANONICAL_SUBCATEGORIES = frozenset(
    {
        "تشدیدگذاری نادرست یا غیرضروری",
        "تنوین‌گذاری نادرست ترتیب‌ها و ترکیب‌ها",
        "تنوین‌گذاری واژهٔ فارسی",
        "جمع بستن واژهٔ فارسی با نشانهٔ عربی",
        "حرکت‌گذاری نادرست یا غیرضروری",
        "خطای الف مقصوره در واژه‌های عربی",
        "خطای تای گرد در واژه‌های عربی",
        "خطای همزهٔ میانی",
        "خطای همزهٔ پایانی",
        "خطای کرسی همزه",
        "ساخت قید نامأنوس با «به + صفت»",
        "غلط املایی متداول",
        "مغایرت با رسم‌الخط معیار",
        "کاربرد واژهٔ هم‌آوا یا متشابه با معنای نادرست",
    }
)

VALID_ACTIONS = frozenset({"KEEP", "REPAIR", "DROP"})

# Strictly prohibited Arabic -at plurals that should be Persianized in clean text
PROHIBITED_ARABIC_AT_PLURALS = frozenset(
    {
        "مقالات",
        "فعالیتات",
        "کتابات",
        "فیلمات",
        "اسبات",
        "درختات",
        "باغات",
        "گزارشات",
        "پیشنهادات",
        "سفارشات",
        "فرمایشات",
        "نوازشات",
        "گرایشات",
    }
)

# Broader Arabic -at plurals surfaced for human/agent review during pre-audit
REVIEW_ARABIC_AT_PLURALS = PROHIBITED_ARABIC_AT_PLURALS | frozenset(
    {
        "تغییرات",
        "مشکلات",
        "تحقیقات",
        "اقدامات",
        "مشاهدات",
        "محاسبات",
        "اعتراضات",
        "تفکرات",
        "احساسات",
        "نظرات",
        "امکانات",
        "مقامات",
        "محصولات",
        "مؤسسات",
        "مسابقات",
        "تجهیزات",
        "طبقات",
        "امتحانات",
        "حیوانات",
    }
)

BOILERPLATE_MARKERS = (
    "جستارهای وابسته",
    "رده‌ها:",
    "پیوند به بیرون",
    "منابع:",
    "پانویس:",
    "{{",
    "}}",
    "[[",
    "]]",
    "http://",
    "https://",
)

FORBIDDEN_CORRECT_CHARS = {
    "\u064a": "Arabic Yeh (ي)",
    "\u0643": "Arabic Kaf (ك)",
    "\u0629": "Teh Marbuta (ة)",
    "\u0649": "Alef Maksura (ى)",
}
