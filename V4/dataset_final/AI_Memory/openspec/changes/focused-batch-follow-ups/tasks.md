# Tasks

## 1. Gate-Aware Candidate Prefilter

- [x] 1.1 In `V4/scripts/candidate_generator.py`, drop candidates that validation would reject with certainty: remove `silent_he_zwnj_deletion` candidates that delete «ه» and change the skeleton (e.g. `ترانه‌سرا → ترانسرا`, `روزنامه‌نگار → روزنامنگار`), and check every orthography candidate with `orthography_skeletons_match` before adding it.
- [x] 1.2 Add focused unit tests: no offered candidate is later rejected by `ORTHOGRAPHY_SKELETON_MISMATCH` on a sample of batch_029 and batch_030 sentences.

## 2. Skeleton Helper Fix («به + word»)

- [x] 2.1 Fix `orthography_skeletons_match` so «به همراه → بهمراه»، «به عنوان → بعنوان»، and «به دست → بدست» all match, regardless of the second letter of the joined form.
- [x] 2.2 Add regression tests for «به دست»، «به همراه»، «به عنوان»، and a negative case (a skeleton-changing replacement must still fail).

## 3. STRICT_ZWNJ_ORTHOGRAPHY False Positive

- [x] 3.1 Refine the glued plural check in `V4/cleaning_pipeline/core/checks.py` so non-plural words such as «سها» are not flagged, while true glued plurals (`کتابها`، `درگیریها`، `مقامها`) still are.
- [x] 3.2 Add tests for «سها» (accepted), «کتابها» and «درگیریها» (rejected), and «تنها» (accepted).

## 4. Homophone Quality and Ranking

- [ ] 4.1 Expand `V4/dataset_final/AI_Memory/homophones_map.json` with owner-reviewed `curated_seed` pairs toward 200–400 pairs, cross-checked against `persian_lexicon.txt`. (Progress 2026-12-20: expanded from 28 to 93 curated pairs via `scripts/build_lexicon_resources.py`; all words in lexicon; owner approved the 93 pairs on 2026-12-20; expansion toward 200–400 pairs still open.)
- [x] 4.2 In candidate ranking, place `curated_seed` and `auto_sound_class` above `auto_similar_one_letter`, and limit `auto_similar_one_letter` fillers so curated pairs remain visible in the 5-candidate list.
- [x] 4.3 Confirm in the next batch review summary that the homophone share is reported and moves toward the 40% target (record the gap if still below). batch_031 summary: homophone 57/389 (14.7%), spelling 162 (41.6%), orthography 170 (43.7%) — share rose from 8.3% in batch_030 but is still below the 40% target. batch_032 summary: homophone 53/392 (13.5%), spelling 160 (40.8%), orthography 179 (45.7%) — share unchanged; only 53 sentences had a natural homophone candidate, because the rest had only `auto_similar_one_letter` fillers, which are skipped.

## 5. Documentation and Watchlist

- [x] 5.1 Document `remaining_quota` semantics (conservative per-offer reservation inside a micro-batch, recomputed from pending counts on the next fetch) in the spec and the candidate generator docstring.
- [x] 5.2 Keep the Cap-20 watchlist in `review_summary.md` and confirm the near-cap pairs (`قالب → غالب` 19/20, `میماند → میماند` 16/20) stay visible.

## 6. Operational Follow-ups

- [x] 6.9 Build `batch_045` from the first 200 unconsumed sentences of `Cleaned_0006.5.json` (indices 1–200; 957 sentences remain in the file). Done 2026-12-23: 200 staged, 0 deferred, 0 flagged, 0 cap-20 rejections, 400 errors (homophone 33 = 8.2%, spelling 54 = 13.5%, orthography 313 = 78.2%), tier ratio 160 common_80 / 40 rare_20, review summary at `Staging/batch_045_review_summary.md`; approved and committed 2026-12-23 (data commit `36e54a2`, 10623 -> 10823 records).

- [x] 6.8 Build `batch_044` from the last 122 unconsumed sentences of `Cleaned_0006.4.json` (indices 884–1005, only this file; `Cleaned_0006.5.json` kept untouched). Done 2026-12-22: 121 staged, 1 deferred (`B044-S0103`: no eligible focused candidate), 242 errors (homophone 45 = 18.6%, spelling 88 = 36.4%, orthography 109 = 45.0%), 0 flagged, 0 cap-20 rejections, review summary at `Staging/batch_044_review_summary.md`; approved and committed 2026-12-22 (data commit `1dfe64e`, 10502 -> 10623 records). All sentences of `Cleaned_0006.4.json` are now consumed.

- [x] 6.7 Build `batch_043` from the next 200 unconsumed sentences of `Cleaned_0006.4.json` (indices 684–883). Done 2026-12-22: 200 staged, 0 rejected/deferred/flagged, 400 errors (homophone 63 = 15.8%, spelling 167 = 41.8%, orthography 170 = 42.5%), 0 cap-20 rejections, review summary at `Staging/batch_043_review_summary.md`; approved and committed 2026-12-22 (data commit `bd18880`, 10302 -> 10502 records).

- [x] 6.1 After explicit owner approval, commit `batch_030` (`commit-batch --batch-id batch_030 --approve`, restore `old_data_error_phrase_counts.json`, `git add -f final_dataset_in_V4.json`, commit `7857 -> 8057` records). Done 2026-12-20 (data commit `ef1b762`); pushed to `origin/dev_amin` on 2026-12-20.
- [x] 6.2 Build `batch_031` from the remaining 401 unconsumed sentences of `Cleaned_0006.2.json` with the same micro-batch flow and re-check the remaining source count. Done 2026-12-20: 200 sentences staged in 14 micro-batches, 0 rejected/deferred/flagged, 389 errors, review summary at `Staging/batch_031_review_summary.md`; approved and committed 2026-12-20 (data commit `704c31e`, 8057 -> 8257 records). batch_032 built from the next 200 sentences (indices 801–1000): 198 staged, 2 deferred (only `auto_similar_one_letter` fillers existed), 392 errors, review summary at `Staging/batch_032_review_summary.md`; approved and committed 2026-12-20 (data commit `f92594d`, 8257 -> 8455 records). 196 clean sentences remain for a possible partial batch_033.
- [x] 6.3 Build `batch_033` from the next 200 unconsumed clean sentences (1 from `Cleaned_0006.2.json`, 199 from `Cleaned_0006.3.json`). Done 2026-12-20: 199 staged, 1 deferred (`B033-S0014`: no eligible focused candidate), 377 errors (homophone 51 = 13.5%, spelling 158 = 41.9%, orthography 168 = 44.6%), 0 rejected, 0 cap-20 rejections, review summary at `Staging/batch_033_review_summary.md`; approved and committed 2026-12-20 (data commit `c032d33`, 8455 -> 8654 records).
- [x] 6.6 Build `batch_042` from the next 200 unconsumed sentences of `Cleaned_0006.4.json` (indices 484–683). Done 2026-12-22: 200 staged, 0 rejected/deferred/flagged, 399 errors (homophone 88 = 22.1%, spelling 149 = 37.3%, orthography 162 = 40.6%), 0 cap-20 rejections, review summary at `Staging/batch_042_review_summary.md`; approved and committed 2026-12-22 (10102 -> 10302 records).
- [x] 6.5 Build `batch_041` from the next 200 unconsumed sentences of `Cleaned_0006.4.json` (indices 284–483). Done 2026-12-22: 200 staged, 0 rejected/deferred/flagged, 400 errors (homophone 78 = 19.5%, spelling 175 = 43.8%, orthography 147 = 36.8%), 0 cap-20 rejections, review summary at `Staging/batch_041_review_summary.md`; approved and committed 2026-12-22 (data commit `d4f2432`, 9902 -> 10102 records).
- [x] 6.4 Finish all remaining unconsumed clean sentences with the focused pipeline (`batch_034`–`batch_040`). Done 2026-12-20: `batch_034`–`batch_039` processed the remaining unconsumed sentences of `Cleaned_0006.3.json` and `Cleaned_0006.4.json` (1283 staged, 3 deferred; 2160 errors; committed `23b6551`, `1cdb6ca`, `79131ef`, `0a94893`, `0bb4300`, `debce21`, 8654 -> 9737 records). `batch_040` processed the 175 leftovers (162 previously flagged sentences of `Cleaned_0006.json` plus 13 previously deferred sentences): 165 staged, 4 deferred, 6 flagged `FLAGGED_DIRTY_SOURCE` (2 subject-verb agreement mismatches, 1 unusual word, 1 wrong compound, 2 context-dependent fragments); 330 errors; committed `5bc4a44`, 9737 -> 9902 records. Source exhausted: 0 unconsumed sentences remain with pipeline state.
