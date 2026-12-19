# Design

## Context

Batches 028, 029, and 030 created 199, 199, and 200 focused staged records from `Cleaned_0006.2.json` (dataset grew 7461 → 7658 → 7857; batch_030 is staged and not yet committed). All chosen errors were `candidate` (100%), `realistic` (100%), with zero `LEXICON_WARNING`. Measured subcategory shares:

| Batch | Errors | Spelling | Orthography | Homophone |
| --- | ---: | ---: | ---: | ---: |
| 028 | — | — | — | 3.6% |
| 029 | 341 | 180 (52.8%) | 119 (34.9%) | 42 (12.3%) |
| 030 | 385 | 208 (54.0%) | 145 (37.7%) | 32 (8.3%) |

The 40/30/30 target is not met because natural homophone candidates are scarce and gate-rejected candidates reduce the effective choices.

## Decisions

### D1 — Gate-aware candidate prefilter

Filter candidates in `candidate_generator.py` with the same rules validation applies, so `get_next_microbatch` offers only candidates that can pass:

- Do not emit `silent_he_zwnj_deletion` candidates that remove «ه» and change the letter skeleton (e.g. `روزنامه‌نگار → روزنامنگار`). Offer only orthography forms that satisfy `orthography_skeletons_match`.
- Keep `zwnj_deletion` and `zwnj_to_space` forms that preserve the skeleton.
- This reduces wasted candidate slots and validator retries.

### D2 — «به + word» skeleton exception

`orthography_skeletons_match` currently skips its exception when `s_inc.startswith("به")`. For «به همراه → بهمراه» and «به عنوان → بعنوان», the incorrect form begins with ب + ه, so the condition misfires. Decision: compare both directions explicitly (drop the «ه» of «به» in the correct phrase when `s_inc == "ب" + s_cor[2:]`, and drop the «ه» in the incorrect phrase when `s_cor == "ب" + s_inc[2:]`), regardless of the second letter. Add regression tests for «به دست»، «به همراه»، and «به عنوان».

### D3 — `STRICT_ZWNJ_ORTHOGRAPHY` false positive

The glued-plural regex flags any word ending in «ها» without ZWNJ unless allowlisted; «سها» (proper name) was flagged in B030-S0049. Decision: exempt words whose stem is not a plausible plural base (e.g. stem not in the lexicon, or word length ≤ 3), while keeping rejection for real glued plurals like `کتابها` and `درگیریها`. Keep «تنها» and similar adverbs allowlisted.

### D4 — Homophone pool quality and ranking

- 28 `curated_seed` pairs are too few for a 40% share. Target: grow to 200–400 owner-reviewed pairs (`pair`, `meanings`, `tier`, `source: curated_seed`), adding contextually natural pairs collected from the corpus (e.g. `خواست/خاست`, `سید/صید`, `قالب/غالب`, `حوزه/حوضه`, `واحد/وارد`, `استاد/استان`, `ادامه/اداره`, `قسمت/قیمت`, `نصر/نثر`, `حرم/هرم`, `صفر/سفر`).
- Rank `curated_seed` and `auto_sound_class` above `auto_similar_one_letter`; limit `auto_similar_one_letter` fillers so natural curated pairs stay in the top 5 candidates.
- Continue to report the measured homophone share and the gap against 40% in `review_summary.md`.

### D5 — Quota reservation semantics

`remaining_quota` in a micro-batch is `cap − committed_count − pending_count − offers_reserved_in_this_microbatch`. Offers are reserved conservatively so the agent cannot exceed the cap by choosing the same candidate in several sentences. Actual quota is recomputed from pending counts on the next `get_next_microbatch` or after validation. Decision: keep the conservative behavior and document it in the spec and the candidate generator docstring; do not change counting to selections-only.

### D6 — Cap watchlist

Monitor cumulative `incorrect_phrase` totals in `review_summary.md` (already present as the Cap-20 watchlist). Current near-cap pairs: `قالب → غالب` 19/20 and `میماند → میماند` 16/20. When a pair reaches 20, the prefilter hides it; recurring date sentences must use other natural candidates.

## Operational Follow-ups

- Commit and push `batch_030` only after explicit owner approval.
- Build `batch_031` from the remaining 401 unconsumed sentences of `Cleaned_0006.2.json` with the same 10 micro-batch flow (200 sentences, 160 common_80 + 40 rare_20).
- Re-check the source remainder after batch_031 and plan the following batch.

## Risks

- Growing the homophone map with unreviewed pairs could add unnatural candidates; every new pair must be reviewed by the owner.
- Changing `_GLUED_CONNECTOR_HA_RE` logic must not weaken rejection of true glued plurals; add regression tests for both sides.
