# Bellhaven CRM Reconciliation

Keeps the Bellhaven CRM in sync with the public locations website. A daily
pipeline scrapes the site, snapshots the CRM, and writes **proposals** to a local
SQLite store. A human reviews them in a small Flask app; only approved items are
applied to the CRM by the executor.

```
bellhaven/scraper.py ─┐
                      ├─> matcher.py ─> store.py (data/state.db) ─> app/server.py (review) ─> executor.py ─> CRM
crm_client.py ────────┘        ^ pipeline.py (daily, read-only)
```

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export BH_TOKEN=...            # CRM API token
export BH_BASE_URL=https://analyst-assessment-production.up.railway.app   # optional default; SITE ROOT
# BH_BASE_URL means the site root everywhere (scraper, pipeline, review app); the CRM client appends /api/v1.
# BH_STATE_DB (default data/state.db) must point at the SAME file for pipeline and review app.
```

API details: `docs/API_NOTES.md`.

## Run order

0. `python pipeline.py --check` – verifies the token (`GET /api/v1/me`), prints one raw account and fails loudly if `id, name, parent_id, lifetime_revenue, outstanding_ar` are missing. Do this first on a live run: account field names are not declared in the API spec (see `docs/API_NOTES.md`); the matcher writes the address as `street` (from the `street` query param) – adjust `matcher.CRM_WRITE_FIELD` if `--check` shows otherwise.
1. `python pipeline.py --dry-run` – scrape + read CRM + match, print counts, write nothing.
2. `python pipeline.py` – also upserts proposals into `data/state.db`, logs the run, saves a CRM snapshot to `data/snapshots/`.
3. `python -m app.server` – http://localhost:5050. Review evidence; **Approve and apply** atomically claims the proposal (`store.claim_for_apply`, pending -> approved) and runs `executor.apply_proposal` – the only CRM write path. Reject requires a reason.
4. `python pipeline.py` again – idempotency: `new: 0`, decided items are never re-proposed, and pending items no longer produced (data now match) are marked `superseded`.

## Makefile / practice mode

| Target | What it does |
|---|---|
| `make install` | `pip install -r requirements.txt` |
| `make test` | `pytest -q` |
| `make check` / `make dry-run` / `make run` | pipeline `--check` / `--dry-run` / full run, using your `BH_*` env (live CRM) |
| `make review` | review app on http://127.0.0.1:5050 |
| `make devserver` | local fake site + CRM (`devserver/`, seed data in `devserver/seed.py`) on :5055 |
| `make demo` | **practice mode**: fresh devserver + fresh `data/demo_state.db` -> check -> dry-run -> run -> review app on :5050 (Ctrl-C stops both). Never touches the live CRM. |
| `make demo-apply` | against a running `make devserver`: approve+apply all pending except `needs_review` (`scripts/demo_apply.py`) |
| `make verify` | print the devserver end state and check it against the SOP (`scripts/verify_crm.py`, exit 0 = all good) |
| `make clean` | remove demo DB, devserver log, snapshots, caches |

Review-app "Open in CRM" link: set `BH_CRM_ACCOUNT_URL` to the real CRM browser URL
pattern for an account, with `{account_id}` as placeholder (copy an account page URL
from the CRM in your browser and replace the id). The default `<BH_BASE_URL>/accounts/{account_id}`
is a guess; `make demo` points it at the devserver API.

Scraper alone: `python -m bellhaven.scraper`. Tests: `pytest -q` (includes an offline end-to-end test, `tests/test_e2e.py`).

### Safety guards (abort = run logged as `error`, nothing upserted or superseded)
- Scrape returns < 10 locations (`BH_MIN_LOCATIONS`) or < 50% of the last successful run's count.
- No Bellhaven parent account found (`matcher.NoParentError`) – never proposes `parent_id: null`.

### Unverified against the live system
- Account field names / list envelope (no response schemas in the spec) – use `--check`.
- Server-side `page_size` cap: the client no longer stops on a short page (stops on empty page or `total`), but the largest accepted `page_size` was not probed.
- Whether the CRM accepts `status: "Needs Review"` on a parent-level (decoy parent) account, used by `parent_conflict` proposals.
- The review app's "Open in CRM browser" link pattern: `BH_CRM_ACCOUNT_URL` must be set from the real CRM browser URL (default `<base>/accounts/{account_id}` is a guess; API_NOTES documents no browser UI URL).
- Website lists 34 communities across `/communities?page=1..3`, while the home page claims 35 – verify whether one is hidden or the count is stale.
- Scraped `url` is now absolute (`<BH_BASE_URL>/communities/<slug>`) and written to `website` on new accounts; not confirmed that the CRM expects a full URL there.
- Partial CHOW failure: the executor records completed steps (incl. the created account id) in the failed result, but there is no automatic resume; a reviewer must finish or clean up by hand using that log.

## Design decisions

- **Matching rules.** Locations and accounts are compared on a normalized key
  (lower-cased, punctuation/suite stripped address + postal code, with phone and
  name as secondary signals). Assignment is one-to-one: all pairs are ranked by
  score and assigned greedily, best first; an assigned account cannot match a second
  location. A location whose best free candidate is only a weak match gets a
  `new_account` proposal plus a separate `needs_review` flag on that candidate –
  the reviewer approves whichever is right. Same brand-normalized name + city + zip
  with only a different street number (a re-numbered/moved community) is treated as
  a match (score 0.8) and becomes an address `field_fix`, not a new account. Multiple
  parent candidates produce a `parent_conflict` proposal flagging the decoy as Needs
  Review (not re-proposed once the decoy carries that flag). Accounts already retired
  as duplicates (`duplicate_of_account` set) or by CHOW (`chow_current_account` set)
  are excluded from matching, so applied changes do not resurface.
- **CHOW (change of ownership) SOP.** When a matched account sits under the wrong
  parent: if it has revenue history (`lifetime_revenue > 0`) AND outstanding AR > 0,
  billing needs the old account preserved – its parent is NOT changed and nothing
  on it changes except `chow_current_account`, set to the id of a newly created
  account for the facility under the correct parent (explanation goes on the new
  account's note and the evidence). Otherwise the existing account is re-parented
  directly. The executor re-checks this guard against live data before any
  re-parent, and CHOW-retired accounts are excluded from future matching.
- **Duplicates.** When two CRM accounts map to one location, the survivor is kept
  and the other is proposed with `duplicate_of_account` set to the survivor and
  status `Inactive`. Nothing is deleted, so the merge is reversible and auditable.
- **Stale accounts.** An active account under the Bellhaven parent with no matching
  website location is proposed as `stale`: status `Needs Review` if it has any revenue
  or outstanding AR, otherwise `Inactive` (no billing exposure). The parent is left
  unchanged and a note explains why. Nothing changes until a human approves, so a
  website glitch can never silently close a paying customer. Accounts already flagged
  `Needs Review` by an earlier stale run are not re-proposed.
- **Why not auto-apply.** Scraped data is noisy, matches are probabilistic, and CRM
  edits affect sales and billing. The pipeline is strictly read-only; a human
  approves each change, and the executor applies only approved items. Proposals and
  decisions persist in SQLite, which gives an audit trail and makes runs idempotent.
- **Idempotency.** Proposal ids hash only stable inputs (kind, account id or location
  key, payload with `note` text stripped), so AR/score drift does not churn ids.
  `upsert_proposal` skips a proposal whose id exists, or when an approved/applied/rejected
  row exists for the same kind + location_key + account_id. `failed` does not block:
  a failed (or superseded) item is reopened/re-proposed on the next run. Pending
  proposals that the current run no longer produces are marked superseded. The matcher
  itself also converges: after all proposals are applied it produces nothing new
  (`tests/test_devserver_rerun.py`: pipeline -> apply all -> re-run -> `new: 0`).
- **Scheduling (one state DB).** The "never re-propose decided items" guarantee holds
  only if the pipeline and the review app use the same `data/state.db`. **Primary:**
  run both on one machine – `deploy/crontab.txt` (daily cron) plus `python -m app.server`,
  same checkout / same `BH_STATE_DB`. `.github/workflows/daily.yml` is kept as a manual
  (`workflow_dispatch`) alternative only: GitHub's runner has its own copy of the DB, so it
  is correct only if that DB is persisted back to wherever the review app reads it
  (e.g. committed to the repo or copied to shared storage) and the app is pointed at it.
  Its schedule is disabled to avoid two daily runs; in production the store should be a
  hosted DB shared by both.

## Demo

The recording script lives in `docs/DEMO_SCRIPT.md` (single source; practise it with `make demo`).
