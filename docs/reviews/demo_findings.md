# Demo findings (local end-to-end run against devserver)

Run: `make demo` (devserver :5055 -> pipeline --check / --dry-run / run -> review app :5050), then
`scripts/demo_apply.py` (all pending except needs_review, via store.claim_for_apply + executor.apply_proposal)
and `scripts/verify_crm.py`. Also approved the Amberly CHOW proposal through the review app's
approve form: CRM writes were exactly POST new account (parent ACC-1000) + PATCH old account
`{chow_current_account}` only. Before applying: verify_crm exit 1 (6 SOP errors); after: exit 0.
pytest: all pass. No crashes or executor failures found.

## Findings (existing modules, not edited)

1. **Stale with no revenue/AR is set `Inactive`, README says stale -> `Needs Review`** (matcher.py,
   stale block: `status = "Needs Review" if has_money else "Inactive"`). README "Stale accounts" says
   accounts are never closed automatically. One of the two must change.
2. **Street-number change is treated as a different location.** `score_pair` halves the address
   score when street numbers differ, so "Bellhaven of Granville" (same name, city, zip; 1450 -> 1500
   Newark Granville Rd) scores 0.666 < 0.72 and becomes `new_account` + `needs_review`. If the reviewer
   approves the new account, the next run proposes the old account as `stale` (seen in the demo). Consider
   boosting name+zip exact matches or making the review UI show the pair together.
3. **Applied proposals are re-produced every run** (parent_conflict on the decoy, duplicate groups whose
   losers are already `Inactive` + `duplicate_of_account`). The store's decided-row block hides them
   ("already proposed/decided: 4"), so it is harmless, but the matcher pool should skip accounts with
   `duplicate_of_account` set / inactive status, and find_parents should skip a parent already flagged
   `Needs Review`, or this noise grows.

## Resolution (final integration)

1. Kept code behavior; README/WRITEUP/ARCHITECTURE/SUBMISSION/DEMO_SCRIPT now all say stale -> `Needs Review` with revenue/AR, else `Inactive`.
2. `score_pair`: identical brand-normalized name + city + zip with only a street-number change floors at 0.8 -> address `field_fix`.
3. Matcher skips `duplicate_of_account` accounts, decoy parents / stale accounts already flagged `Needs Review` with our note. `tests/test_devserver_rerun.py` asserts pipeline -> apply all -> re-run -> `new: 0` on devserver seed data (also with a fresh DB).
