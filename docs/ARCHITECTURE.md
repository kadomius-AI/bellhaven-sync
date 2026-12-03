# Architecture

Diagram, decision table and safety guards live in the [README](../README.md); this page holds module contracts and the proposal lifecycle.

## Module contracts
| Module | Contract |
|---|---|
| `bellhaven/scraper.py` | list + detail pages -> location dicts: name, address, city, state, zip, care_offerings[], absolute url, optional phone/administrator |
| `crm_client.py` | Bearer auth from `BH_TOKEN`; paged reads (stop on empty page or `total`); retry on 429/5xx/network; `create_account`, `update_account` (PATCH), `get_account` |
| `pipeline.py` | scrape -> guards (location count; CRM account count vs last run) -> read CRM -> `matcher.build_proposals` -> `store.upsert_proposal` -> `supersede_missing` -> snapshot. `--check`, `--dry-run`. Never writes to the CRM |
| `matcher.py` | `build_proposals(locations, accounts)`. Raises `NoParentError` if no parent. Payloads are ordered action lists: `create` (with `ref`) and `update` (with `$ref:` resolution) |
| `store.py` | SQLite `proposals` + `runs`. `claim_for_apply` (atomic pending -> applying), `recover_stuck`, `upsert_proposal` (dedupe), `supersede_missing` |
| `executor.py` | `apply_proposal`: runs actions in order; before each update re-reads the account, aborts if a field changed since proposal (`check_not_stale`) or if CHOW blocks a re-parent; records `applied` / `failed` with a per-step log. On re-apply of a failed proposal, logged steps are reused (`prior_steps`), so created accounts are not duplicated |
| `app/server.py` | list/detail with evidence (score breakdown, diffs, revenue, AR), Approve-and-apply, Reject with required reason |

## Proposal lifecycle
```
pending -> applying -> applied | failed   (stuck applying -> failed via recover_stuck)
pending -> rejected
pending -> superseded   (no longer produced by the latest run)
```
Approved, applying, applied and rejected block re-proposal of the same kind + location + account. Failed and superseded reopen as pending on the next run that produces them; a failed row keeps its step log so re-apply resumes. Ids hash kind, target and payload minus `note`, so AR or score drift does not churn them.

## Deployment
Primary: cron (`deploy/crontab.txt`) and the review app on one host, same `BH_STATE_DB`. `.github/workflows/daily.yml` is `workflow_dispatch` only, because its runner has its own DB copy. `make demo` runs the same flow against `devserver/` (fake site + CRM).
