"""Deterministic structural, character, reconstruction, and sanity checks."""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from cleaning_pipeline.core.config import (
    AI_MEMORY_DIR,
    BOILERPLATE_MARKERS,
    CANONICAL_ERROR_CATEGORY,
    CANONICAL_SUBCATEGORIES,
    EXPECTED_LANGUAGE,
    FORBIDDEN_CORRECT_CHARS,
    PROHIBITED_ARABIC_AT_PLURALS,
    REQUIRED_ERROR_KEYS,
    REQUIRED_RECORD_KEYS,
    REVIEW_ARABIC_AT_PLURALS,
)

_DIACRITIC_RE = re.compile(r"[\u064b-\u0652\u0670]")
_TANWEEN_RE = re.compile(r"[\u064b\u064c\u064d]")
_LATIN_OR_SEMICOLON_RE = re.compile(r"[A-Za-z;]")
_GUILLEMET_TOKEN_RE = re.compile(r"«([^»]{1,4})»")
_WHITESPACE_RE = re.compile(r"\s+")
_PERSIAN_WORD_CHAR_RE = re.compile(r"[\w\u0600-\u06FF\u200c]")
_DETACHED_MI_RE = re.compile(r"(?:^|\s)ن?می [\u0600-\u06FF]{2,}")
_GLUED_MI_VERB_RE = re.compile(
    r"\bن?می(?:شود|شوند|شوم|شوید|شویم|تواند|توانند|توانم|توانید|توانیم|"
    r"کند|کنند|کنم|کنید|کنیم|باشد|باشند|گردد|گردند|دهد|دهند|گیرد|گیرند|"
    r"آید|آیند|رود|روند|دارد|دارند|گوید|گویند|یابد|یابند)\b"
)
_DETACHED_SUFFIX_RE = re.compile(
    r"[^\s\u200c] (?:ها|های|هایی|هایم|هایت|هایش|تر|ترین)(?=\s|[.,؛!؟»]|$)"
)
_GLUED_CONNECTOR_HA_RE = re.compile(
    r"\b([\u0600-\u06FF]*[بپتثجچحخسشصضطظعغفقکگلمنهی](?:ها|های|هایی))\b"
)
_GLUED_HA_ALLOWLIST = frozenset(
    {
        "تنها",
        "بها",
        "بهای",
        "فقها",
        "فقهای",
        "رها",
        "انتها",
        "شهدا",
        "اشتها",
        "منها",
        "صهبا",
        "نهایی",
        "انتهای",
        "انتهایی",
        "شانگهای",
        "بهایی",
        "تنهایی",
        "رهایی",
    }
)
_COMPOUND_ZWNJ_RE = re.compile(
    r"\b(?:به صورت|به عنوان|به طور|به ویژه|در حالیکه|چنان چه|هم چنین|بعنوان|بصورت|بطور|بعلاوه|ویا|آنها|اینها)\b"
)
_PERSIAN_WORD_RE = re.compile(r"\b[\u0600-\u06FF\u200c]+\b")
_HA_PLURAL_SUFFIXES = ("هایی", "های", "ها")


@lru_cache(maxsize=4)
def _load_lexicon_cached(path_str: str, mtime: float) -> frozenset[str]:
    p = Path(path_str)
    words: set[str] = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        w = line.strip()
        if w:
            words.add(w)
    return frozenset(words)


def _persian_lexicon() -> frozenset[str]:
    """Load AI_Memory/persian_lexicon.txt lazily; empty set when unavailable."""
    p = AI_MEMORY_DIR / "persian_lexicon.txt"
    try:
        if p.exists():
            return _load_lexicon_cached(str(p.resolve()), p.stat().st_mtime)
    except OSError:
        pass
    return frozenset()


def _is_glued_plural_word(word: str, lexicon: frozenset[str]) -> bool:
    """Return True when a word without ZWNJ is a real glued -ha/-haye plural.

    Exempts allowlisted words, very short words (e.g. the proper name «سها»), and
    words whose stem is not a plausible plural base in the Persian lexicon.
    """
    if word in _GLUED_HA_ALLOWLIST:
        return False
    stem = ""
    for suffix in _HA_PLURAL_SUFFIXES:
        if word.endswith(suffix):
            stem = word[: -len(suffix)]
            break
    if not stem:
        return False
    if len(word) <= 3 or len(stem) <= 1:
        return False
    if lexicon and stem not in lexicon:
        return False
    return True


def normalize_key(text: str) -> str:
    """Fold Arabic Kaf/Yeh for duplicate key matching without altering ZWNJ/hamza/teh."""
    folded = text.replace("\u0643", "\u06a9").replace("\u064a", "\u06cc")
    return _WHITESPACE_RE.sub(" ", folded).strip()


def compute_record_hash(record: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash of a dataset record."""
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_word_boundary(text: str, index: int) -> bool:
    if index < 0 or index >= len(text):
        return True
    return not bool(_PERSIAN_WORD_CHAR_RE.match(text[index]))


def _find_candidate_spans(text: str, phrase: str) -> list[tuple[int, int, int]]:
    """Return (priority, start, end) spans for phrase in text, preferring word boundaries."""
    if not phrase:
        return []
    spans: list[tuple[int, int, int]] = []
    start = 0
    while True:
        idx = text.find(phrase, start)
        if idx == -1:
            break
        end = idx + len(phrase)
        left_ok = _is_word_boundary(text, idx - 1)
        right_ok = _is_word_boundary(text, end)
        # Higher priority (lower sort key) when both boundaries are clean
        priority = 2 - (1 if left_ok else 0) - (1 if right_ok else 0)
        spans.append((priority, idx, end))
        start = idx + 1
    spans.sort(key=lambda item: (item[0], item[1]))
    return spans


def reconstruct_correct_text(
    incorrect_text: str, errors: list[dict[str, Any]]
) -> tuple[bool, str | None, str]:
    """Reconstruct correct_text by non-overlapping backtracking span replacement."""
    if not errors:
        return True, incorrect_text, "ok"

    candidates: list[list[tuple[int, int, int, str]]] = []
    for i, err in enumerate(errors):
        inc = err.get("incorrect_phrase", "")
        cor = err.get("correct_phrase", "")
        spans = _find_candidate_spans(incorrect_text, inc)
        if not spans:
            return False, None, f"error[{i}] incorrect_phrase not found: {inc!r}"
        candidates.append([(prio, s, e, cor) for prio, s, e in spans])

    chosen: list[tuple[int, int, str]] = [None] * len(errors)  # type: ignore[list-item]

    def backtrack(idx: int, occupied: list[tuple[int, int]]) -> bool:
        if idx == len(errors):
            return True
        for _prio, s, e, cor in candidates[idx]:
            if any(not (e <= os or s >= oe) for os, oe in occupied):
                continue
            chosen[idx] = (s, e, cor)
            occupied.append((s, e))
            if backtrack(idx + 1, occupied):
                return True
            occupied.pop()
        return False

    if not backtrack(0, []):
        return False, None, "no non-overlapping span assignment found for errors"

    chosen_sorted = sorted(chosen, key=lambda item: item[0])
    parts: list[str] = []
    cursor = 0
    for s, e, cor in chosen_sorted:
        parts.append(incorrect_text[cursor:s])
        parts.append(cor)
        cursor = e
    parts.append(incorrect_text[cursor:])
    return True, "".join(parts), "ok"


def validate_record_schema(record: Any) -> list[dict[str, str]]:
    """Validate 5-key schema and canonical category/subcategory values."""
    issues: list[dict[str, str]] = []
    if not isinstance(record, dict):
        return [{"code": "invalid_type", "severity": "high", "detail": "Record is not a JSON object"}]

    missing = [k for k in REQUIRED_RECORD_KEYS if k not in record]
    if missing:
        issues.append(
            {
                "code": "missing_keys",
                "severity": "high",
                "detail": f"Missing keys: {', '.join(missing)}",
            }
        )
        return issues

    if record.get("language") != EXPECTED_LANGUAGE:
        issues.append(
            {
                "code": "invalid_language",
                "severity": "high",
                "detail": f"Expected {EXPECTED_LANGUAGE!r}, got {record.get('language')!r}",
            }
        )

    for text_key in ("incorrect_text", "correct_text", "text_domain"):
        val = record.get(text_key)
        if not isinstance(val, str) or not val.strip():
            issues.append(
                {
                    "code": "empty_or_invalid_text",
                    "severity": "high",
                    "detail": f"Field {text_key} must be a non-empty string",
                }
            )

    errors = record.get("errors")
    if not isinstance(errors, list):
        issues.append(
            {
                "code": "invalid_errors_type",
                "severity": "high",
                "detail": "Field 'errors' must be a list",
            }
        )
        return issues

    for idx, err in enumerate(errors):
        if not isinstance(err, dict):
            issues.append(
                {
                    "code": "invalid_error_item",
                    "severity": "high",
                    "detail": f"errors[{idx}] is not a dict",
                }
            )
            continue
        missing_err = [k for k in REQUIRED_ERROR_KEYS if k not in err]
        if missing_err:
            issues.append(
                {
                    "code": "missing_error_keys",
                    "severity": "high",
                    "detail": f"errors[{idx}] missing: {', '.join(missing_err)}",
                }
            )
            continue
        for k in REQUIRED_ERROR_KEYS:
            if not isinstance(err[k], str) or not err[k].strip():
                issues.append(
                    {
                        "code": "empty_error_field",
                        "severity": "high",
                        "detail": f"errors[{idx}].{k} must be a non-empty string",
                    }
                )
        if err.get("error_category") != CANONICAL_ERROR_CATEGORY:
            issues.append(
                {
                    "code": "invalid_error_category",
                    "severity": "high",
                    "detail": f"errors[{idx}] category {err.get('error_category')!r} != {CANONICAL_ERROR_CATEGORY!r}",
                }
            )
        if err.get("error_subcategory") not in CANONICAL_SUBCATEGORIES:
            issues.append(
                {
                    "code": "invalid_error_subcategory",
                    "severity": "high",
                    "detail": f"errors[{idx}] unknown subcategory: {err.get('error_subcategory')!r}",
                }
            )
    return issues


def check_forbidden_correct_chars(text: str, field_name: str = "correct_text") -> list[dict[str, str]]:
    """Detect non-standard Arabic characters, tanween, diacritics, or prohibited -at plurals."""
    issues: list[dict[str, str]] = []
    for ch, label in FORBIDDEN_CORRECT_CHARS.items():
        if ch in text:
            issues.append(
                {
                    "code": "forbidden_char",
                    "severity": "high",
                    "detail": f"{field_name} contains {label}",
                }
            )
    if _TANWEEN_RE.search(text):
        issues.append(
            {
                "code": "tanween_in_correct",
                "severity": "high",
                "detail": f"{field_name} contains prohibited Arabic tanween",
            }
        )
    elif _DIACRITIC_RE.search(text):
        issues.append(
            {
                "code": "diacritic_or_tanween_in_correct",
                "severity": "medium",
                "detail": f"{field_name} contains Arabic diacritics",
            }
        )
    for word in _PERSIAN_WORD_RE.findall(text):
        if word in PROHIBITED_ARABIC_AT_PLURALS:
            issues.append(
                {
                    "code": "prohibited_arabic_plural_in_correct",
                    "severity": "high",
                    "detail": f"{field_name} contains prohibited Arabic -at plural {word!r}",
                }
            )
        elif word in REVIEW_ARABIC_AT_PLURALS:
            issues.append(
                {
                    "code": "review_arabic_plural_in_correct",
                    "severity": "medium",
                    "detail": f"{field_name} contains Arabic -at plural {word!r} (check Persianization)",
                }
            )
    return issues


def check_strict_persian_orthography(
    text: str, field_name: str = "correct_text"
) -> list[dict[str, str]]:
    """Detect missing/broken ZWNJ (نیم‌فاصله) and strict Persian orthographic defects."""
    issues: list[dict[str, str]] = []
    for regex, label in (
        (_DETACHED_MI_RE, "detached 'می/نمی' without ZWNJ"),
        (_GLUED_MI_VERB_RE, "glued 'می/نمی' verb without ZWNJ"),
        (_DETACHED_SUFFIX_RE, "detached suffix ('ها/های/تر/ترین') without ZWNJ"),
        (_COMPOUND_ZWNJ_RE, "compound or pronoun ('به صورت/بعنوان/ویا/آنها') missing standard ZWNJ"),
    ):
        m = regex.search(text)
        if m:
            issues.append(
                {
                    "code": "strict_zwnj_orthography",
                    "severity": "medium",
                    "detail": f"{field_name} has {label}: {m.group(0).strip()!r}",
                }
            )
    lexicon = _persian_lexicon()
    for m in _GLUED_CONNECTOR_HA_RE.finditer(text):
        word = m.group(1)
        if _is_glued_plural_word(word, lexicon):
            issues.append(
                {
                    "code": "strict_zwnj_orthography",
                    "severity": "medium",
                    "detail": f"{field_name} has glued plural '-ha/-haye' without ZWNJ: {word!r}",
                }
            )
            break
    return issues


def check_explanation_sanity(err: dict[str, Any], idx: int) -> list[dict[str, str]]:
    """Detect Latin/semicolon noise and letter claims in guillemets absent from both phrases."""
    issues: list[dict[str, str]] = []
    explanation = err.get("explanation", "")
    inc = err.get("incorrect_phrase", "")
    cor = err.get("correct_phrase", "")

    if _LATIN_OR_SEMICOLON_RE.search(explanation):
        issues.append(
            {
                "code": "explanation_latin_or_semicolon_noise",
                "severity": "medium",
                "detail": f"errors[{idx}].explanation contains Latin chars or ';'",
            }
        )

    combined = normalize_key(inc + " " + cor)
    for token in _GUILLEMET_TOKEN_RE.findall(explanation):
        norm_tok = normalize_key(token)
        # Only check 1-2 character letter/digraph claims (e.g. «ذ», «ض», «ة», «اء»)
        if 1 <= len(norm_tok) <= 2 and norm_tok not in combined:
            issues.append(
                {
                    "code": "explanation_letter_mismatch",
                    "severity": "high",
                    "detail": f"errors[{idx}].explanation cites «{token}» absent from both phrases",
                }
            )
    return issues


def check_boilerplate_and_sentence(record: dict[str, Any]) -> list[dict[str, str]]:
    """Heuristic detection of non-sentence fragments, wiki boilerplate, or extreme lengths."""
    issues: list[dict[str, str]] = []
    correct_text = record.get("correct_text", "")
    if not isinstance(correct_text, str):
        return issues

    for marker in BOILERPLATE_MARKERS:
        if marker in correct_text:
            issues.append(
                {
                    "code": "boilerplate_marker",
                    "severity": "high",
                    "detail": f"correct_text contains boilerplate marker {marker!r}",
                }
            )
            break

    stripped = correct_text.strip()
    if len(stripped) < 15:
        issues.append(
            {
                "code": "too_short_fragment",
                "severity": "medium",
                "detail": f"correct_text length is only {len(stripped)} chars",
            }
        )
    elif len(stripped) > 650:
        issues.append(
            {
                "code": "too_long_passage",
                "severity": "low",
                "detail": f"correct_text length is {len(stripped)} chars",
            }
        )

    if "|" in stripped or "•" in stripped:
        issues.append(
            {
                "code": "list_or_table_fragment",
                "severity": "medium",
                "detail": "correct_text contains list/table separators ('|' or '•')",
            }
        )

    if stripped and stripped[-1] not in ".؟!؛»\"'":
        issues.append(
            {
                "code": "missing_terminal_punctuation",
                "severity": "low",
                "detail": "correct_text lacks terminal sentence punctuation",
            }
        )
    return issues


def check_suspicious_false_positives(record: dict[str, Any]) -> list[dict[str, str]]:
    """Flag invalid/no-op error entries (identical phrases or un-Persianized no-ops)."""
    issues: list[dict[str, str]] = []
    errors = record.get("errors", [])
    if not isinstance(errors, list):
        return issues

    for idx, err in enumerate(errors):
        if not isinstance(err, dict):
            continue
        inc = err.get("incorrect_phrase", "")
        cor = err.get("correct_phrase", "")
        if inc == cor:
            issues.append(
                {
                    "code": "noop_error_phrase",
                    "severity": "high",
                    "detail": f"errors[{idx}] has identical incorrect_phrase and correct_phrase: {inc!r}",
                }
            )
    return issues


def audit_single_record(record: dict[str, Any]) -> list[dict[str, str]]:
    """Run all deterministic per-record checks and return a list of issue dicts."""
    issues = validate_record_schema(record)
    if any(i["code"] in {"invalid_type", "missing_keys", "invalid_errors_type"} for i in issues):
        return issues

    incorrect_text = record["incorrect_text"]
    correct_text = record["correct_text"]
    errors = record["errors"]

    ok, rebuilt, msg = reconstruct_correct_text(incorrect_text, errors)
    if not ok:
        issues.append({"code": "reconstruction_failed", "severity": "high", "detail": msg})
    elif rebuilt != correct_text:
        issues.append(
            {
                "code": "reconstruction_mismatch",
                "severity": "high",
                "detail": "Rebuilding incorrect_text via errors does not equal correct_text",
            }
        )

    if not errors:
        issues.append(
            {
                "code": "empty_errors",
                "severity": "high",
                "detail": "Record has 0 errors (must be DROPped per strict policy)",
            }
        )

    issues.extend(check_forbidden_correct_chars(correct_text, "correct_text"))
    issues.extend(check_strict_persian_orthography(correct_text, "correct_text"))
    for idx, err in enumerate(errors):
        if isinstance(err, dict):
            cor_phrase = err.get("correct_phrase", "")
            issues.extend(
                check_forbidden_correct_chars(cor_phrase, f"errors[{idx}].correct_phrase")
            )
            issues.extend(
                check_strict_persian_orthography(cor_phrase, f"errors[{idx}].correct_phrase")
            )
            issues.extend(check_explanation_sanity(err, idx))

    issues.extend(check_boilerplate_and_sentence(record))
    issues.extend(check_suspicious_false_positives(record))
    return issues
