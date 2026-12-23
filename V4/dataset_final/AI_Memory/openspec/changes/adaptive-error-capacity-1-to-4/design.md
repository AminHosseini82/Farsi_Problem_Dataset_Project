# Design

## Context

The focused pipeline (`prd5.1.md`) runs three zero-token candidate engines (homophone, spelling, orthography), offers up to 5 flat candidates per sentence, and feeds 15-sentence micro-batches. Batch reviews (033–044) show ~2 errors per sentence on average, because long sentences rarely receive more than 5 candidates and the 5 are not guaranteed to sit on independent spans.

`prd5.2.md` wants up to 4 non-overlapping natural errors in long sentences, without forcing errors into short sentences. Current code facts that shape this change:

- `V4/scripts/candidate_generator.py`: `generate_candidates_for_sentence(..., max_candidates=5)`; no `span_id` field yet.
- `V4/generation_pipeline/core/config.py`: `DEFAULT_MICROBATCH_SIZE = 15`, `FOCUSED_MAX_ERRORS = 4`, `FOCUSED_MAX_ERRORS_WITH_HOMOPHONE = 2`.
- `V4/generation_pipeline/core/staging_engine.py`: `validate_phase2_record` rejects empty errors with `EMPTY_ERRORS_FORBIDDEN` and `len(errors) > 4` with `TOO_MANY_ERRORS`; `_focused_gate_failures` rejects homophone sentences with more than 2 errors (`FOCUSED_ERROR_CAP_EXCEEDED`).
- Review summary is produced via `batch-diff` / `finalize-summary`; dataset summary via `generate_dataset_summary` in `V4/generation_pipeline/core/summary.py`.

## Goals / Non-Goals

**Goals:**

- Compute a deterministic per-sentence capacity object (`recommended_max_errors` in `1..4`, `force_count: false`) with zero AI tokens.
- Offer candidates grouped by non-overlapping word spans, up to 8 candidates, so the agent can reach 4 errors when natural candidates exist.
- Make validation accept 1, 2, 3, or 4 errors without penalty and reject only 0 errors or more than 4.
- Prevent overlapping replacements with a deterministic reconstruction test.
- Report error-count distribution and density warnings to the human reviewer.

**Non-Goals:**

- Forcing 4 errors (or 2 errors) on any sentence.
- Allowing 5 or more errors.
- Changing the three base candidate engines, reference data formats, or the final dataset record schema.
- Using an external API.

## Decisions

### D1 — Capacity formula (PRD FR-2)

`recommended_max_errors = min(4, distinct_span_count, length_cap, density_cap)` when `distinct_span_count >= 1`:

- `length_cap`: `2` if `word_count < 10`; `3` if `10 <= word_count < 16`; `4` if `word_count >= 16`.
- `density_cap`: `max(1, floor(word_count * 0.28))`.
- `force_count`: always `false`.

### D2 — Span-aware candidate pool (PRD FR-3)

- Every candidate carries `span_id`, `span_start`, `span_end` (character offsets in `correct_text`).
- `max_candidates = 8`; first pick one top candidate per independent span (up to 6 spans), then fill remaining slots with second alternatives (for example a homophone next to a spelling candidate).
- Span ranking keeps `current_count` ascending and subcategory 1 (homophone) first.
- At most one candidate per `span_id` may be chosen by the agent.

### D3 — Micro-batch size and quota (PRD FR-5)

- `DEFAULT_MICROBATCH_SIZE` changes from 15 to 12; allowed range 10–15.
- Intra-micro-batch quota reservation must hold when a 12-sentence micro-batch carries up to 48 errors; no incorrect phrase may pass cap 20 across offers in one micro-batch.

### D4 — Validation codes (PRD FR-6)

| Condition | Code |
| --- | --- |
| `len(errors) == 0` | `EMPTY_ERRORS_IN_INJECTION_MODE` |
| `len(errors) > 4` | `MAX_ERRORS_EXCEEDED` |
| overlapping spans or reconstruction mismatch | `SPAN_OVERLAP_OR_RECONSTRUCTION_CONFLICT` |
| `len(errors) > max(2, floor(word_count * 0.35))` | `EXCESSIVE_ERROR_DENSITY_WARNING` (soft, record still staged) |

Current `EMPTY_ERRORS_FORBIDDEN` and `TOO_MANY_ERRORS` messages map to the new codes; keep the old wording in the message text for traceability if tests rely on it.

### D5 — Reporting (PRD FR-7)

Add to `review_summary.md` and `dataset_summary.json`:

- counts and shares of sentences with 1, 2, 3, and 4 errors (`error_count_distribution`);
- `avg_errors_per_sentence`;
- capacity utilization: `actual_errors / sum(recommended_max_errors)`;
- list of records with `EXCESSIVE_ERROR_DENSITY_WARNING`;
- a separate section for 4-error records;
- one positive example of a sentence where the agent correctly chose fewer errors than `recommended_max_errors`.

## Open Questions (from PRD §8; need owner confirmation before implementation)

1. **Length thresholds:** keep `<10 -> 2`, `10..15 -> 3`, `>=16 -> 4`, or lower the 4-error threshold (e.g. `>=14`) based on real sentence lengths in `Clean_Gemini_Sentenses`?
2. **Subcategory mix in a 4-error sentence:** must the 4 errors come from several subcategories, or is repeating one subcategory (e.g. 4 spelling errors) also acceptable?
3. **Who builds `incorrect_text`:** the agent writes `incorrect_text` and Python validates it (current behavior), or the agent returns `selected_candidates` plus explanations and Python builds `incorrect_text` from `(span_start, span_end)`?
4. **`rare_20` in a 4-error sentence:** is at least 1 `rare_20` error (plus 3 `common_80`) enough, or must all errors be `rare_20`?
5. **Conflict with the existing homophone cap:** `prd5.1.md` caps a focused sentence that has a homophone error at 2 total errors (`FOCUSED_MAX_ERRORS_WITH_HOMOPHONE = 2`). `prd5.2.md` FR-1 says 1–4 errors are always valid and never rejected. This change proposes removing the 2-error homophone cap so a homophone sentence can have up to 4 errors (the one-homophone + others mix from FR-4). Owner must confirm.

## Risks / Trade-offs

- **Implicit pressure to fill 4 errors:** mitigated by `force_count: false`, the No-Force rule in the agent instructions, a positive example of 2-of-4, and a separate 4-error section in the review summary (KPI: 4-error human approval >= 92%).
- **Multi-span replacement drift:** mitigated by one-candidate-per-`span_id`, deterministic overlap and reconstruction validation, and Partial Retry for only failed records.
- **Faster cap-20 saturation:** a ~3.2 errors/sentence average produces ~640 errors per 200-sentence batch; mitigated by strict quota reservation and ascending `current_count` order.
- **Output truncation:** mitigated by a 12-sentence micro-batch (up to 96 candidates) instead of 15.
