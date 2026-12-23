# Spec Delta

## Purpose

Adds error-count distribution and density-warning reporting for human review under the adaptive 1–4 error policy of `prd5.2.md`.

## ADDED Requirements

### Requirement: Error Count Distribution Reporting

The system SHALL report in `Staging/batch_YYY_review_summary.md` and `V4/dataset_final/dataset_summary.json` the `error_count_distribution` (counts and shares for 1, 2, 3, and 4 errors), `avg_errors_per_sentence`, and the capacity-utilization rate `actual_errors / sum(recommended_max_errors)`.

#### Scenario: Review summary shows error-count distribution
- **WHEN** `finalize-summary` runs on a completed batch
- **THEN** `review_summary.md` contains the 1/2/3/4 error distribution table, average errors per sentence, and capacity-utilization rate

#### Scenario: Dataset summary carries error-count distribution
- **WHEN** `generate-summary` runs after an approved commit
- **THEN** `dataset_summary.json` contains `error_count_distribution` and `avg_errors_per_sentence`

### Requirement: Density Warning and 4-Error Review Lists

The review summary SHALL include a separate section for 4-error records and the full list of records with `EXCESSIVE_ERROR_DENSITY_WARNING`.

#### Scenario: Density warnings are listed for review
- **WHEN** a batch contains records flagged with `EXCESSIVE_ERROR_DENSITY_WARNING`
- **THEN** `review_summary.md` lists every such record and the 4-error records in separate sections

### Requirement: No-Force Review Evidence

The review summary SHALL show at least one example of a sentence with `recommended_max_errors == 4` that was accepted with fewer than 4 errors, so the human reviewer can confirm no forced errors were added.

#### Scenario: Positive early-stop example present
- **WHEN** a batch contains a sentence with `recommended_max_errors == 4` and fewer than 4 accepted errors
- **THEN** the review summary lists one such record with its accepted error count
