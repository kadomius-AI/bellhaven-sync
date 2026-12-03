# Architecture

```mermaid
flowchart LR
  S[bellhaven/scraper.py<br/>public site] --> P[pipeline.py<br/>daily, CRM read-only]
  C[crm_client.py<br/>GET /accounts] --> P
  P -->|guards: min locations, 50% of last run| M[matcher.py<br/>normalize, score, 1:1 assign,<br/>dupes, decoy parent, CHOW]
  M -->|proposals + evidence| D[(store.py<br/>SQLite state.db)]
  P --> SN[data/snapshots/*.json]
  D --> A[app/server.py<br/>review UI]
  A -->|approve: claim_for_apply| E[executor.py<br/>re-checks CHOW live]
  A -->|reject + reason| D
  E -->|create / update only| CRM[(Bellhaven CRM)]
  E -->|applied / failed + step log| D
```

## Modules
- **scraper**: list pages + detail pages into normalized location dicts (absolute URL).
- **crm_client**: paged account reads (stops on empty page or `total`); create/update.
- **matcher**: `build_proposals(locations, accounts)`. CHOW-retired (`chow_current_account` set) and duplicate-retired (`duplicate_of_account` set) accounts are excluded; a decoy parent or stale account already flagged `Needs Review` by an earlier run is not re-proposed. Stale: `Needs Review` if revenue or AR > 0, else `Inactive`; parent unchanged. Same name + city + ZIP with a new street number is an address `field_fix`. Payloads are ordered action lists (`create` with `ref`, `update` with `$ref:` resolution).
- **store**: proposals, runs. Statuses: pending, approved, rejected, applied, failed, superseded. `claim_for_apply` atomically moves pending → approved, so double clicks can't double-apply.
- **executor**: the only CRM write path. Logs each completed step, including created ids, so a partial CHOW failure can be repaired by hand.
- **app**: list/detail with evidence (scores, diffs, revenue, AR), approve-and-apply, reject with a required reason.

## Lifecycle of a proposal
`pending` → (`approved` → `applied` | `failed`) or `rejected`; `pending` → `superseded` when no longer produced. Rejected, approved and applied block re-proposal of the same kind+location+account; failed and superseded reopen.

## Deployment
Cron (`deploy/crontab.txt`) and the review app on one host with the same `BH_STATE_DB`. The GitHub workflow (`.github/workflows/daily.yml`) is manual only (`workflow_dispatch`), because its runner has its own copy of the DB.

Local practice: `make demo` runs the same flow against `devserver/` (fake site + CRM); see README "Makefile / practice mode".
