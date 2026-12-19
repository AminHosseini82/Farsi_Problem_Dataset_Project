# Proposal

## Why

Live focused batches 028–030 exposed gaps between the spec and the real candidate pool:

- **Homophone share stayed far below the 40% target:** batch_028 = 3.6%, batch_029 = 12.3%, batch_030 = 8.3% (32/385 errors). `homophones_map.json` has only 28 `curated_seed` pairs; most `auto_similar_one_letter` pairs are not natural in context (e.g. `ایران → جیران`, `زاده → زنده`, `زاده → ساده`, `عراق → عشاق`, `آبان → زبان`), so the selector skips them and spelling/orthography fill the batch.
- **Candidates that gates always reject:** `silent_he_zwnj_deletion` candidates (e.g. `ترانه‌سرا → ترانسرا`, `روزنامه‌نگار → روزنامنگار`, `ضربه‌گیر → ضربگیر`) delete «ه» and fail `ORTHOGRAPHY_SKELETON_MISMATCH`. Unnatural filler candidates also take slots in the 5-candidate list.
- **Gate bug on «به + word» joins:** `orthography_skeletons_match` permits the «به دست → بدست» exception only when the incorrect form does not start with «به». «بهمراه» starts with «به» (ب + ه), so `به همراه → بهمراه` was rejected with `ORTHOGRAPHY_SKELETON_MISMATCH` in B030-S0189.
- **False positive in `STRICT_ZWNJ_ORTHOGRAPHY`:** the glued-plural check rejected the proper name «سها» (`B030-S0049`) as a glued `-ha` plural.
- **Quota display in a micro-batch:** `get_next_microbatch` reserves every distinct offered candidate (`reserved_offer[inc] += 1`), so `remaining_quota` decreases per offer, not per selection (e.g. `آذر → آزر` dropped 20 → 7 across 13 sentences in micro-batch 1 of batch_030). The real quota is restored from pending counts on the next fetch; the behavior is conservative but not documented.
- **Cap watchlist:** `قالب → غالب` reached 19/20 and `میماند → میماند` reached 16/20 because date sentences repeat «باقی می‌ماند».

This change records the required fixes and the remaining operational work.

## What Changes

- **Gate-aware candidate prefilter in `scripts/candidate_generator.py`:** do not offer candidates that validation gates would reject with certainty (silent-he ZWNJ deletions that change the letter skeleton; orthography forms whose skeleton does not match under `orthography_skeletons_match`).
- **Fix the «به + word» skeleton exception:** treat `به + word` joins whose word starts with «ه» (بهمراه، بعنوان) the same as «به دست → بدست».
- **Fix `STRICT_ZWNJ_ORTHOGRAPHY` false positive:** exempt non-plural words ending in «ها» whose stem is not a plural base (e.g. the proper name «سها»).
- **Homophone pool quality:** grow `homophones_map.json` with owner-reviewed pairs toward 200–400 curated pairs; rank curated pairs above `auto_similar_one_letter` and limit auto-generated same-sound fillers so natural candidates are visible; keep reporting the measured share against the 40/30/30 target per batch.
- **Document quota reservation semantics** and the per-batch cap watchlist in the review summary.
- **Operational follow-ups:** commit `batch_030` after owner approval; continue `batch_031` from the remaining 401 unconsumed sentences of `Cleaned_0006.2.json`.

Out of scope: no change to `final_dataset_in_V4.json` or `dataset_summary.json` schemas; the raw source files stay read-only; no external API, database, or UI; standard Python only.

## Capabilities

### Modified Capabilities

- `focused-candidate-generation`: gate-aware candidate prefilter, «به + word» skeleton exception, `STRICT_ZWNJ_ORTHOGRAPHY` allowlist fix, homophone quality and ranking, quota reservation wording, and cap watchlist reporting.

## Impact

- **Code:** `V4/scripts/candidate_generator.py`, `V4/cleaning_pipeline/core/checks.py`, `V4/generation_pipeline/core/staging_engine.py`, and focused unit tests.
- **Reference data:** `V4/dataset_final/AI_Memory/homophones_map.json` (growth and review only; file stays local and untracked).
- **Data unchanged by this change:** dataset records, summaries, and read-only source files.
