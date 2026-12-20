"""Unit tests for focused-candidate-engine (prd5.1): deterministic candidates, gates, partial retry."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cleaning_pipeline.core.config import CANONICAL_ERROR_CATEGORY
from generation_pipeline.core.config import (
    COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
    FOCUS_SUBCATEGORIES,
    HOMOPHONES_MAP_PATH,
    PAIR_REPETITION_CAP,
    PERSIAN_LEXICON_PATH,
    POOL_STATUS_LOCKED_CLEAN,
)
from generation_pipeline.core.committer import commit_generation_batch, generate_batch_diff
from generation_pipeline.core.staging_engine import (
    get_next_microbatch,
    prepare_generation_batch,
    validate_gen_microbatch,
)
from scripts.candidate_generator import (
    _apply_quota_filters,
    generate_candidates_for_sentence,
    load_lexicon,
    orthography_skeletons_match,
    SUB_HOMOPHONE,
    SUB_ORTHOGRAPHY,
    SUB_SPELLING,
)

SAMPLE_SENTENCE = (
    "در این وهله باید به دست آوردن نتایج صواب را در اولویت قرار داد و از هیچ‌کس مضایقه نکرد."
)
ORDINALS = [
    "نخست", "دوم", "سوم", "چهارم", "پنجم", "ششم", "هفتم", "هشتم",
    "نهم", "دهم", "یازدهم", "دوازدهم", "سیزدهم", "چهاردهم", "پانزدهم",
]


def _setup_pool(root: Path, sentences: list[str], counts_rows: list[dict] | None = None):
    staging_dir = root / "Staging"
    cleaned_dir = root / "Cleaned_Pool"
    cleaned_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    dataset_path = root / "final_dataset_in_V4.json"
    dataset_path.write_text("[]", encoding="utf-8")
    counts_path = root / "old_data_error_phrase_counts.json"
    counts_path.write_text(json.dumps(counts_rows or [], ensure_ascii=False), encoding="utf-8")
    fp_path = root / "forbidden_false_positives.json"
    fp_path.write_text(
        json.dumps({"disallowed_pairs": [], "forbidden_correct_substrings": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    state_path = root / "pipeline_state.json"
    state = {
        "next_pool_number": 2,
        "next_batch_number": 1,
        "consumed_raw_hashes": [],
        "pools": {
            "pool_001": {
                "pool_id": "pool_001",
                "status": POOL_STATUS_LOCKED_CLEAN,
                "clean_count": len(sentences),
                "remaining_clean_count": len(sentences),
                "consumed_sentence_ids": [],
            }
        },
        "batches": {},
        "committed_batches": [],
        "clean_source_state": {
            "last_source_file": None,
            "last_source_index": 0,
            "consumed_clean_hashes": [],
            "source_spans": {},
        },
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    clean_records = [
        {
            "sentence_id": f"P001-S{i:04d}",
            "action": "KEEP",
            "clean_text": s,
            "correct_text": s,
            "raw_text": s,
            "raw_hash": f"hash-{i}",
            "source_title": "آزمون",
            "text_domain": "علمی",
            "consumed": False,
        }
        for i, s in enumerate(sentences, start=1)
    ]
    (cleaned_dir / "pool_001_clean.json").write_text(
        json.dumps(clean_records, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return staging_dir, cleaned_dir, dataset_path, counts_path, fp_path, state_path


def _prepare_focus(root, sentences, *, batch_size, counts_rows=None):
    staging_dir, cleaned_dir, dataset_path, counts_path, fp_path, state_path = _setup_pool(
        root, sentences, counts_rows
    )
    res = prepare_generation_batch(
        "pool_001",
        batch_size=batch_size,
        focus_subcategories=list(FOCUS_SUBCATEGORIES),
        cleaned_pool_dir=cleaned_dir,
        staging_dir=staging_dir,
        dataset_path=dataset_path,
        state_path=state_path,
        lexicon_path=PERSIAN_LEXICON_PATH,
        homophones_path=HOMOPHONES_MAP_PATH,
        exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
    )
    return res, staging_dir, cleaned_dir, dataset_path, counts_path, fp_path, state_path


def _record(sentence: str, cor: str, inc: str, subcategory: str) -> dict:
    return {
        "incorrect_text": sentence.replace(cor, inc),
        "correct_text": sentence,
        "errors": [
            {
                "error_category": CANONICAL_ERROR_CATEGORY,
                "error_subcategory": subcategory,
                "incorrect_phrase": inc,
                "correct_phrase": cor,
                "explanation": f"واژهٔ «{inc}» نادرست است و صورت درست آن «{cor}» است.",
            }
        ],
        "text_domain": "علمی",
        "language": "Persian",
    }


def _entry(sid: str, sentence: str, cor: str, inc: str, subcategory: str) -> dict:
    rec = _record(sentence, cor, inc, subcategory)
    rec["sentence_id"] = sid
    rec["decision"] = "INJECT"
    return rec


class TestFocusedCandidateEngine(unittest.TestCase):
    def test_engine_boundary_separation_and_lexicon_filter(self) -> None:
        res = generate_candidates_for_sentence(
            SAMPLE_SENTENCE, "common_80", list(FOCUS_SUBCATEGORIES)
        )
        cands = res["candidates"]
        by_inc: dict[str, list[dict]] = {}
        for c in cands:
            by_inc.setdefault(c["incorrect_phrase"], []).append(c)

        self.assertTrue(any(c["subcategory"] == SUB_HOMOPHONE for c in by_inc.get("ثواب", [])))
        self.assertNotIn(
            SUB_SPELLING, [c["subcategory"] for c in by_inc.get("ثواب", [])]
        )
        spelling_inc = [c["subcategory"] for c in by_inc.get("مزایقه", [])]
        self.assertEqual(spelling_inc, [SUB_SPELLING])
        self.assertIn(SUB_ORTHOGRAPHY, [c["subcategory"] for c in by_inc.get("بدست", [])])
        self.assertIn(SUB_ORTHOGRAPHY, [c["subcategory"] for c in by_inc.get("هیچکس", [])])
        self.assertNotIn(SUB_SPELLING, [c["subcategory"] for c in by_inc.get("بدست", [])])
        self.assertNotIn(SUB_SPELLING, [c["subcategory"] for c in by_inc.get("هیچکس", [])])

        lexicon = load_lexicon(PERSIAN_LEXICON_PATH)
        for c in cands:
            if c["subcategory"] == SUB_SPELLING:
                self.assertNotIn(c["incorrect_phrase"], lexicon)

        # صابون -> سابون in common_80 spelling; never ثابون
        res2 = generate_candidates_for_sentence(
            "این گزارش علمی درباره صابون و آزمایش است.", "common_80", list(FOCUS_SUBCATEGORIES)
        )
        incs = {(c["subcategory"], c["incorrect_phrase"]) for c in res2["candidates"]}
        self.assertIn((SUB_SPELLING, "سابون"), incs)
        self.assertNotIn("ثابون", {c["incorrect_phrase"] for c in res2["candidates"]})

    def test_orthography_skeleton_helper_beh_joins(self) -> None:
        self.assertTrue(orthography_skeletons_match("بدست", "به دست"))
        self.assertTrue(orthography_skeletons_match("بهمراه", "به همراه"))
        self.assertTrue(orthography_skeletons_match("بعنوان", "به عنوان"))
        self.assertTrue(orthography_skeletons_match("هیچکس", "هیچکس"))
        # Skeleton-changing replacement must still fail
        self.assertFalse(orthography_skeletons_match("مزایقه", "مضایقه"))
        self.assertFalse(orthography_skeletons_match("ترانسرا", "ترانهسرا"))

    def test_prefilter_no_dead_orthography_candidates(self) -> None:
        lexicon = load_lexicon(PERSIAN_LEXICON_PATH)
        focus = list(FOCUS_SUBCATEGORIES)
        # «ترانهسرا» and «روزنامهنگار» must not yield skeleton-breaking candidates
        for sentence in (
            "این موضوع برای ترانهسرا و روزنامهنگار مهم است.",
            "پژوهشگران درباره گویندگی و خوانندگی توضیح دادند.",
        ):
            res = generate_candidates_for_sentence(sentence, "common_80", focus)
            for c in res["candidates"]:
                if c["subcategory"] == SUB_ORTHOGRAPHY:
                    self.assertTrue(
                        orthography_skeletons_match(c["incorrect_phrase"], c["correct_phrase"]),
                        msg=f"dead orthography candidate offered: {c}",
                    )

        # Sample of live batch_029 and batch_030 sentences: every offered candidate passes its gate
        staging = Path(__file__).resolve().parents[2] / "dataset_final" / "Staging"
        checked = 0
        for batch_id in ("batch_029", "batch_030"):
            input_path = staging / f"{batch_id}_input.json"
            if not input_path.exists():
                continue
            items = json.loads(input_path.read_text(encoding="utf-8"))
            step = max(1, len(items) // 25)
            for item in items[::step]:
                tier = item.get("target_tier", "common_80")
                res = generate_candidates_for_sentence(
                    item["correct_text"], tier, focus, lexicon=lexicon
                )
                checked += 1
                for c in res["candidates"]:
                    if c["subcategory"] == SUB_ORTHOGRAPHY:
                        self.assertTrue(
                            orthography_skeletons_match(c["incorrect_phrase"], c["correct_phrase"]),
                            msg=f"{batch_id} {item['sentence_id']}: dead candidate {c}",
                        )
        self.assertGreater(checked, 0)

    def test_ranking_curated_first_and_limited_auto_fillers(self) -> None:
        def cand(cor: str, inc: str, sub: str, rule: str, source: str, count: int) -> dict:
            meta = {"rule": rule}
            if source:
                meta["source"] = source
            return {
                "subcategory": sub,
                "correct_phrase": cor,
                "incorrect_phrase": inc,
                "tier": "common_80",
                "diff_metadata": meta,
                "current_count": count,
            }

        candidates = [
            cand("الف", "اول", SUB_HOMOPHONE, "homophone_map", "auto_similar_one_letter", 0),
            cand("ب", "پ", SUB_HOMOPHONE, "homophone_map", "auto_similar_one_letter", 0),
            cand("ج", "چ", SUB_HOMOPHONE, "homophone_map", "auto_similar_one_letter", 1),
            cand("صواب", "ثواب", SUB_HOMOPHONE, "homophone_map", "curated_seed", 5),
            cand("قالب", "غالب", SUB_HOMOPHONE, "homophone_map", "auto_sound_class", 3),
            cand("د", "ذ", SUB_SPELLING, "phonetic_single_char", "", 0),
            cand("کتاب", "کتابه", SUB_ORTHOGRAPHY, "zwnj_deletion", "", 0),
        ]
        picked = _apply_quota_filters(candidates, {}, {}, 20, 5)
        self.assertEqual(len(picked), 5)
        phrases = [c["correct_phrase"] for c in picked]
        self.assertEqual(picked[0]["correct_phrase"], "صواب")
        self.assertLess(phrases.index("صواب"), phrases.index("قالب"))
        auto_fillers = [c for c in picked if c["diff_metadata"].get("source") == "auto_similar_one_letter"]
        self.assertEqual(len(auto_fillers), 1)
        self.assertEqual(picked[-1]["diff_metadata"].get("source"), "auto_similar_one_letter")

    def test_prepare_focus_ratio_and_missing_reference_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentences = [SAMPLE_SENTENCE] * 200
            res, staging_dir, _, _, _, _, _ = _prepare_focus(root, sentences, batch_size=200)
            self.assertTrue(res["focus_mode"])
            self.assertEqual(res["tier_counts"], {"common_80": 160, "rare_20": 40})
            batch_input = json.loads((staging_dir / "batch_001_input.json").read_text(encoding="utf-8"))
            tiers = [it["target_tier"] for it in batch_input]
            self.assertEqual(tiers.count("common_80"), 160)
            self.assertEqual(tiers.count("rare_20"), 40)
            # 12 common / 3 rare per complete 15-sentence micro-batch block
            for start in range(0, 195, 15):
                block = tiers[start:start + 15]
                self.assertEqual(block.count("rare_20"), 3)
                self.assertEqual(block.count("common_80"), 12)
            priorities = json.loads(
                (staging_dir / "batch_001_priorities.json").read_text(encoding="utf-8")
            )
            self.assertEqual(priorities["focus_subcategories"], list(FOCUS_SUBCATEGORIES))
            self.assertEqual(
                priorities["subcategory_weight_targets"][FOCUS_SUBCATEGORIES[0]], 0.40
            )
            self.assertEqual(len(priorities["subcategories_ascending_priority"]), 14)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging_dir, cleaned_dir, dataset_path, _, _, state_path = _setup_pool(
                root, [SAMPLE_SENTENCE]
            )
            with self.assertRaises(FileNotFoundError) as ctx:
                prepare_generation_batch(
                    "pool_001",
                    batch_size=1,
                    focus_subcategories=list(FOCUS_SUBCATEGORIES),
                    cleaned_pool_dir=cleaned_dir,
                    staging_dir=staging_dir,
                    dataset_path=dataset_path,
                    state_path=state_path,
                    lexicon_path=root / "missing_lexicon.txt",
                    homophones_path=HOMOPHONES_MAP_PATH,
                    exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
                )
            self.assertIn("missing_lexicon.txt", str(ctx.exception))
            with self.assertRaises(ValueError):
                prepare_generation_batch(
                    "pool_001",
                    batch_size=1,
                    focus_subcategories=[FOCUS_SUBCATEGORIES[0]],
                    cleaned_pool_dir=cleaned_dir,
                    staging_dir=staging_dir,
                    dataset_path=dataset_path,
                    state_path=state_path,
                )
            # Default (no flag) mode stays unchanged
            res_default = prepare_generation_batch(
                "pool_001",
                batch_size=1,
                cleaned_pool_dir=cleaned_dir,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                state_path=state_path,
            )
            self.assertFalse(res_default["focus_mode"])
            batch_input = json.loads(
                (staging_dir / f"{res_default['batch_id']}_input.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("target_tier", batch_input[0])

    def test_tier_swap_keeps_rare_capable_sentences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_rare = "اینجا باران بارید و باد آمد."
            capable = "این گزارش علمی درباره آزمایش و پژوهش دانشجویان است."
            sentences = [no_rare] + [capable] * 14
            res = generate_candidates_for_sentence(
                no_rare, "rare_20", list(FOCUS_SUBCATEGORIES)
            )
            if res["candidates"]:
                self.skipTest("no-rare fixture unexpectedly has rare candidates")
            prep, staging_dir, _, _, _, _, _ = _prepare_focus(root, sentences, batch_size=15)
            self.assertEqual(prep["tier_counts"], {"common_80": 12, "rare_20": 3})
            batch_input = json.loads(
                (staging_dir / "batch_001_input.json").read_text(encoding="utf-8")
            )
            for item in batch_input:
                if item.get("target_tier") == "rare_20":
                    rare_res = generate_candidates_for_sentence(
                        item["correct_text"], "rare_20", list(FOCUS_SUBCATEGORIES)
                    )
                    self.assertTrue(rare_res["candidates"])

    def test_cap_prefilter_and_intra_microbatch_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentence = "این گزارش علمی درباره صواب و مضایقه و به دست و هیچ‌کس است."
            counts_rows = [
                {"incorrect_phrase": "ثواب", "correct_phrase": "صواب", "count": 19},
                {"incorrect_phrase": "مزایقه", "correct_phrase": "مضایقه", "count": 20},
            ]
            prep, staging_dir, _, _, counts_path, fp_path, state_path = _prepare_focus(
                root, [sentence] * 15, batch_size=15, counts_rows=counts_rows
            )
            mb = get_next_microbatch(
                "batch_001",
                microbatch_size=15,
                staging_dir=staging_dir,
                state_path=state_path,
                counts_path=counts_path,
                fp_path=fp_path,
                lexicon_path=PERSIAN_LEXICON_PATH,
                homophones_path=HOMOPHONES_MAP_PATH,
                exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
            )
            self.assertEqual(mb["returned_count"], 15)
            offered_thawab = 0
            for item in mb["items"]:
                for c in item.get("candidates", []):
                    self.assertNotEqual(c["incorrect_phrase"], "مزایقه")
                    self.assertIn("remaining_quota", c)
                    self.assertIn("diff_metadata", c)
                    self.assertIn("subcategory", c)
                if any(c["incorrect_phrase"] == "ثواب" for c in item.get("candidates", [])):
                    offered_thawab += 1
            self.assertLessEqual(offered_thawab, 1)

    def test_validation_gates_lexicon_warning_and_partial_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentences = [
                f"این گزارش علمی بخش {w} درباره صواب و مضایقه توضیح می‌دهد." for w in ORDINALS
            ]
            prep, staging_dir, _, _, counts_path, fp_path, state_path = _prepare_focus(
                root, sentences, batch_size=15
            )
            entries = []
            for i in range(13):
                sid = f"P001-S{i + 1:04d}"
                entries.append(
                    _entry(sid, sentences[i], "صواب", "ثواب", SUB_HOMOPHONE)
                )
            entries.append(
                _entry("P001-S0014", sentences[13], "صواب", "ثواب", SUB_SPELLING)
            )
            entries.append(
                _entry("P001-S0015", sentences[14], "مضایقه", "مزایقه", SUB_ORTHOGRAPHY)
            )
            res = validate_gen_microbatch(
                "batch_001",
                entries,
                staging_dir=staging_dir,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
                lexicon_path=PERSIAN_LEXICON_PATH,
                homophones_path=HOMOPHONES_MAP_PATH,
                exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
            )
            self.assertEqual(res["staged_count"], 13)
            self.assertEqual(res["rejected_count"], 2)
            staged = json.loads(
                (staging_dir / "batch_001_staging.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(staged), 13)
            by_sid = {r["sentence_id"]: r for r in res["rejected_records"]}
            self.assertIn("BOUNDARY_HOMOPHONE_VS_SPELLING", by_sid["P001-S0014"]["codes"])
            self.assertIn("ORTHOGRAPHY_SKELETON_MISMATCH", by_sid["P001-S0015"]["codes"])
            self.assertIn("replacement_candidates", by_sid["P001-S0014"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentence = "این گزارش علمی درباره داده و نتیجه است."
            prep, staging_dir, _, _, counts_path, fp_path, state_path = _prepare_focus(
                root, [sentence], batch_size=1
            )
            entries = [_entry("P001-S0001", sentence, "داده", "داذه", SUB_HOMOPHONE)]
            res = validate_gen_microbatch(
                "batch_001",
                entries,
                staging_dir=staging_dir,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
                lexicon_path=PERSIAN_LEXICON_PATH,
                homophones_path=HOMOPHONES_MAP_PATH,
                exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
            )
            self.assertEqual(res["staged_count"], 1)
            self.assertEqual(res["rejected_count"], 0)
            self.assertEqual(len(res["lexicon_warnings"]), 1)
            self.assertEqual(res["lexicon_warnings"][0]["warning"], "LEXICON_WARNING")

        # Focused per-sentence cap: homophone sentence allows 1-2 errors only
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentence = "این گزارش علمی درباره صواب و به دست آوردن نتیجه برای هیچ‌کس روشن است."
            prep, staging_dir, _, _, counts_path, fp_path, state_path = _prepare_focus(
                root, [sentence], batch_size=1
            )
            rec = {
                "sentence_id": "P001-S0001",
                "decision": "INJECT",
                "correct_text": sentence,
                "incorrect_text": sentence.replace("صواب", "ثواب")
                .replace("به دست", "بدست")
                .replace("هیچ‌کس", "هیچکس"),
                "errors": [
                    {
                        "error_category": CANONICAL_ERROR_CATEGORY,
                        "error_subcategory": SUB_HOMOPHONE,
                        "incorrect_phrase": "ثواب",
                        "correct_phrase": "صواب",
                        "explanation": "واژهٔ «ثواب» نادرست است و صورت درست آن «صواب» است.",
                    },
                    {
                        "error_category": CANONICAL_ERROR_CATEGORY,
                        "error_subcategory": SUB_ORTHOGRAPHY,
                        "incorrect_phrase": "بدست",
                        "correct_phrase": "به دست",
                        "explanation": "عبارت «بدست» نادرست است و صورت درست «به دست» است.",
                    },
                    {
                        "error_category": CANONICAL_ERROR_CATEGORY,
                        "error_subcategory": SUB_ORTHOGRAPHY,
                        "incorrect_phrase": "هیچکس",
                        "correct_phrase": "هیچ‌کس",
                        "explanation": "واژهٔ «هیچکس» نادرست است و صورت درست «هیچ‌کس» است.",
                    },
                ],
                "text_domain": "علمی",
                "language": "Persian",
            }
            res = validate_gen_microbatch(
                "batch_001",
                [rec],
                staging_dir=staging_dir,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
                lexicon_path=PERSIAN_LEXICON_PATH,
                homophones_path=HOMOPHONES_MAP_PATH,
                exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
            )
            self.assertEqual(res["staged_count"], 0)
            self.assertEqual(res["rejected_count"], 1)
            self.assertIn("FOCUSED_ERROR_CAP_EXCEEDED", res["rejected_records"][0]["codes"])

    def test_focused_summary_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentences = [
                f"این گزارش علمی بخش {w} درباره صواب توضیح می‌دهد." for w in ORDINALS
            ]
            prep, staging_dir, _, dataset_path, counts_path, fp_path, state_path = _prepare_focus(
                root, sentences, batch_size=15
            )
            entries = [
                _entry(f"P001-S{i:04d}", sentences[i - 1], "صواب", "ثواب", SUB_HOMOPHONE)
                for i in range(1, 16)
            ]
            val = validate_gen_microbatch(
                "batch_001",
                entries,
                staging_dir=staging_dir,
                counts_path=counts_path,
                fp_path=fp_path,
                deferred_archive_path=staging_dir / "deferred_for_other_categories.json",
                state_path=state_path,
                lexicon_path=PERSIAN_LEXICON_PATH,
                homophones_path=HOMOPHONES_MAP_PATH,
                exceptions_path=COMMON_MISSPELLINGS_EXCEPTIONS_PATH,
            )
            self.assertEqual(val["staged_count"], 15)
            summary = generate_batch_diff(
                "batch_001",
                staging_dir=staging_dir,
                counts_path=counts_path,
                state_path=state_path,
            )
            md = Path(summary["review_summary_path"]).read_text(encoding="utf-8")
            self.assertIn("Focused Mode", md)
            self.assertIn("Weighted Targets", md)
            self.assertIn("Tier Ratio (Sentences)", md)
            self.assertIn("Rare-20 Errors", md)
            self.assertIn("Agent Override Errors", md)
            self.assertIn("LEXICON_WARNING", md)
            self.assertIn("Candidate vs Agent Override Share", md)

            commit_res = commit_generation_batch(
                "batch_001",
                user_approved=True,
                staging_dir=staging_dir,
                dataset_path=dataset_path,
                counts_path=counts_path,
                fp_path=fp_path,
                state_path=state_path,
                backups_dir=root / "backups",
                summary_path=root / "dataset_summary.json",
            )
            self.assertEqual(commit_res["committed_records_count"], 15)
            self.assertEqual(commit_res["new_dataset_count"], 15)
            self.assertTrue((root / "dataset_summary.json").exists())


if __name__ == "__main__":
    unittest.main()
