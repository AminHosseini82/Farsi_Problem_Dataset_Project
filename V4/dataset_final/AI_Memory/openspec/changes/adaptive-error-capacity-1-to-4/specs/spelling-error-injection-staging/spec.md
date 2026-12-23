# Spec Delta

## Purpose

Applies the adaptive, non-forced 1–4 error policy of `prd5.2.md` to micro-batch delivery and validation in Phase 2.

## MODIFIED Requirements

### Requirement: 14-Subcategory Injection Policy and Zero Empty-Error Records

In micro-batches of 10–15 sentences (default 12), each accepted sentence SHALL inject 1 to 4 `اشکالات املایی و واژگانی` errors (~80% realistic, ~20% legal edge-case). Validation SHALL accept 1, 2, 3, or 4 errors and SHALL never reject a record only because it has fewer than 4 errors. `recommended_max_errors` is an upper bound, not a required count.

#### Scenario: Rejecting an empty-error submission
- **WHEN** a Phase-2 staging candidate includes `"errors": []`
- **THEN** validation rejects the candidate with `EMPTY_ERRORS_IN_INJECTION_MODE` and instructs the agent either to inject a valid canonical Spelling & Lexical error or defer the sentence to `deferred_for_other_categories.json`

#### Scenario: Fewer errors than capacity is accepted
- **WHEN** a sentence has `recommended_max_errors == 4` and the agent returns 1, 2, or 3 natural errors
- **THEN** validation accepts and stages the record without warning or rejection

#### Scenario: Deferring a sentence unsuitable for Spelling & Lexical errors
- **WHEN** a locked clean sentence offers no natural opportunity for any of the 14 subcategories without exceeding repetition caps
- **THEN** the system logs the `sentence_id` and `correct_text` into `Staging/deferred_for_other_categories.json` and excludes it from `batch_YYY_staging.json`

### Requirement: Multi-Layer Phase-2 Validation and Staging Checkpointing

Before checkpointing into `Staging/batch_YYY_staging.json` (`UTF-8`, `ensure_ascii=False`, `indent=4`), the system SHALL verify 5-key schema, non-overlapping span reconstruction, canonical subcategory names, forbidden false positives, `correct_phrase` orthography, and literal letter claims in `explanation`. It SHALL also enforce the adaptive 1–4 error gates and record soft density warnings.

#### Scenario: Checkpointing a valid 15-sentence micro-batch
- **WHEN** a 15-sentence error-injected micro-batch passes all schema, immutability, reconstruction, cap-20, false-positive, and explanation checks
- **THEN** the system atomically appends those records to `Staging/batch_YYY_staging.json`, updates `Staging/batch_YYY_pending_counts.json`, and advances checkpoint progress in `AI_Memory/pipeline_state.json`

#### Scenario: Five errors are rejected
- **WHEN** a record has 5 errors
- **THEN** validation rejects it with `MAX_ERRORS_EXCEEDED`

#### Scenario: Overlapping spans are rejected
- **WHEN** two errors in a record overlap on the same words or sequential replacement does not reproduce `correct_text` exactly
- **THEN** validation rejects the record with `SPAN_OVERLAP_OR_RECONSTRUCTION_CONFLICT` and returns only that record for fix

#### Scenario: Dense short sentence gets a soft warning
- **WHEN** a 9-word sentence is accepted with 4 errors (`len(errors) > max(2, floor(word_count * 0.35))`)
- **THEN** the record is staged and flagged with `EXCESSIVE_ERROR_DENSITY_WARNING` in the validation output and review summary

### Requirement: Two-Phase Repetition Cap of 20 on Error Phrase Pairs

The system SHALL enforce a hard cap of `20` occurrences per `(incorrect_phrase, correct_phrase)` pair across committed counts in `old_data_error_phrase_counts.json` plus uncommitted counts in `Staging/batch_YYY_pending_counts.json`, without modifying `old_data_error_phrase_counts.json` during Phase 2. Intra-micro-batch quota reservation SHALL hold for up to 48 errors per 12-sentence micro-batch.

#### Scenario: Rejecting phrase at or above pair limit 20
- **WHEN** a candidate error proposes an `(incorrect_phrase, correct_phrase)` pair whose committed count plus `pending_counts` equals `20` (candidate would make `21`)
- **THEN** `check-phrase-limits` and micro-batch validation return `REJECTED (limit_exceeded)` so the agent supplies an alternative under-cap error

#### Scenario: Accepting count 19 once and rejecting second use in same batch
- **WHEN** an `(incorrect_phrase, correct_phrase)` pair has committed count `19` and `pending_counts` `0`
- **THEN** the first valid micro-batch occurrence is `ACCEPTED` (bringing pending total to `20`), and any second occurrence in the same batch is `REJECTED (limit_exceeded)`

#### Scenario: Quota holds under 4 errors per sentence
- **WHEN** a 12-sentence micro-batch has up to 4 errors per sentence
- **THEN** no incorrect phrase exceeds remaining quota inside that micro-batch and the final cap-20 violations are zero

## ADDED Requirements

### Requirement: No-Force Agent Policy

The agent contract SHALL state four rules: (1) choose all 4 errors only when 4 natural, independent candidates exist; (2) stop early at 3, 2, or 1 errors without pressure; (3) choose at most one error per `span_id`; (4) follow `target_tier` rules in multi-error sentences.

#### Scenario: Agent stops early without penalty
- **WHEN** a sentence has `recommended_max_errors == 4` but only 2 natural candidates
- **THEN** the agent returns 2 errors and the record is staged without a quality warning

#### Scenario: Tier rules in a 4-error sentence
- **WHEN** a sentence with `target_tier = common_80` receives 4 errors
- **THEN** all 4 errors are `common_80`; for a `rare_20` sentence, at least one (or a majority) are `rare_20` with the rest from either tier, keeping the 80/20 ratio within ±2%
