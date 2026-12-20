# -*- coding: utf-8 -*-
"""Build reference data for focused-candidate-engine (zero tokens).

Outputs (write to AI_Memory):
  - persian_lexicon.txt
  - homophones_map.json
  - common_misspellings_exceptions.json

Sources:
  - hazm data/words.dat (frequency > 0)
  - all words in correct_text of final_dataset_in_V4.json
  - curated seed homophone pairs + a small manual lexicon list

Run: ./.venv/Scripts/python.exe scripts/build_lexicon_resources.py
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

V4_ROOT = Path(__file__).resolve().parents[1]
DATASET_FINAL_DIR = V4_ROOT / "dataset_final"
AI_MEMORY_DIR = DATASET_FINAL_DIR / "AI_Memory"
FINAL_DATASET_PATH = DATASET_FINAL_DIR / "final_dataset_in_V4.json"
LEXICON_PATH = AI_MEMORY_DIR / "persian_lexicon.txt"
HOMOPHONES_PATH = AI_MEMORY_DIR / "homophones_map.json"
EXCEPTIONS_PATH = AI_MEMORY_DIR / "common_misspellings_exceptions.json"

WORD_RE = re.compile(r"[\u0600-\u06FF\u200c]+")
ARABIC_YEH = "\u064a"
ARABIC_KAF = "\u0643"
PERSIAN_YEH = "\u06cc"
PERSIAN_KAF = "\u06a9"

# Equivalence classes used for automatic homophone proposal
SOUND_CLASSES = [
    "سصث",
    "زضذظ",
    "تط",
    "قغ",
    "حه",
]

# Curated homophone / similar pairs (owner reviews before first live batch)
SEED_PAIRS = [
    (("صواب", "ثواب"), {"صواب": "درست و به‌جا", "ثواب": "پاداش نیک"}, "common_80"),
    (("حیات", "حیاط"), {"حیات": "زندگی", "حیاط": "محوطهٔ خانه"}, "common_80"),
    (("خار", "خوار"), {"خار": "تیغ گیاه", "خوار": "پست و بی‌ارزش"}, "common_80"),
    (("غالب", "قالب"), {"غالب": "پیروز و چیره", "قالب": "شکل و الگو"}, "common_80"),
    (("انتساب", "انتصاب"), {"انتساب": "نسبت دادن", "انتصاب": "گمارده شدن به سمت"}, "common_80"),
    (("مطبوع", "متبوع"), {"مطبوع": "خوشایند و چاپ‌شده", "متبوع": "پیروی‌شده"}, "rare_20"),
    (("گذاردن", "گزاردن"), {"گذاردن": "قرار دادن", "گزاردن": "به جا آوردن"}, "common_80"),
    (("قرض", "غرض"), {"قرض": "وام", "غرض": "هدف و انگیزه"}, "common_80"),
    (("قریب", "غریب"), {"قریب": "نزدیک", "غریب": "بیگانه و ناآشنا"}, "common_80"),
    (("قرب", "غرب"), {"قرب": "نزدیکی", "غرب": "سمت باختر"}, "common_80"),
    (("سفر", "صفر"), {"سفر": "سفر و کوچ", "صفر": "هیچ و تهی"}, "common_80"),
    (("صید", "سید"), {"صید": "شکار", "سید": "سرور و بزرگ"}, "common_80"),
    (("سور", "صور"), {"صور": "شیپورها و چهره‌ها", "سور": "مهمانی و دیوار"}, "rare_20"),
    (("ثمر", "سمر"), {"ثمر": "میوه و نتیجه", "سمر": "گفت‌وگوی شبانه"}, "rare_20"),
    (("ذلت", "زلت"), {"ذلت": "خواری", "زلت": "لغزش"}, "rare_20"),
    (("ذره", "زره"), {"ذره": "تکهٔ بسیار ریز", "زره": "پوشش جنگی"}, "common_80"),
    (("ذکی", "زکی"), {"ذکی": "تیزهوش", "زکی": "پاک و پاکیزه"}, "rare_20"),
    (("طور", "تور"), {"طور": "شیوه و کوه طور", "تور": "دام و شبکه"}, "common_80"),
    (("نحر", "نهر"), {"نحر": "سر بریدن", "نهر": "جوی آب"}, "rare_20"),
    (("صلب", "سلب"), {"صلب": "سخت و صلیب", "سلب": "گرفتن و ربودن"}, "rare_20"),
    (("اثاث", "اساس"), {"اثاث": "لوازم خانه", "اساس": "بنیاد و پایه"}, "common_80"),
    (("اثیر", "اسیر"), {"اثیر": "اثر و اتر", "اسیر": "بسته و گرفتار"}, "rare_20"),
    (("صدر", "سدر"), {"صدر": "بالا و سینه", "سدر": "درخت کنار"}, "rare_20"),
    (("طبع", "تبع"), {"طبع": "سرشت و چاپ", "تبع": "پیرو"}, "rare_20"),
    (("خواست", "خاست"), {"خواست": "طلب کردن", "خاست": "برخاستن"}, "common_80"),
    (("خوان", "خان"), {"خوان": "سفره و خواندن", "خان": "کاروان‌سرا و فرمانروا"}, "common_80"),
    (("خورد", "خرد"), {"خورد": "خوراک و خوردن", "خرد": "دانایی و کوچک"}, "common_80"),
    (("منظم", "منضم"), {"منظم": "مرتب و بسامان", "منضم": "پیوسته و افزوده"}, "rare_20"),
    # Curated expansion (focused-batch-follow-ups): natural homophone/similar pairs, owner review pending
    (("حلال", "هلال"), {"حلال": "مجاز و روا", "هلال": "ماه نو"}, "common_80"),
    (("غصه", "قصه"), {"غصه": "اندوه", "قصه": "داستان"}, "common_80"),
    (("غذا", "قضا"), {"غذا": "خوراک", "قضا": "داوری و تقدیر"}, "common_80"),
    (("غول", "قول"), {"غول": "دیو", "قول": "سخن و پیمان"}, "common_80"),
    (("غیر", "قیر"), {"غیر": "جز و دیگر", "قیر": "مادهٔ سیاه"}, "common_80"),
    (("بحر", "بهر"), {"بحر": "دریا", "بهر": "بخش و بهره"}, "common_80"),
    (("سلاح", "صلاح"), {"سلاح": "ابزار جنگ", "صلاح": "شایستگی و مصلحت"}, "common_80"),
    (("اسرار", "اصرار"), {"اسرار": "رازها", "اصرار": "پافشاری"}, "common_80"),
    (("نسب", "نصب"), {"نسب": "خویشاوندی", "نصب": "کارگذاری و برپایی"}, "common_80"),
    (("نثر", "نصر"), {"نثر": "نوشتار عادی", "نصر": "یاری و پیروزی"}, "common_80"),
    (("نذر", "نظر"), {"نذر": "پیمان نیکوکاری", "نظر": "دید و عقیده"}, "common_80"),
    (("نوح", "نوه"), {"نوح": "نام پیامبر", "نوه": "فرزند فرزند"}, "common_80"),
    (("حوا", "هوا"), {"حوا": "همسر آدم", "هوا": "جو و خواست"}, "common_80"),
    (("حرم", "هرم"), {"حرم": "جای مقدس", "هرم": "بنای مخروطی"}, "common_80"),
    (("حول", "هول"), {"حول": "اطراف و دگرگونی", "هول": "ترس و وحشت"}, "common_80"),
    (("حضار", "هزار"), {"حضار": "حاضران", "هزار": "عدد هزار"}, "common_80"),
    (("غله", "قله"), {"غله": "دانهٔ خوراکی", "قله": "نوک کوه"}, "common_80"),
    (("مرز", "مرض"), {"مرز": "کرانه", "مرض": "بیماری"}, "common_80"),
    (("سفت", "صفت"), {"سفت": "سخت", "صفت": "ویژگی"}, "common_80"),
    (("سوت", "صوت"), {"سوت": "صدای دمیدن", "صوت": "آوا"}, "common_80"),
    (("زهر", "ظهر"), {"زهر": "سم", "ظهر": "نیمروز"}, "common_80"),
    (("فرز", "فرض"), {"فرز": "فرزند و کهتر", "فرض": "پندار و واجب"}, "common_80"),
    (("سرفه", "صرفه"), {"سرفه": "بیماری گلو", "صرفه": "سود و پس‌انداز"}, "common_80"),
    (("تراز", "طراز"), {"تراز": "هم‌سطح", "طراز": "شیوه و سبک"}, "common_80"),
    (("منسوب", "منصوب"), {"منسوب": "نسبت‌داده‌شده", "منصوب": "برگماشته"}, "common_80"),
    (("امثال", "امسال"), {"امثال": "مانندها", "امسال": "این سال"}, "common_80"),
    (("احوال", "اهوال"), {"احوال": "حال‌ها", "اهوال": "ترس‌ها"}, "common_80"),
    (("بتن", "بطن"), {"بتن": "مصالح ساختمانی", "بطن": "شکم و درون"}, "common_80"),
    (("مصلح", "مسلح"), {"مصلح": "اصلاح‌گر", "مسلح": "جنگ‌افزاردار"}, "common_80"),
    (("شست", "شصت"), {"شست": "انگشت و دست‌شو", "شصت": "عدد شصت"}, "common_80"),
    (("روزه", "روضه"), {"روزه": "ناشتایی", "روضه": "باغ و مرثیه"}, "common_80"),
    (("حمزه", "همزه"), {"حمزه": "شیر و عموی پیامبر", "همزه": "حرف همزه"}, "common_80"),
    (("پرتغال", "پرتقال"), {"پرتغال": "کشور", "پرتقال": "میوه"}, "common_80"),
    (("صلح", "صله"), {"صلح": "آشتی", "صله": "بخشش و پیوند"}, "common_80"),
    (("عرض", "ارض"), {"عرض": "ارائه و پهنا", "ارض": "زمین"}, "common_80"),
    (("عمل", "امل"), {"عمل": "کار و کردار", "امل": "آرزو"}, "common_80"),
    (("علم", "الم"), {"علم": "دانش", "الم": "درد"}, "common_80"),
    (("عرش", "ارش"), {"عرش": "تخت و آسمان", "ارش": "غرامت"}, "common_80"),
    (("طالب", "غالب"), {"طالب": "خواهان", "غالب": "پیروز و چیره"}, "common_80"),
    (("ادامه", "اداره"), {"ادامه": "پی‌گیری", "اداره": "سازمان و مدیریت"}, "common_80"),
    (("استاد", "استان"), {"استاد": "آموزگار", "استان": "منطقه"}, "common_80"),
    (("قسمت", "قیمت"), {"قسمت": "بخش", "قیمت": "بها"}, "common_80"),
    (("واحد", "وارد"), {"واحد": "یکتا و جزء", "وارد": "درآینده و آشنا"}, "common_80"),
    (("حوزه", "حوضه"), {"حوزه": "قلمرو", "حوضه": "ناحیهٔ آبریز"}, "common_80"),
    (("متمم", "متهم"), {"متمم": "کامل‌کننده", "متهم": "تهمت‌خورده"}, "rare_20"),
    (("منتسب", "منتصب"), {"منتسب": "نسبت‌یافته", "منتصب": "گمارده‌شده"}, "rare_20"),
    (("منتظر", "منظر"), {"منتظر": "چشم‌به‌راه", "منظر": "چشم‌انداز"}, "common_80"),
    (("محضر", "مظهر"), {"محضر": "حضور و دفتر رسمی", "مظهر": "جلوه‌گاه"}, "rare_20"),
    (("قاطع", "قانع"), {"قاطع": "برنده و قطع‌کننده", "قانع": "رضامند"}, "rare_20"),
    (("فقر", "فخر"), {"فقر": "تهیدستی", "فخر": "افتخار"}, "common_80"),
    (("علف", "الف"), {"علف": "گیاه خوراک دام", "الف": "نخستین حرف"}, "rare_20"),
    (("تشویق", "تشویش"), {"تشویق": "برانگیختن", "تشویش": "نگرانی"}, "common_80"),
    (("ضامن", "ضمن"), {"ضامن": "کفیل و تضمین‌کننده", "ضمن": "درون و هنگام"}, "common_80"),
    (("سعد", "سعید"), {"سعد": "خوشبختی و نام", "سعید": "نیک‌بخت"}, "common_80"),
    (("زمان", "ضمان"), {"زمان": "وقت", "ضمان": "تضمین"}, "rare_20"),
    (("مناسب", "مناصب"), {"مناسب": "شایسته", "مناصب": "جایگاه‌ها"}, "rare_20"),
    (("غدیر", "قدیر"), {"غدیر": "برکه", "قدیر": "توانا"}, "rare_20"),
    (("ثنا", "سنا"), {"ثنا": "ستایش", "سنا": "روشنایی و مجلس"}, "rare_20"),
    (("گذارده", "گزارده"), {"گذارده": "قرارداده", "گزارده": "به‌جا آورده"}, "rare_20"),
    (("تحدید", "تهدید"), {"تحدید": "محدود کردن", "تهدید": "ترساندن"}, "rare_20"),
    (("غیاث", "قیاس"), {"غیاث": "فریادرسی", "قیاس": "سنجش"}, "rare_20"),
    (("سخره", "صخره"), {"سخره": "ریشخند", "صخره": "سنگ بزرگ"}, "rare_20"),
    (("حجر", "هجر"), {"حجر": "سنگ", "هجر": "دوری"}, "rare_20"),
    (("ضلال", "زلال"), {"ضلال": "گمراهی", "زلال": "صاف و روشن"}, "rare_20"),
    (("عبرت", "عترت"), {"عبرت": "پند", "عترت": "خاندان پیامبر"}, "rare_20"),
]

# Valid words to guarantee in the lexicon (seed pairs and common dataset terms)
MANUAL_WORDS = [
    "صواب", "ثواب", "حیات", "حیاط", "خار", "خوار", "غالب", "قالب", "انتساب",
    "انتصاب", "مطبوع", "متبوع", "گذاردن", "گزاردن", "قرض", "غرض", "قریب", "غریب",
    "قرب", "غرب", "سفر", "صفر", "صید", "سید", "سور", "صور", "ثمر", "سمر", "ذلت",
    "زلت", "ذره", "زره", "ذکی", "زکی", "طور", "تور", "نحر", "نهر", "صلب", "سلب",
    "اثاث", "اساس", "اثیر", "اسیر", "صدر", "سدر", "طبع", "تبع", "خواست", "خاست",
    "خوان", "خان", "خورد", "خرد", "توجیه", "وهله", "مضایقه", "بلیت", "باتری",
    "منظم", "منضم", "صابون", "مضایقه", "پژوهشگر", "پژوهش",
    "دانشجویان", "دانشجو", "همکار", "هم", "کار", "علاقه‌مند", "بهره‌وری",
    "هیچ‌کس", "می‌شود", "کتاب‌ها", "درخواست‌هایی", "به", "دست", "نظر", "طور",
    "ویژه", "می‌رود", "پژوهش‌گر", "دانش‌جویان", "در", "حالی", "که",
    "ثوابی", "حیاطی", "خاری", "خواری", "قضا", "غذا", "حرز", "هرز", "حزم", "هزم",
    "نضر", "نظر", "عرض", "ارض", "عمل", "امل", "علم", "الم", "عرش", "ارش",
    "ظهر", "زهر", "سد", "صد", "سبت", "ثبت", "ثمن", "سمن", "ثور", "خواسته", "خاسته",
]

EXCEPTIONS = [
    ("باتری", "باطری", "common_80"),
    ("توجیه", "توجیح", "common_80"),
    ("وهله", "وحله", "common_80"),
    ("مضایقه", "مزایقه", "common_80"),
    ("بلیت", "بلیط", "common_80"),
    ("بلیت", "بلیت", "common_80"),
    ("مسئله", "مساله", "common_80"),
    ("مسئول", "مسعول", "rare_20"),
]


def normalize_word(w: str) -> str:
    w = w.replace(ARABIC_YEH, PERSIAN_YEH).replace(ARABIC_KAF, PERSIAN_KAF)
    w = w.replace("\u0640", "")  # tatweel
    return w.strip()


def strip_word(w: str) -> str:
    return normalize_word(w).strip("\u200c")


def load_hazm_words():
    try:
        from hazm import words_list  # type: ignore

        out = {}
        for w, freq, _pos in words_list():
            if freq and freq > 0:
                nw = strip_word(w)
                if nw:
                    out[nw] = max(out.get(nw, 0), int(freq))
        return out
    except Exception as exc:  # pragma: no cover
        print(f"WARNING: hazm word list not available: {exc}", file=sys.stderr)
        return {}


def main() -> int:
    lex: set[str] = set()
    word_freq: dict[str, int] = {}

    for w in MANUAL_WORDS:
        nw = strip_word(w)
        if nw:
            lex.add(nw)
            word_freq.setdefault(nw, 0)

    for w, freq in load_hazm_words().items():
        lex.add(w)
        word_freq[w] = max(word_freq.get(w, 0), freq)
    print(f"hazm words (freq>0): {len(word_freq)}")

    if FINAL_DATASET_PATH.exists():
        rows = json.loads(FINAL_DATASET_PATH.read_text(encoding="utf-8"))
        for rec in rows:
            if not isinstance(rec, dict):
                continue
            text = rec.get("correct_text", "")
            if not isinstance(text, str):
                continue
            for tok in WORD_RE.findall(text):
                nw = strip_word(tok)
                if nw:
                    lex.add(nw)
                    word_freq.setdefault(nw, 0)

    for pair, _meanings, _tier in SEED_PAIRS:
        for w in pair:
            lex.add(strip_word(w))

    sorted_lex = sorted(w for w in lex if w and len(w) >= 1)
    LEXICON_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEXICON_PATH.write_text("\n".join(sorted_lex) + "\n", encoding="utf-8", newline="\n")
    print(f"persian_lexicon.txt: {len(sorted_lex)} words -> {LEXICON_PATH}")

    # Build homophones_map.json: seed pairs + auto proposals
    entries: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()

    def add_pair(a: str, b: str, meanings: dict, tier: str, source: str):
        if not a or not b or a == b:
            return
        key = tuple(sorted((a, b)))
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        entries.append(
            {
                "pair": [a, b],
                "meanings": {a: meanings.get(a, ""), b: meanings.get(b, "")},
                "tier": tier,
                "source": source,
            }
        )

    for pair, meanings, tier in SEED_PAIRS:
        a, b = pair
        add_pair(a, b, meanings, tier, "curated_seed")

    # Automatic proposals: words with equal phonetic key, both in lexicon
    def phonetic_key(w: str) -> str:
        out = []
        for ch in w:
            for cls in SOUND_CLASSES:
                if ch in cls:
                    out.append(cls[0])
                    break
            else:
                out.append(ch)
        return "".join(out)

    groups: dict[str, list[str]] = defaultdict(list)
    for w, freq in word_freq.items():
        if freq >= 3000 and 3 <= len(w) <= 12 and "\u200c" not in w:
            groups[phonetic_key(w)].append(w)

    auto_candidates = []
    for key, words in groups.items():
        if 2 <= len(words) <= 4:
            words = sorted(set(words))
            for i in range(len(words)):
                for j in range(i + 1, len(words)):
                    a, b = words[i], words[j]
                    # Must differ by at least one sound-equivalent letter
                    if len(a) != len(b):
                        continue
                    min_freq = min(word_freq.get(a, 0), word_freq.get(b, 0))
                    auto_candidates.append((min_freq, a, b))
    auto_candidates.sort(key=lambda x: (-x[0], x[1], x[2]))
    max_total = 350
    for min_freq, a, b in auto_candidates:
        if len(entries) >= max_total:
            break
        tier = "common_80" if min_freq >= 100000 else "rare_20"
        add_pair(a, b, {}, tier, "auto_sound_class")

    # Additional similar pairs: high-frequency words that differ by one letter
    freq_words = [w for w, f in word_freq.items() if f >= 50000 and 4 <= len(w) <= 10 and "\u200c" not in w]
    freq_set = set(freq_words)
    similar_candidates: list[tuple[int, str, str]] = []
    for w in freq_words:
        for i in range(len(w)):
            orig = w[i]
            for ch in "اآبپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی":
                if ch == orig:
                    continue
                other = w[:i] + ch + w[i + 1:]
                if other in freq_set and w < other:
                    similar_candidates.append((min(word_freq[w], word_freq[other]), w, other))
    similar_candidates.sort(key=lambda x: (-x[0], x[1], x[2]))
    for min_freq, a, b in similar_candidates:
        if len(entries) >= 320:
            break
        tier = "common_80" if min_freq >= 200000 else "rare_20"
        add_pair(a, b, {}, tier, "auto_similar_one_letter")

    homophone_payload = {
        "version": "1.0",
        "description": "Persian homophone/similar word pairs for focused-candidate-engine (owner review required before first live batch).",
        "pairs": entries,
    }
    HOMOPHONES_PATH.write_text(
        json.dumps(homophone_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"homophones_map.json: {len(entries)} pairs -> {HOMOPHONES_PATH}")

    exc_entries = []
    seen_exc = set()
    for cor, inc, tier in EXCEPTIONS:
        if inc == cor:
            continue
        k = (cor, inc)
        if k in seen_exc:
            continue
        seen_exc.add(k)
        exc_entries.append(
            {"correct_phrase": cor, "incorrect_phrase": inc, "tier": tier}
        )
    exc_payload = {
        "version": "1.0",
        "description": "Very common misspellings outside the single-char phonetic rules (correct_phrase -> incorrect_phrase).",
        "entries": exc_entries,
    }
    EXCEPTIONS_PATH.write_text(
        json.dumps(exc_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"common_misspellings_exceptions.json: {len(exc_entries)} entries -> {EXCEPTIONS_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
