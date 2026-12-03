# Bellhaven CRM Reconciliation

[![CI](https://github.com/kadomius-AI/bellhaven-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/kadomius-AI/bellhaven-sync/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)

**What:** a daily pipeline that reconciles the Bellhaven CRM against the public locations website (the source of truth).
**How:** scrape + read CRM -> score and match -> store **proposals with evidence** -> a human approves each one -> a single executor writes only approved changes.
**Why it's safe:** the pipeline never writes to the CRM; guards abort bad runs; the executor re-checks the CHOW billing rule and stale values against live data, and resumes partial failures without duplicating creates.

**Live site:** https://kadomius-ai.github.io/bellhaven-sync/ · **Interactive demo (practice data, read-only):** https://kadomius-ai.github.io/bellhaven-sync/demo/ · Writeup: [`WRITEUP.md`](WRITEUP.md)

## Quickstart

**Offline (no token, never touches the live CRM):**
```bash
pip install -r requirements.txt
make demo        # fake site + CRM on :5055, fresh data/demo_state.db, check -> dry-run -> run, review app on :5050
make demo-apply  # (with `make devserver` running) approve+apply all pending except needs_review
make verify      # check devserver end state against the SOP, exit 0 = all good
```

**Real run:**
```bash
export BH_TOKEN=...                 # CRM API token (Bearer)
export BH_BASE_URL=https://analyst-assessment-production.up.railway.app   # site root; client appends /api/v1
export BH_STATE_DB=data/state.db    # pipeline and review app MUST share this file
python pipeline.py --check     # GET /api/v1/me, print one raw account, fail if id/name/parent_id/lifetime_revenue/outstanding_ar missing
python pipeline.py --dry-run   # scrape + read + match, print counts, write nothing
python pipeline.py             # upsert proposals, log the run, snapshot CRM to data/snapshots/
python -m app.server           # http://localhost:5050: review, Approve-and-apply / Reject (reason required)
python pipeline.py             # re-run: new: 0, decided items never re-proposed
```
Optional: `BH_CRM_ACCOUNT_URL` (CRM browser URL with `{account_id}`) for the review app's "Open in CRM" link; `BH_MIN_LOCATIONS` (default 10). API details: [`docs/API_NOTES.md`](docs/API_NOTES.md).

## Architecture

```mermaid
flowchart LR
  S[bellhaven/scraper.py<br/>public site] --> P[pipeline.py<br/>daily, CRM read-only]
  C[crm_client.py<br/>paged GET /accounts] --> P
  P -->|scrape guards| M[matcher.py<br/>normalize, score, 1:1 assign]
  M -->|proposals + evidence| D[(store.py<br/>SQLite)]
  P --> SN[data/snapshots/*.json]
  D --> A[app/server.py<br/>review UI]
  A -->|approve: claim_for_apply| E[executor.py<br/>re-checks CHOW live]
  A -->|reject + reason| D
  E -->|POST / PATCH only| CRM[(Bellhaven CRM)]
  E -->|applied / failed + step log| D
```
Module contracts and proposal lifecycle: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Decisions

| Situation | Proposal | CRM action on approval | Rationale |
|---|---|---|---|
| Matched, data outdated (incl. same name+city+ZIP, new street number) | `field_fix` | PATCH name/street/city/state/zip + note | site is truth |
| Under wrong parent, no billing exposure | `reparent` | PATCH `parent_id` -> Bellhaven | |
| Wrong parent, `lifetime_revenue > 0` **and** `outstanding_ar > 0` | `reparent` (CHOW) | create new account under Bellhaven; old one gets only `chow_current_account` | billing keeps the old account |
| 2+ accounts for one location | `duplicate` | losers: `duplicate_of_account` = survivor, `Inactive` | nothing deleted; survivor ranked by revenue, active, correct parent |
| Active child with no site location | `stale` | `Needs Review` if any revenue/AR, else `Inactive`; parent unchanged | a scrape glitch can't silently close a paying customer |
| On site, not in CRM | `new_account` | create under Bellhaven parent | |
| Weak candidate (score 0.50-0.72) | `new_account` + `needs_review` | reviewer picks | low confidence goes to a human |
| Extra Bellhaven parent candidate | `parent_conflict` | decoy -> `Needs Review` + note | primary = most children, then active, revenue |

Matching: weighted score (address 0.45, name 0.25, ZIP 0.20, phone 0.05, URL 0.05) with floors (same address+ZIP >= 0.85; matching phone/URL >= 0.75), a street-number-mismatch penalty, and a **campus guard** that caps same-address/different-name pairs at 0.65 so sibling facilities are reviewed, not merged. Match >= 0.72; assignment is one-to-one, greedy, best score first. Already-retired accounts (`duplicate_of_account` / `chow_current_account` set) are excluded and already-flagged ones are not re-proposed, so the matcher converges.

## Safety guards
- **Read-only pipeline.** The only CRM write path is `executor.apply_proposal`, called only after a human approves.
- **Atomic claim.** `store.claim_for_apply` moves pending -> `applying` in one statement; double clicks can't double-apply. Rows stuck in `applying` (process died) are marked failed by `store.recover_stuck`.
- **Stale-proposal check.** Before every update the executor re-reads the account and aborts if a field it would change no longer holds the value the reviewer saw (someone edited the CRM since).
- **Live CHOW re-check.** Before any `parent_id` change the executor re-reads the account and refuses if revenue and AR are both positive (money strings like `"$1,200.00"` parsed).
- **Scrape / fetch guards.** < `BH_MIN_LOCATIONS` (10) locations, or fewer than 50% of the last successful run's locations **or CRM accounts** (broken paging) -> run logged as `error`, nothing stored or superseded.
- **No parent -> abort** (`matcher.NoParentError`); never proposes `parent_id: null`.
- **No deletes.** The API has none; retirements are status/link fields, so every change is reversible and audited.
- **Idempotent.** Proposal ids hash stable inputs only (note text stripped); approved/applying/applied/rejected items block re-proposal; failed/superseded reopen.

## Testing
```bash
make test   # pytest -q
```
Covers matcher scoring and messy-data cases, store/executor core, review app, scraper (HTML fixtures), regression tests for every reviewer finding, an offline end-to-end test, and a devserver convergence test (pipeline -> apply all -> re-run -> `new: 0`). CI runs on Python 3.11 and 3.12.

## Repo layout
```
pipeline.py            daily entry point (--check / --dry-run / run), scrape guards
matcher.py             normalization, scoring, 1:1 assignment, proposal building
store.py               SQLite proposals + runs, claim_for_apply, supersede
executor.py            the only CRM write path; CHOW + stale re-check; resumable step log
crm_client.py          CRM API client (Bearer auth, paging, retries)
bellhaven/scraper.py   public site scraper
app/server.py          Flask review app
devserver/             fake site + CRM with seed data for offline practice
scripts/               demo_apply.py, verify_crm.py, build_demo_site.py, check_site.py (site QA)
scripts/walkthrough/   capture.py + build.py -> site/walkthrough/ (python scripts/walkthrough/capture.py && python scripts/walkthrough/build.py)
site/                  GitHub Pages site + static demo
deploy/crontab.txt     daily schedule (primary)
.github/workflows/     ci.yml, pages.yml, daily.yml (manual only)
tests/                 pytest suite + HTML fixtures
docs/                  ARCHITECTURE, API_NOTES, DEMO_SCRIPT, reviews/
```

## Known limitations
- **Unverified live schema.** The API spec declares no response bodies; account field names and list envelope are confirmed only by `--check`. The address is written as `street` (`matcher.CRM_WRITE_FIELD`).
- **Resume relies on the stored step log.** A failed multi-step apply (e.g. CHOW) records each completed step; on re-apply, logged creates/updates are reused, not re-sent. If the process dies before the log is saved, the row is marked failed by `recover_stuck` and the reviewer must check the CRM before retrying.
- **Shared state DB.** "Never re-propose" holds only if cron and the review app use the same `BH_STATE_DB`. `daily.yml` is manual-only because a GitHub runner has its own DB copy; production wants a hosted DB.
- **Not probed:** server `page_size` cap; whether `Needs Review` is accepted on a parent-level account; the CRM browser URL pattern (default `<BH_BASE_URL>/accounts/{id}` is a guess); whether `website` expects a full URL.
- **Site count:** 34 communities listed vs 35 claimed on the home page.
- **Review app has no auth**; intended for localhost.
