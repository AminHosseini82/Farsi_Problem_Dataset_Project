# Spec Delta

## Purpose

Fixes and follow-ups for focused generation discovered during live batches 028–030: gate-aware candidate prefilter, orthography skeleton exception for «به + word», `STRICT_ZWNJ_ORTHOGRAPHY` false-positive fix, homophone pool quality and ranking, and documented quota semantics.

## MODIFIED Requirements

### Requirement: Boundary Validation Gates

Validation SHALL add the gates `BOUNDARY_HOMOPHONE_VS_SPELLING` and `ORTHOGRAPHY_SKELETON_MISMATCH`. The first gate rejects a spelling record whose `incorrect_phrase` is a lexicon word (unless excepted) and warns with `LEXICON_WARNING` for homophone records outside the map and lexicon. The second gate requires matching letter skeletons after removing space/ZWNJ and allowed exceptions, including «به + word» joins in both directions.

#### Scenario: Homophone/spelling boundary rejection
- **WHEN** a record labeled `غلط املایی متداول` replaces `صواب` with `ثواب`
- **THEN** the record is rejected with `BOUNDARY_HOMOPHONE_VS_SPELLING`

#### Scenario: Orthography skeleton rejection
- **WHEN** a record labeled `مغایرت با رسم‌الخط معیار` replaces `مضایقه` with `مزایقه`
- **THEN** the record is rejected with `ORTHOGRAPHY_SKELETON_MISMATCH`

#### Scenario: به + word join passes the skeleton gate
- **WHEN** a record labeled `مغایرت با رسم‌الخط معیار` replaces «به همراه» with «بهمراه» or «به عنوان» with «بعنوان»
- **THEN** the skeleton gate accepts the record

#### Scenario: Non-plural word ending in «ها» is not a glued plural
- **WHEN** a correct phrase is the proper name «سها» or the adverb «تنها»
- **THEN** `STRICT_ZWNJ_ORTHOGRAPHY` does not reject the record, while «کتابها» and «درگیریها» are still rejected

### Requirement: Zero-Token Deterministic Candidate Engine

The system SHALL generate and filter error candidates locally with the Python standard library only (zero AI tokens) through three isolated engines: homophone/similar, common misspelling, and orthography. Each sentence SHALL get at most 3–5 candidates. Candidates that validation would reject with certainty SHALL NOT be offered, and curated homophone pairs SHALL rank above `auto_similar_one_letter` fillers.

#### Scenario: Candidate fields
- **WHEN** a focused micro-batch returns candidates for a sentence
- **THEN** each candidate has `subcategory`, `correct_phrase`, `incorrect_phrase`, `tier`, `current_count`, `remaining_quota`, and `diff_metadata`

#### Scenario: Boundary separation on sample sentence
- **WHEN** the engine runs on a sentence containing «صواب», «مضایقه», «به دست», and «هیچ‌کس»
- **THEN** `ثواب` is generated only as a subcategory 1 candidate, `مزایقه` only as a subcategory 2 candidate, and `بدست` and `هیچ‌کس` only as subcategory 3 candidates

#### Scenario: Lexicon negative filter
- **WHEN** the spelling engine runs on `صابون` at tier `common_80`
- **THEN** `سابون` is produced, `ثابون` is not produced, and no valid lexicon word (such as `ثواب` or `حیاط`) appears in subcategory 2 candidates

#### Scenario: Orthography rules stay regex-based
- **WHEN** a sentence has `به دست`, a ZWNJ compound, or a silent ه + suffix pattern at tier `common_80`
- **THEN** the orthography engine offers the matching rule and records its rule/pattern in `diff_metadata`

#### Scenario: Dead candidates are not offered
- **WHEN** a sentence contains «روزنامه‌نگار» or «ترانه‌سرا» at tier `common_80`
- **THEN** `روزنامه‌نگار → روزنامنگار` and `ترانه‌سرا → ترانسرا` are not offered as candidates

#### Scenario: Curated homophone pairs rank first
- **WHEN** a sentence has both a curated homophone pair and an `auto_similar_one_letter` pair
- **THEN** the curated pair appears in the 5-candidate list before the auto filler

### Requirement: Cap-20 Prefilter and Intra-Micro-Batch Quota Reservation

The system SHALL compute each candidate total as `old_data_error_phrase_counts[incorrect_phrase] + pending_counts[incorrect_phrase]`, remove candidates with total >= 20 and forbidden false positives before the micro-batch, sort the rest by current count ascending, and offer at most `remaining_quota` uses of a candidate in the same micro-batch. `remaining_quota` SHALL subtract offers reserved in the current micro-batch; true quota SHALL be recomputed from pending counts on the next fetch.

#### Scenario: Candidate at cap 20 is hidden
- **WHEN** a phrase has cumulative count 20 from the phrase-count file and pending counts
- **THEN** that phrase never appears in `candidates` of `get_next_microbatch`

#### Scenario: Quota one reserved in micro-batch
- **WHEN** a candidate has `remaining_quota == 1` in a 15-sentence micro-batch
- **THEN** it is offered to at most one sentence in that micro-batch and the final cap-20 violations for the batch are zero

#### Scenario: Quota is restored from staged selections on the next fetch
- **WHEN** a candidate offered in 20 sentences of one micro-batch is selected in only 3 records
- **THEN** the next `get_next_microbatch` computes its `remaining_quota` from committed counts plus 3 pending uses

## ADDED Requirements

### Requirement: Homophone Pool Quality and Share Reporting

The system SHALL maintain `homophones_map.json` with owner-reviewed `curated_seed` pairs grown toward 200–400 pairs, SHALL limit contextually unnatural `auto_similar_one_letter` fillers so curated pairs remain visible in the candidate list, and SHALL report the measured homophone share against the 40/30/30 target in `review_summary.md`.

#### Scenario: Homophone shortfall is visible in the review summary
- **WHEN** a focused 200-sentence batch is summarized and the measured homophone share is below 40%
- **THEN** `review_summary.md` reports the measured share for the three subcategories together with the 40/30/30 target
