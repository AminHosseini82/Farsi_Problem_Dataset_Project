# Tasks

## 1. Adaptive Error Capacity and Span-Aware Candidates

- [ ] 1.1 In `V4/scripts/candidate_generator.py`, add `compute_sentence_error_capacity(sentence, grouped_candidates_by_span, max_errors=4)` that returns `word_count`, `distinct_span_count`, `length_cap`, `density_cap`, `recommended_max_errors`, and `force_count: false`, per PRD FR-2 (`length_cap` 2/3/4 for `<10`, `10..15`, `>=16` words; `density_cap = max(1, floor(word_count * 0.28))`).
- [ ] 1.2 Tag every candidate with `span_id`, `span_start`, `span_end` in `V4/scripts/candidate_generator.py`, raise `max_candidates` default from 5 to 8, and update the selection policy to pick one top candidate per independent span (up to 6 spans) before filling the rest with second alternatives. Keep homophone ranking and ascending `current_count`.
- [ ] 1.3 Update `generate_candidates_for_sentence` to return `error_capacity` next to `candidates` and add `max_errors: int = 4`; verify with a long-sentence test (`word_count >= 16`, 5 spans -> `recommended_max_errors == 4`, `force_count == false`, >= 4 distinct `span_id`) and a short-sentence test (8 words -> `length_cap == 2`, `recommended_max_errors <= 2`).

## 2. Configuration and Micro-Batch Delivery

- [ ] 2.1 In `V4/generation_pipeline/core/config.py`, change `DEFAULT_MICROBATCH_SIZE` from 15 to 12, add a check that `get_next_microbatch` accepts only 10–15, and add config for `MAX_ERRORS_PER_SENTENCE = 4` and `EXCESSIVE_ERROR_DENSITY_THRESHOLD = 0.35`.
- [ ] 2.2 In `V4/generation_pipeline/core/staging_engine.py` (`get_next_microbatch`), pass `max_candidates=8` and attach `error_capacity` and span-tagged candidates to each sentence; confirm quota reservation holds for 12 sentences x up to 4 errors (48 errors) with zero cap-20 violations, and that `prepare-batch` records `max_errors_per_sentence = 4` and `force_max_errors = false` in `Staging/batch_YYY_priorities.json`.
- [ ] 2.3 In `prepare_generation_batch` and the `prepare-batch` CLI, add optional `max_errors_per_sentence` (default 4, valid 1..4) and reject out-of-range values before any work starts; keep the behavior identical with and without `--focus-subcategories`.

## 3. Validation Gates

- [ ] 3.1 In `V4/generation_pipeline/core/staging_engine.py` (`validate_phase2_record` / `validate_gen_microbatch`), use `EMPTY_ERRORS_IN_INJECTION_MODE` for `len(errors) == 0` and `MAX_ERRORS_EXCEEDED` for `len(errors) > 4`; always accept `1 <= len(errors) <= 4` (never reject for 1, 2, or 3 errors).
- [ ] 3.2 Add deterministic multi-error span-overlap and reconstruction validation: reject with `SPAN_OVERLAP_OR_RECONSTRUCTION_CONFLICT` when any two `incorrect_phrase` spans overlap or sequential replacement does not reproduce `correct_text` exactly; keep Partial Retry to return only the failed records.
- [ ] 3.3 Add the soft warning `EXCESSIVE_ERROR_DENSITY_WARNING` when `len(errors) > max(2, floor(word_count * 0.35))`; the record is still staged and the warning is recorded for the review summary.
- [ ] 3.4 Resolve the homophone 2-error cap conflict (`FOCUSED_MAX_ERRORS_WITH_HOMOPHONE`): apply the owner's decision from `design.md` open question 5 (proposed: allow up to 4 errors with one homophone) and update or remove `FOCUSED_ERROR_CAP_EXCEEDED` accordingly.
- [ ] 3.5 Add unit tests: 1, 2, 3, and 4 error records accepted; 5 errors rejected with `MAX_ERRORS_EXCEEDED`; 0 errors rejected with `EMPTY_ERRORS_IN_INJECTION_MODE`; overlapping spans rejected with `SPAN_OVERLAP_OR_RECONSTRUCTION_CONFLICT`; 4 errors in a 9-word sentence staged with `EXCESSIVE_ERROR_DENSITY_WARNING`; valid 4-error record with 4 independent spans passes reconstruction.

## 4. Reporting

- [ ] 4.1 Add `error_count_distribution` (1, 2, 3, 4 errors with counts and shares), `avg_errors_per_sentence`, and capacity-utilization rate to `V4/generation_pipeline/core/summary.py` (`generate_dataset_summary`) and its output `V4/dataset_final/dataset_summary.json`.
- [ ] 4.2 In the review-summary builder used by `finalize-summary` / `batch-diff`, add the same `error_count_distribution` table, a separate section listing 4-error records, the list of `EXCESSIVE_ERROR_DENSITY_WARNING` records, and one positive example of a sentence where the agent picked fewer errors than `recommended_max_errors`.

## 5. Agent Instruction and First Live Batch

- [ ] 5.1 Update the agent workflow documentation/spec text with the 4 No-Force rules from PRD FR-4: aim for the full `recommended_max_errors` only when natural candidates exist; stop early at 1–3 without pressure; at most one candidate per `span_id`; follow `target_tier` rules in multi-error sentences.
- [ ] 5.2 Resolve the remaining open questions in `design.md` (items 1–4) with the dataset owner before implementation starts.
- [ ] 5.3 Run unit tests under `V4/generation_pipeline/tests/` and confirm `final_dataset_in_V4.json`, `old_data_error_phrase_counts.json`, and `Clean_Gemini_Sentenses/` stay unchanged.
- [ ] 5.4 Validate on the first live 200-sentence batch: check `error_count_distribution`, 4-error utilization >= 40% on high-capacity sentences, `avg_errors_per_sentence` in 2.6–3.4, density warnings < 3%, human approval >= 94% (>= 92% on 4-error records), and zero cap-20 violations.
