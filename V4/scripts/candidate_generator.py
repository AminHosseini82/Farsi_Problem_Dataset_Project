"""Zero-token deterministic candidate generator (focused-candidate-engine, prd5.1).

Three isolated engines for the target subcategories:
  1. homophone/similar  (homophones_map.json + lexicon-confirmed single-char permutations)
  2. common misspelling (directed single-char phonetic rules + exceptions + negative lexicon filter)
  3. orthography        (regex rules for به-join, ZWNJ, silent he, rare splits/spaces)

Only the Python standard library is used. Reference files are read-only.
"""
from __future__ import annotations

import json
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

V4_ROOT = Path(__file__).resolve().parents[1]
if str(V4_ROOT) not in sys.path:
    sys.path.insert(0, str(V4_ROOT))

from generation_pipeline.core.config import (  # noqa: E402
    COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
    FOCUS_SUBCATEGORIES,
    HOMOPHONES_MAP_PATH,
    PAIR_REPETITION_CAP,
    PERSIAN_LEXICON_PATH,
)

SUB_HOMOPHONE, SUB_SPELLING, SUB_ORTHOGRAPHY = FOCUS_SUBCATEGORIES
SUB_PRIORITY = {SUB_HOMOPHONE: 0, SUB_SPELLING: 1, SUB_ORTHOGRAPHY: 2}

ARABIC_YEH = "\u064a"
ARABIC_KAF = "\u0643"
PERSIAN_YEH = "\u06cc"
PERSIAN_KAF = "\u06a9"
ZWNJ = "\u200c"

WORD_RE = re.compile(r"[\u0600-\u06FF\u200c]+")
PERSIAN_WORD_RE = re.compile(r"^[\u0600-\u06FF]+$")

# Same-sound letter classes for homophone permutations
SOUND_CLASSES = ("سصث", "زضذظ", "تط", "قغ", "حه")

# Common-tier directed misspelling rules: source char -> tuple of target chars
COMMON_SPELLING_RULES: dict[str, tuple[str, ...]] = {
    "ض": ("ز",),
    "ظ": ("ز",),
    "ذ": ("ز",),
    "ص": ("س",),
    "ث": ("س",),
    "ط": ("ت",),
    "ق": ("غ",),
    "غ": ("ق",),
    "ح": ("ه",),
    "ه": ("ح",),
}

# Rare-tier controlled reverse (hypercorrection) rules
RARE_SPELLING_RULES: dict[str, tuple[str, ...]] = {
    "ز": ("ذ", "ض"),
    "ت": ("ط",),
    "س": ("ص",),
}

BE_JOIN_WORDS = (
    "دست",
    "نظر",
    "طور",
    "ویژه",
    "همراه",
    "صورت",
    "دلیل",
    "عنوان",
    "کمک",
    "وسیله",
    "منظور",
    "علت",
    "خاطر",
    "وجود",
    "کار",
    "جای",
    "راحتی",
    "چشم",
    "گوش",
    "حساب",
    "اندازه",
    "نسبت",
)

RARE_SPLIT_MAP = {
    "پژوهشگر": "پژوهش گر",
    "دانشجویان": "دانش جویان",
    "همکار": "هم کار",
}
RARE_JOIN_MAP = {
    "در حالی که": "درحالیکه",
}

_SUFFIXES = (
    "مند|وری|ها|های|هایی|هایم|هایت|هایش|هایمان|هایتان|هایشان|"
    "ای|ایم|اید|اند|تر|ترین|ی"
)
_SILENT_HE_RE = re.compile(r"ه(?=(?:" + _SUFFIXES + r"))")


def normalize_word(word: str) -> str:
    """Normalize Arabic yeh/kaf to Persian and strip tatweel."""
    return word.replace(ARABIC_YEH, PERSIAN_YEH).replace(ARABIC_KAF, PERSIAN_KAF).replace("\u0640", "")


@lru_cache(maxsize=8)
def _load_lexicon_cached(path_str: str, mtime: float) -> frozenset[str]:
    p = Path(path_str)
    if not p.exists():
        raise FileNotFoundError(
            f"Reference file not found: {p} (required for focused candidate mode)"
        )
    words: set[str] = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        w = normalize_word(line).strip()
        if w:
            words.add(w)
    return frozenset(words)


def load_lexicon(path: Path = PERSIAN_LEXICON_PATH) -> frozenset[str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"Reference file not found: {p} (required for focused candidate mode)"
        )
    return _load_lexicon_cached(str(p.resolve()), p.stat().st_mtime)


@lru_cache(maxsize=8)
def _load_homophones_cached(path_str: str, mtime: float) -> dict[str, Any]:
    p = Path(path_str)
    if not p.exists():
        raise FileNotFoundError(
            f"Reference file not found: {p} (required for focused candidate mode)"
        )
    raw = json.loads(p.read_text(encoding="utf-8"))
    pairs_raw = raw.get("pairs", []) if isinstance(raw, dict) else raw
    entries: list[dict[str, Any]] = []
    lookup: dict[str, list[dict[str, Any]]] = {}
    all_words: set[str] = set()
    for item in pairs_raw:
        if not isinstance(item, dict):
            continue
        pair = item.get("pair")
        if not isinstance(pair, list) or len(pair) < 2:
            continue
        words = [normalize_word(str(w)).strip() for w in pair if isinstance(w, str) and w.strip()]
        if len(words) < 2:
            continue
        meanings = item.get("meanings", {}) if isinstance(item.get("meanings"), dict) else {}
        tier = item.get("tier", "common_80")
        if tier not in {"common_80", "rare_20"}:
            tier = "common_80"
        source = str(item.get("source", "curated_seed"))
        for i, w in enumerate(words):
            for j, other in enumerate(words):
                if i == j or not other or other == w:
                    continue
                lookup.setdefault(w, []).append(
                    {
                        "other": other,
                        "tier": tier,
                        "meanings": meanings,
                        "word": w,
                        "source": source,
                    }
                )
            all_words.add(w)
        entries.append({"words": words, "meanings": meanings, "tier": tier, "source": source})
    return {"entries": entries, "lookup": lookup, "all_words": all_words}


def load_homophones(path: Path = HOMOPHONES_MAP_PATH) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"Reference file not found: {p} (required for focused candidate mode)"
        )
    return _load_homophones_cached(str(p.resolve()), p.stat().st_mtime)


@lru_cache(maxsize=8)
def _load_exceptions_cached(path_str: str, mtime: float) -> tuple[dict[str, Any], ...]:
    p = Path(path_str)
    if not p.exists():
        return tuple()
    raw = json.loads(p.read_text(encoding="utf-8"))
    rows = raw.get("entries", []) if isinstance(raw, dict) else raw
    out: list[dict[str, Any]] = []
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            cor = normalize_word(str(item.get("correct_phrase", ""))).strip()
            inc = normalize_word(str(item.get("incorrect_phrase", ""))).strip()
            tier = item.get("tier", "common_80")
            if cor and inc and cor != inc:
                out.append({"correct_phrase": cor, "incorrect_phrase": inc, "tier": tier})
    return tuple(out)


def load_spelling_exceptions(path: Path = COMMON_MISSPELLINGS_EXCEPTIONS_PATH) -> tuple[dict[str, Any], ...]:
    p = Path(path)
    if not p.exists():
        return tuple()
    return _load_exceptions_cached(str(p.resolve()), p.stat().st_mtime)


# ---------------------------------------------------------------------------
# Skeleton helper for ORTHOGRAPHY_SKELETON_MISMATCH
# ---------------------------------------------------------------------------

def _base_skeleton(phrase: str) -> str:
    s = normalize_word(phrase)
    s = s.replace(ZWNJ, "").replace(" ", "").replace("\u00a0", "").replace("\u200f", "").replace("\u200e", "")
    s = _SILENT_HE_RE.sub("", s)
    return s


def orthography_skeletons_match(incorrect_phrase: str, correct_phrase: str) -> bool:
    """Return True if letter skeletons match after allowed orthography exceptions.

    Allowed exception: a «به + word» join drops the «ه» of «به» (به دست -> بدست,
    به همراه -> بهمراه, به عنوان -> بعنوان). The exception is checked in both
    directions and does not depend on the second letter of the joined form.
    """
    s_inc = _base_skeleton(incorrect_phrase)
    s_cor = _base_skeleton(correct_phrase)
    if not s_inc or not s_cor:
        return False
    if s_inc == s_cor:
        return True
    # Correct side keeps «به», incorrect side drops its «ه».
    if s_cor.startswith("به") and s_inc == "ب" + s_cor[2:]:
        return True
    # Incorrect side keeps «به», correct side drops its «ه».
    if s_inc.startswith("به") and s_cor == "ب" + s_inc[2:]:
        return True
    return False


# ---------------------------------------------------------------------------
# Candidate engines
# ---------------------------------------------------------------------------

def _add_candidate(
    out: list[dict[str, Any]],
    seen: set[tuple[str, str, str]],
    *,
    subcategory: str,
    correct_phrase: str,
    incorrect_phrase: str,
    tier: str,
    diff_metadata: dict[str, Any],
) -> None:
    if not correct_phrase or not incorrect_phrase or correct_phrase == incorrect_phrase:
        return
    key = (subcategory, correct_phrase, incorrect_phrase)
    if key in seen:
        return
    seen.add(key)
    out.append(
        {
            "subcategory": subcategory,
            "correct_phrase": correct_phrase,
            "incorrect_phrase": incorrect_phrase,
            "tier": tier,
            "diff_metadata": diff_metadata,
        }
    )


def _first_diff_chars(a: str, b: str) -> tuple[str, str]:
    for ca, cb in zip(a, b):
        if ca != cb:
            return ca, cb
    return "", ""


def _tokens(sentence: str) -> list[str]:
    return [t.strip(ZWNJ) for t in WORD_RE.findall(sentence) if t.strip(ZWNJ)]


def _homophone_candidates(
    sentence: str,
    target_tier: str,
    lexicon: frozenset[str],
    homophones: dict[str, Any],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    lookup = homophones.get("lookup", {})
    tokens = _tokens(sentence)

    # 1) Exact map lookup
    for tok in tokens:
        nk = normalize_word(tok)
        for entry in lookup.get(nk, []):
            if entry.get("tier") != target_tier:
                continue
            other = entry["other"]
            if other == nk:
                continue
            meanings = entry.get("meanings", {})
            fc, tc = _first_diff_chars(nk, other)
            _add_candidate(
                out,
                seen,
                subcategory=SUB_HOMOPHONE,
                correct_phrase=tok,
                incorrect_phrase=other,
                tier=target_tier,
                diff_metadata={
                    "rule": "homophone_map",
                    "from_char": fc,
                    "to_char": tc,
                    "correct_meaning": str(meanings.get(nk, "")),
                    "incorrect_meaning": str(meanings.get(other, "")),
                    "source": str(entry.get("source", "curated_seed")),
                },
            )

    # 2) Single-char same-sound permutations confirmed by lexicon
    for tok in tokens:
        nk = normalize_word(tok)
        if nk not in lexicon or len(nk) < 2 or ZWNJ in nk:
            continue
        produced = 0
        for pos, ch in enumerate(nk):
            for cls in SOUND_CLASSES:
                if ch not in cls:
                    continue
                for repl in cls:
                    if repl == ch:
                        continue
                    new_word = nk[:pos] + repl + nk[pos + 1:]
                    if new_word == nk or new_word not in lexicon:
                        continue
                    _add_candidate(
                        out,
                        seen,
                        subcategory=SUB_HOMOPHONE,
                        correct_phrase=tok,
                        incorrect_phrase=new_word,
                        tier=target_tier,
                        diff_metadata={
                            "rule": "homophone_lexicon_permutation",
                            "from_char": ch,
                            "to_char": repl,
                            "correct_meaning": "",
                            "incorrect_meaning": "",
                        },
                    )
                    produced += 1
                    if produced >= 4:
                        break
                if produced >= 4:
                    break
            if produced >= 4:
                break
    return out


def _spelling_candidates(
    sentence: str,
    target_tier: str,
    lexicon: frozenset[str],
    exceptions: tuple[dict[str, Any], ...],
    homophone_words: set[str] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    rules = COMMON_SPELLING_RULES if target_tier == "common_80" else RARE_SPELLING_RULES
    tokens = _tokens(sentence)
    homophone_words = homophone_words or set()

    for tok in tokens:
        nk = normalize_word(tok)
        if not PERSIAN_WORD_RE.match(nk):
            continue
        # Exceptions (exact word match)
        for exc in exceptions:
            if exc.get("tier") != target_tier:
                continue
            if exc["correct_phrase"] == nk:
                inc = exc["incorrect_phrase"]
                if inc in lexicon:
                    continue
                _add_candidate(
                    out,
                    seen,
                    subcategory=SUB_SPELLING,
                    correct_phrase=tok,
                    incorrect_phrase=inc,
                    tier=target_tier,
                    diff_metadata={
                        "rule": "common_misspelling_exception",
                        "from_char": "",
                        "to_char": "",
                    },
                )

        # Never run spelling phonetic rules on homophone-map words (boundary 1 vs 2)
        if nk in homophone_words:
            continue
        if len(nk) < 3:
            continue
        for pos, ch in enumerate(nk):
            targets = rules.get(ch)
            if not targets:
                continue
            # Skip final silent ه (non-pronounced) in ح↔ه rules
            if ch == "ه" and pos == len(nk) - 1:
                continue
            for repl in targets:
                if ch == "ه" and repl == "ح" and pos == len(nk) - 1:
                    continue
                new_word = nk[:pos] + repl + nk[pos + 1:]
                if new_word == nk:
                    continue
                # Mandatory negative lexicon filter (never leak a real word into spelling)
                if new_word in lexicon:
                    continue
                _add_candidate(
                    out,
                    seen,
                    subcategory=SUB_SPELLING,
                    correct_phrase=tok,
                    incorrect_phrase=new_word,
                    tier=target_tier,
                    diff_metadata={
                        "rule": "phonetic_single_char",
                        "from_char": ch,
                        "to_char": repl,
                    },
                )
    return out


def _add_orthography_candidate(
    out: list[dict[str, Any]],
    seen: set[tuple[str, str, str]],
    *,
    correct_phrase: str,
    incorrect_phrase: str,
    tier: str,
    diff_metadata: dict[str, Any],
) -> None:
    """Add an orthography candidate only when the skeleton gate will accept it."""
    if not orthography_skeletons_match(incorrect_phrase, correct_phrase):
        return
    _add_candidate(
        out,
        seen,
        subcategory=SUB_ORTHOGRAPHY,
        correct_phrase=correct_phrase,
        incorrect_phrase=incorrect_phrase,
        tier=tier,
        diff_metadata=diff_metadata,
    )


def _orthography_candidates(
    sentence: str,
    target_tier: str,
    lexicon: frozenset[str],
    exceptions: tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    tokens = _tokens(sentence)

    if target_tier == "common_80":
        # 1) به + word join
        for m in re.finditer(r"(?<![\u0600-\u06FF])به ([آ-ی\u200c]+)", sentence):
            nxt = m.group(1).strip(ZWNJ)
            base = nxt.split(ZWNJ)[0]
            if nxt not in BE_JOIN_WORDS and base not in BE_JOIN_WORDS:
                continue
            correct = f"به {nxt}"
            incorrect = f"ب{nxt}"
            _add_orthography_candidate(
                out,
                seen,
                correct_phrase=correct,
                incorrect_phrase=incorrect,
                tier=target_tier,
                diff_metadata={
                    "rule": "preposition_beh_join",
                    "pattern": "حذف فاصله و «ه» در حرف اضافهٔ «به»",
                },
            )

        # 2) ZWNJ deletion + silent he deletion (skeleton-safe only)
        for tok in tokens:
            if ZWNJ not in tok:
                continue
            if f"ه{ZWNJ}" in tok:
                incorrect_he = tok.replace(f"ه{ZWNJ}", "")
                if incorrect_he != tok and orthography_skeletons_match(incorrect_he, tok):
                    _add_orthography_candidate(
                        out,
                        seen,
                        correct_phrase=tok,
                        incorrect_phrase=incorrect_he,
                        tier=target_tier,
                        diff_metadata={
                            "rule": "silent_he_zwnj_deletion",
                            "pattern": "حذف «ه» غیرملفوظ همراه با نیم‌فاصله پیش از پسوند",
                        },
                    )
                else:
                    # Deleting «ه» changes the skeleton; fall back to plain ZWNJ deletion.
                    incorrect = tok.replace(ZWNJ, "")
                    if incorrect != tok:
                        _add_orthography_candidate(
                            out,
                            seen,
                            correct_phrase=tok,
                            incorrect_phrase=incorrect,
                            tier=target_tier,
                            diff_metadata={
                                "rule": "zwnj_deletion",
                                "pattern": "حذف نیم‌فاصله در واژهٔ مرکب",
                            },
                        )
            else:
                incorrect = tok.replace(ZWNJ, "")
                if incorrect != tok:
                    _add_orthography_candidate(
                        out,
                        seen,
                        correct_phrase=tok,
                        incorrect_phrase=incorrect,
                        tier=target_tier,
                        diff_metadata={
                            "rule": "zwnj_deletion",
                            "pattern": "حذف نیم‌فاصله در واژهٔ مرکب",
                        },
                    )
    else:
        # rare_20: ZWNJ -> full space
        for tok in tokens:
            if ZWNJ not in tok:
                continue
            incorrect = tok.replace(ZWNJ, " ")
            if incorrect != tok:
                _add_orthography_candidate(
                    out,
                    seen,
                    correct_phrase=tok,
                    incorrect_phrase=incorrect,
                    tier=target_tier,
                    diff_metadata={
                        "rule": "zwnj_to_space",
                        "pattern": "تبدیل نیم‌فاصله به فاصلهٔ کامل",
                    },
                )
        # rare split of joined compounds
        for tok in tokens:
            if tok in RARE_SPLIT_MAP:
                _add_orthography_candidate(
                    out,
                    seen,
                    correct_phrase=tok,
                    incorrect_phrase=RARE_SPLIT_MAP[tok],
                    tier=target_tier,
                    diff_metadata={
                        "rule": "rare_split_joined_compound",
                        "pattern": "جدانویسی واژهٔ مرکبِ پیوسته‌نویس",
                    },
                )
        # rare join of spaced compounds
        for spaced, joined in RARE_JOIN_MAP.items():
            if spaced in sentence:
                _add_orthography_candidate(
                    out,
                    seen,
                    correct_phrase=spaced,
                    incorrect_phrase=joined,
                    tier=target_tier,
                    diff_metadata={
                        "rule": "rare_join_spaced_compound",
                        "pattern": "چسباندن ترکیب کم‌تکرار",
                    },
                )
    return out


def _apply_quota_filters(
    candidates: list[dict[str, Any]],
    phrase_counts: dict[str, int],
    reserved_counts: dict[str, int],
    cap: int,
    max_candidates: int,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for cand in candidates:
        inc = cand["incorrect_phrase"]
        current = int(phrase_counts.get(inc, 0))
        reserved = int(reserved_counts.get(inc, 0))
        remaining = cap - current - reserved
        if remaining <= 0:
            continue
        cand = dict(cand)
        cand["current_count"] = current
        cand["remaining_quota"] = remaining
        filtered.append(cand)

    high_conf_rules = {
        "homophone_map",
        "common_misspelling_exception",
        "preposition_beh_join",
        "zwnj_deletion",
        "silent_he_zwnj_deletion",
        "zwnj_to_space",
        "rare_split_joined_compound",
        "rare_join_spaced_compound",
    }
    high: dict[str, list[dict[str, Any]]] = {}
    low: dict[str, list[dict[str, Any]]] = {}
    fillers: list[dict[str, Any]] = []

    def _source_rank(cand: dict[str, Any]) -> int:
        meta = cand.get("diff_metadata", {})
        if str(meta.get("rule", "")) == "homophone_map":
            source = str(meta.get("source", ""))
            if source == "curated_seed":
                return 0
            if source == "auto_sound_class":
                return 1
        return 2

    for cand in filtered:
        meta = cand.get("diff_metadata", {})
        rule = str(meta.get("rule", ""))
        if rule == "homophone_map" and meta.get("source") == "auto_similar_one_letter":
            # Unnatural same-sound fillers never outrank curated pairs; at most one is added last.
            fillers.append(cand)
            continue
        bucket = high if rule in high_conf_rules else low
        bucket.setdefault(cand["subcategory"], []).append(cand)
    for bucket in (high, low):
        for sub in bucket:
            bucket[sub].sort(
                key=lambda c: (
                    _source_rank(c),
                    c["current_count"],
                    c["incorrect_phrase"],
                    c["correct_phrase"],
                )
            )
    picked: list[dict[str, Any]] = []
    for bucket in (high, low):
        ordered_subs = [s for s in (SUB_HOMOPHONE, SUB_SPELLING, SUB_ORTHOGRAPHY) if s in bucket]
        idx = 0
        while len(picked) < max_candidates:
            added = False
            for sub in ordered_subs:
                rows = bucket[sub]
                if idx < len(rows):
                    picked.append(rows[idx])
                    added = True
                    if len(picked) >= max_candidates:
                        break
            if not added:
                break
            idx += 1
        if len(picked) >= max_candidates:
            break
    if len(picked) < max_candidates and fillers:
        fillers.sort(
            key=lambda c: (c["current_count"], c["incorrect_phrase"], c["correct_phrase"])
        )
        picked.append(fillers[0])
    return picked


def generate_candidates_for_sentence(
    sentence: str,
    target_tier: str,
    focus_subcategories: list[str] | None = None,
    phrase_counts: dict[str, int] | None = None,
    reserved_counts: dict[str, int] | None = None,
    max_candidates: int = 5,
    *,
    lexicon_path: Path = PERSIAN_LEXICON_PATH,
    homophones_path: Path = HOMOPHONES_MAP_PATH,
    exceptions_path: Path = COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
    lexicon: frozenset[str] | None = None,
    homophones: dict[str, Any] | None = None,
    exceptions: tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    """Generate up to `max_candidates` filtered candidates for one sentence.

    Quota semantics: `remaining_quota` = cap - committed_count - pending_count -
    offers_reserved_in_this_microbatch. A micro-batch reserves quota per offer, so
    the value is conservative inside one micro-batch. The true quota is recomputed
    from pending counts (staged selections) on the next `get_next_microbatch` or after
    validation. Ranking: curated homophone pairs first, then same-sound-class pairs,
    then other high-confidence rules; `auto_similar_one_letter` pairs are only added
    as a last filler (at most one per sentence).
    """
    if target_tier not in {"common_80", "rare_20"}:
        raise ValueError(f"target_tier must be common_80 or rare_20, got {target_tier!r}")
    if focus_subcategories is None:
        focus = list(FOCUS_SUBCATEGORIES)
    else:
        focus = list(focus_subcategories)
    if lexicon is None:
        lexicon = load_lexicon(lexicon_path)
    if homophones is None:
        homophones = load_homophones(homophones_path)
    if exceptions is None:
        exceptions = load_spelling_exceptions(exceptions_path)
    counts = phrase_counts or {}
    reserved = reserved_counts or {}

    raw: list[dict[str, Any]] = []
    homophone_words = set(homophones.get("all_words", set()))
    if SUB_HOMOPHONE in focus:
        raw.extend(_homophone_candidates(sentence, target_tier, lexicon, homophones))
    if SUB_SPELLING in focus:
        raw.extend(
            _spelling_candidates(sentence, target_tier, lexicon, exceptions, homophone_words)
        )
    if SUB_ORTHOGRAPHY in focus:
        raw.extend(_orthography_candidates(sentence, target_tier, lexicon, exceptions))

    # Dedupe globally across engines (same correct/incorrect pair)
    deduped: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for cand in raw:
        key = (cand["correct_phrase"], cand["incorrect_phrase"])
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        deduped.append(cand)

    candidates = _apply_quota_filters(
        deduped, counts, reserved, PAIR_REPETITION_CAP, max_candidates
    )
    return {
        "candidates": candidates,
        "tier_fallback": False,
    }
