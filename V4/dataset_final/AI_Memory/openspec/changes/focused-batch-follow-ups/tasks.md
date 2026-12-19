# Tasks

## 1. Gate-Aware Candidate Prefilter

- [ ] 1.1 In `V4/scripts/candidate_generator.py`, drop candidates that validation would reject with certainty: remove `silent_he_zwnj_deletion` candidates that delete «ه» and change the skeleton (e.g. `ترانه‌سرا → ترانسرا`, `روزنامه‌نگار → روزنامنگار`), and check every orthography candidate with `orthography_skeletons_match` before adding it.
- [ ] 1.2 Add focused unit tests: no offered candidate is later rejected by `ORTHOGRAPHY_SKELETON_MISMATCH` on a sample of batch_029 and batch_030 sentences.

## 2. Skeleton Helper Fix («به + word»)

- [ ] 2.1 Fix `orthography_skeletons_match` so «به همراه → بهمراه»، «به عنوان → بعنوان»، and «به دست → بدست» all match, regardless of the second letter of the joined form.
- [ ] 2.2 Add regression tests for «به دست»، «به همراه»، «به عنوان»، and a negative case (a skeleton-changing replacement must still fail).

## 3. STRICT_ZWNJ_ORTHOGRAPHY False Positive

- [ ] 3.1 Refine the glued plural check in `V4/cleaning_pipeline/core/checks.py` so non-plural words such as «سها» are not flagged, while true glued plurals (`کتابها`، `درگیریها`، `مقامها`) still are.
- [ ] 3.2 Add tests for «سها» (accepted), «کتابها» and «درگیریها» (rejected), and «تنها» (accepted).

## 4. Homophone Quality and Ranking

- [ ] 4.1 Expand `V4/dataset_final/AI_Memory/homophones_map.json` with owner-reviewed `curated_seed` pairs toward 200–400 pairs, cross-checked against `persian_lexicon.txt`.
- [ ] 4.2 In candidate ranking, place `curated_seed` and `auto_sound_class` above `auto_similar_one_letter`, and limit `auto_similar_one_letter` fillers so curated pairs remain visible in the 5-candidate list.
- [ ] 4.3 Confirm in the next batch review summary that the homophone share is reported and moves toward the 40% target (record the gap if still below).

## 5. Documentation and Watchlist

- [ ] 5.1 Document `remaining_quota` semantics (conservative per-offer reservation inside a micro-batch, recomputed from pending counts on the next fetch) in the spec and the candidate generator docstring.
- [ ] 5.2 Keep the Cap-20 watchlist in `review_summary.md` and confirm the near-cap pairs (`قالب → غالب` 19/20, `میماند → میماند` 16/20) stay visible.

## 6. Operational Follow-ups

- [ ] 6.1 After explicit owner approval, commit and push `batch_030` (`commit-batch --batch-id batch_030 --approve`, restore `old_data_error_phrase_counts.json`, `git add -f final_dataset_in_V4.json`, commit `7857 -> 8057` records).
- [ ] 6.2 Build `batch_031` from the remaining 401 unconsumed sentences of `Cleaned_0006.2.json` with the same 10 micro-batch flow and re-check the remaining source count.
