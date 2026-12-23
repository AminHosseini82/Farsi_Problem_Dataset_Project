# Proposal

## Why

`prd5.1.md` limits the candidate pool to 3–5 flat candidates per sentence. In live focused batches this lets the agent extract only 2–3 errors even on long, high-capacity sentences. Raising the target to 4 errors without a capacity model would push the agent to invent unnatural errors on short sentences and damage dataset quality.

`prd5.2.md` defines an adaptive non-forced error capacity policy: allow 1 to 4 non-overlapping errors per sentence, grow the candidate pool by independent word spans, and require the agent to stop at fewer errors when natural candidates run out.

## What Changes

- **Adaptive error capacity (`compute_sentence_error_capacity`)** in `V4/scripts/candidate_generator.py` (zero AI tokens): compute `word_count`, `distinct_span_count`, `length_cap`, `density_cap`, `recommended_max_errors` (`1..4`), and `force_count: false` for each sentence.
- **Span-aware candidate pool:** tag every candidate with `span_id`, `span_start`, `span_end`; raise `max_candidates` from 5 to 8; pick at least one top candidate from each independent span (up to 6 spans) before filling the rest with alternative candidates.
- **No-Force policy:** `recommended_max_errors` is an upper bound, not a quota. The agent SHALL return exactly as many natural errors as it finds (1, 2, 3, or 4). The review summary SHALL show one example of a sentence where the agent correctly chose 2 errors under `recommended_max_errors = 4`.
- **Micro-batch size 15 -> 12** (configurable 10–15) with intra-micro-batch quota reservation sized for up to 48 errors per micro-batch (12 x 4).
- **Validation upgrades in `validate_and_append_microbatch` / `validate_gen_microbatch`:**
  - accept `1 <= len(errors) <= 4` (never reject for 1, 2, or 3 errors);
  - reject `len(errors) == 0` with `EMPTY_ERRORS_IN_INJECTION_MODE`;
  - reject `len(errors) > 4` with `MAX_ERRORS_EXCEEDED`;
  - reject overlapping spans or failed full reconstruction with `SPAN_OVERLAP_OR_RECONSTRUCTION_CONFLICT`;
  - add soft warning `EXCESSIVE_ERROR_DENSITY_WARNING` when `len(errors) > max(2, floor(word_count * 0.35))`.
- **Error-count reporting:** add `error_count_distribution` (1, 2, 3, and 4 errors), `avg_errors_per_sentence`, and capacity-utilization rate to `Staging/batch_YYY_review_summary.md` and `V4/dataset_final/dataset_summary.json`; list records with `EXCESSIVE_ERROR_DENSITY_WARNING` in the review summary.
- **No change** to the three base candidate engines, `homophones_map.json` / `persian_lexicon.txt` schemas, `correct_text` immutability, cap-20 rule, 80/20 tier lock, or `final_dataset_in_V4.json` record schema. PRD source: `V4/dataset_final/AI_Memory/PRD/prd5.2.md`.

## Capabilities

### Modified Capabilities

- `focused-candidate-generation`: adaptive capacity calculation, span-aware candidate pool with up to 8 candidates, per-span selection policy.
- `spelling-error-injection-staging`: adaptive 1–4 error validation, No-Force policy, 12-sentence micro-batch default.
- `generation-review-and-atomic-commit`: `error_count_distribution` and density-warning reporting in the review summary and dataset summary.

## Impact

- **Code:** `V4/scripts/candidate_generator.py`, `V4/generation_pipeline/core/config.py`, `V4/generation_pipeline/core/staging_engine.py`, `V4/generation_pipeline/core/summary.py`, `V4/generation_pipeline/core/committer.py` (or the review-summary builder), `V4/generation_pipeline/gen_tool.py`, and tests under `V4/generation_pipeline/tests/`.
- **Data:** no changes to `Clean_Gemini_Sentenses/`; production files stay untouched until `commit-batch --approve`.
