# Bellhaven CRM Reconciliation: Writeup

**Repo:** https://github.com/kadomius-AI/bellhaven-sync · **Live demo:** https://kadomius-ai.github.io/bellhaven-sync/demo/ · **Video:** [VIDEO LINK] · **Time spent:** [TIME SPENT]

## Approach
The public site is the truth; the CRM has drifted (renamed/moved communities, duplicates, wrong parents, closed sites, a decoy parent). A daily pipeline scrapes the site, snapshots the CRM and writes **proposals with evidence** to SQLite. I approve or reject each in a small Flask app; one executor applies only approved items and re-checks the CHOW rule and the values the reviewer saw against live data, and resumes a partially failed CHOW without re-creating accounts. The pipeline never writes to the CRM. Decision table, guards and layout: `README.md`.

## Matching
Normalized address (abbreviations, suites, ordinals), 5-digit ZIP, phone, URL and a brand-stripped name (so a rebrand still matches), weighted 0.45/0.20/0.25/0.05/0.05. Floors: same address + ZIP >= 0.85; same phone or URL >= 0.75. A street-number mismatch halves the address score, but identical name + city + ZIP scores 0.8: a re-numbered community becomes an address fix, not a new account. A campus guard caps same-address/different-name pairs at 0.65 so sibling facilities go to review. **>= 0.72 matches; 0.50-0.72** yields a `new_account` plus a `needs_review` flag on the candidate. Assignment is one-to-one, best score first; extra strong accounts form a duplicate group. The primary parent is the Bellhaven top-level account with the most children; others get `parent_conflict`. Retired and already-flagged accounts are skipped, so pipeline -> apply all -> re-run gives `new: 0`.

## How I used AI
I used Claude Code as a team I directed: I set scope and module contracts, ran five builder agents in parallel, then two reviewer agents (efficiency; correctness vs the brief). They found real bugs: a `$1,200`-formatted AR string slipped past the CHOW guard, an empty scrape would have marked every account Inactive, one account could match two locations, and a missing parent would re-parent to null. I triaged, had fixes landed with regression tests, ran further improvement passes, verified the output, and made **every CRM approval decision myself**.

**Verified:** unit, regression and offline end-to-end tests; full devserver demo (`make demo`, apply, `make verify` exit 0, re-run `new: 0`). **Not verified live:** page-size cap, real partial-failure resume, `Needs Review` on a parent-level account, CRM browser URL pattern, 34 listed vs 35 claimed locations.

## Results on the live CRM
| field_fix | reparent | CHOW | duplicate | stale | new_account | needs_review | parent_conflict |
|---|---|---|---|---|---|---|---|
| [fill] | [fill] | [fill] | [fill] | [fill] | [fill] | [fill] | [fill] |

Approved / rejected: [fill]. Re-run after decisions: new = [fill].

## Next
Confidence learned from my review decisions; contact and corporate-office linking; alerts on aborted runs; multi-operator config; Postgres plus a hosted, authenticated review app shared with the scheduler.
