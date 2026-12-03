# Bellhaven CRM Reconciliation — Writeup

**Repo:** https://github.com/kadomius-AI/bellhaven-sync · **Demo (~2 min):** https://kadomius-ai.github.io/bellhaven-sync/demo/ (read-only, practice data); video: [VIDEO LINK] · **Time spent:** [TIME SPENT]

## Problem and approach
Bellhaven's public locations site is the source of truth; the CRM has drifted (renamed and moved communities, duplicates, wrong parents, closed sites, a decoy parent). I built a daily pipeline that scrapes the site, snapshots the CRM, and writes **proposals** with evidence to SQLite. A reviewer approves or rejects each one in a small Flask app; only approved items reach the CRM, through one executor. The pipeline itself never writes to the CRM. Details: `docs/ARCHITECTURE.md`.

## Matching
Addresses are normalized (case, punctuation, suffix abbreviations, suites removed), along with 5-digit ZIPs, 10-digit phones, and names with brand/filler words removed (so a rebrand doesn't break a match). Each score is weighted: address 0.45, ZIP 0.20, name 0.25, phone 0.05, location URL 0.05. Some cases set a minimum score: same address + ZIP scores at least 0.9, and a phone or URL match scores at least 0.75. Different street numbers halve the address score, except that an identical brand-normalized name with the same city and ZIP still counts as a match (0.8): the community was re-numbered, so it becomes an address `field_fix`, not a new account. A pair counts as a match at **0.72 or above**. From 0.50 to 0.72 it is ambiguous: the location gets a `new_account` proposal and the candidate is flagged `Needs Review`, and the reviewer chooses. Assignment is **one-to-one and greedy, best score first**, so an account can't match two locations. An extra strong account whose best location is already taken forms a **duplicate group**. Already-settled accounts (CHOW-retired, or retired as duplicates) are excluded from matching. The parent is the Bellhaven-named, top-level account with the most children; any other candidate is a **decoy** and gets a `parent_conflict` proposal. If no parent is found, the run aborts.

| Kind | CRM action | Why |
|---|---|---|
| field_fix | update name/street/city/state/zip + note | matched, data outdated |
| reparent | set `parent_id` to Bellhaven | wrong parent, no billing exposure |
| reparent (CHOW) | create new account under Bellhaven; old account gets only `chow_current_account` | revenue > 0 **and** AR > 0: billing must keep the old account |
| duplicate | losers: `duplicate_of_account` = survivor, `Inactive` | nothing deleted; reversible. Survivor ranked by revenue, active status, correct parent |
| stale | `Needs Review` if any revenue/AR, else `Inactive`; parent unchanged | a scrape glitch must never silently close a paying customer |
| new_account | create under Bellhaven parent | on site, not in CRM |
| needs_review / parent_conflict | `Needs Review` + note | low confidence: a human decides |

**CHOW at apply time:** before any `parent_id` change, the executor re-reads the live account and refuses to re-parent if revenue and AR are both positive, even if the data changed after the proposal was made.

**Idempotency:** proposal ids hash only stable inputs (kind, target, payload without note text). An approved, applied or rejected item is never proposed again. Pending items the latest run no longer produces become `superseded`, and `failed` items can be proposed again. The matcher also converges on its own: accounts it already flagged (decoy parent, stale `Needs Review`) are not re-proposed, so pipeline → apply all → re-run gives `new: 0` (tested against the devserver seed data). **Guards:** no parent → abort; a scrape with < 10 locations or < 50% of the last run → abort, with nothing stored or superseded; nothing writes without approval.

## How I used AI
I used Claude Code as a team I directed. I set the scope and defined module contracts (scraper, CRM client, matcher, store/app, executor), then ran five builder agents in parallel. Next, two reviewer agents audited the result: one for efficiency, one for correctness against the brief. Their findings were real: a `$1,200`-formatted AR string got past the CHOW guard, an empty scrape would have marked every account Inactive, one account could match two locations, and an unfound parent would re-parent accounts to null. I triaged the findings, had an agent fix them with regression tests, then ran five more improvement passes. My role was scoping, contracts, triage, verifying output, and making **every CRM approval decision myself**.

**Verified:** unit, findings-regression and offline end-to-end tests, plus the full devserver demo (`make demo`, apply, `scripts/verify_crm.py` exit 0, re-run `new: 0`). **Not verified:** the server's page-size cap; whether the CRM accepts `Needs Review` on a parent-level account; the CRM browser URL pattern; 34 locations scraped vs 35 claimed on the site.

## Results on the live CRM
| Kind | Proposed | Approved | Rejected |
|---|---|---|---|
| field_fix / reparent / CHOW / duplicate / stale / new_account / needs_review / parent_conflict | [fill after run] | [fill after run] | [fill after run] |
Re-run after decisions: new = [fill after run].

## Next
Resumable CHOW (the partial-failure log already records each step); learn per-field confidence from reviewer decisions; link contacts and the corporate office; alert on aborted runs and stale backlogs; generalize to other operators via config; Postgres plus a hosted, authenticated review app shared with the scheduler.
