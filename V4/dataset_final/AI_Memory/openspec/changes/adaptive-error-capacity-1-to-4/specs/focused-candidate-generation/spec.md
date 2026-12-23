# Spec Delta

## Purpose

Upgrades focused candidate generation for the adaptive 1–4 error capacity policy in `prd5.2.md`: deterministic sentence capacity, span-aware candidate pool with up to 8 candidates, and per-span selection.

## ADDED Requirements

### Requirement: Adaptive Sentence Error Capacity

The system SHALL compute, with zero AI tokens and before sending a sentence to the agent, an `error_capacity` object with `word_count`, `distinct_span_count`, `length_cap`, `density_cap`, `recommended_max_errors`, and `force_count: false`.

#### Scenario: Capacity on a long sentence
- **WHEN** a sentence has 20 words and 5 independent spans with valid candidates
- **THEN** `error_capacity.recommended_max_errors == 4` and `force_count == false`

#### Scenario: Capacity on a short sentence
- **WHEN** a sentence has 8 words and several candidate spans
- **THEN** `length_cap == 2` and `recommended_max_errors <= 2`

### Requirement: Capacity Caps by Length and Density

`length_cap` SHALL be `2` for `word_count < 10`, `3` for `10 <= word_count < 16`, and `4` for `word_count >= 16`. `density_cap` SHALL be `max(1, floor(word_count * 0.28))`. `recommended_max_errors` SHALL be `min(4, distinct_span_count, length_cap, density_cap)` when `distinct_span_count >= 1`.

#### Scenario: Density cap limits a medium sentence
- **WHEN** a sentence has 11 words and 5 independent spans
- **THEN** `length_cap == 3`, `density_cap == 3`, and `recommended_max_errors == 3`

#### Scenario: Capacity is deterministic
- **WHEN** `get_next_microbatch` runs again after a pause with the same state
- **THEN** `error_capacity` and the ordered candidate list are identical

### Requirement: Span-Aware Candidate Pool

Each candidate SHALL carry `span_id`, `span_start`, and `span_end` (character offsets in `correct_text`). The system SHALL raise the per-sentence candidate limit from 5 to 8 and pick at least one top candidate from each independent span (up to 6 spans) before filling the remaining slots with second alternatives. Span ranking SHALL keep ascending `current_count` and homophone (subcategory 1) priority.

#### Scenario: Four-error sentence receives at least four spans
- **WHEN** a long sentence has valid candidates on 5 independent spans
- **THEN** `get_next_microbatch` returns at least 4 candidates with different `span_id` values, up to 8 candidates total

#### Scenario: At most one error per span
- **WHEN** the agent selects two candidates with the same `span_id`
- **THEN** validation rejects the record with `SPAN_OVERLAP_OR_RECONSTRUCTION_CONFLICT`

## MODIFIED Requirements

### Requirement: Zero-Token Deterministic Candidate Engine

The system SHALL generate and filter error candidates locally with the Python standard library only (zero AI tokens) through three isolated engines: homophone/similar, common misspelling, and orthography. Each sentence SHALL receive up to 8 candidates selected with the span-aware pool; candidates that validation would reject with certainty SHALL NOT be offered, and curated homophone pairs SHALL rank above `auto_similar_one_letter` fillers.

#### Scenario: Candidate fields
- **WHEN** a focused micro-batch returns candidates for a sentence
- **THEN** each candidate has `span_id`, `span_start`, `span_end`, `subcategory`, `correct_phrase`, `incorrect_phrase`, `tier`, `current_count`, `remaining_quota`, and `diff_metadata`

#### Scenario: Boundary separation on sample sentence
- **WHEN** the engine runs on a sentence containing «صواب», «مضایقه», «به دست», and «هیچ‌کس»
- **THEN** `ثواب` is generated only as a subcategory 1 candidate, `مزایقه` only as a subcategory 2 candidate, and `بدست` and `هیچ‌کس` only as subcategory 3 candidates

#### Scenario: Lexicon negative filter
- **WHEN** the spelling engine runs on `صابون` at tier `common_80`
- **THEN** `سابون` is produced, `ثابون` is not produced, and no valid lexicon word (such as `ثواب` or `حیاط`) appears in subcategory 2 candidates

#### Scenario: Orthography rules stay regex-based
- **WHEN** a sentence has `به دست`, a ZWNJ compound, or a silent ه + suffix pattern at tier `common_80`
- **THEN** the orthography engine offers the matching rule and records its rule/pattern in `diff_metadata`

## REMOVED Requirements

### Requirement: Per-Sentence Error Cap in Focused Mode

(Pending owner confirmation; see open question 5 in `design.md`.) The 1–2 cap on sentences with a homophone error is replaced by the adaptive 1–4 range with at most one error per span; a homophone sentence may hold 1–4 errors.
