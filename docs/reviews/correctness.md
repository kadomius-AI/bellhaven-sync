# Correctness review — Bellhaven reconciliation (mentor review)

Scope: crm_client.py, store.py, executor.py, matcher.py, pipeline.py, app/server.py,
bellhaven/scraper.py, deploy/, .github/workflows/daily.yml, tests/. Existing suite: 32 passed.
Findings marked **[verified]** were reproduced with a scratch script (no project files changed).

## What is right
- CHOW payload shape matches the SOP: create under correct parent (`ref new1`), then the only
  change to the old account is `chow_current_account: "$ref:new1"`. No parent/status/note on old.
- Executor re-checks the CHOW guard against live data before any `parent_id` change.
- No delete/merge ops; duplicates → `duplicate_of_account=<survivor>` + `Inactive`.
- Status literals written are exactly `Active`, `Inactive`, `Needs Review`.
- Only CRM write path is `POST /proposal/<id>/approve` (CSRF + atomic `claim_for_apply`).
- Proposal id hashes payload only (evidence/scores excluded); decided rows block re-proposal
  by (kind, location_key, account_id).

## Findings, ranked

### P0-1 No parent found → mass re-parent to `None` [verified]
`find_parents` returns `None` when no candidate qualifies; `build_proposals` then proposes
`parent_id: None` for every account and creates new accounts with `parent_id: None`.
Fix: if `parent_id is None`, emit a single blocking `needs_review` and return.

### P0-2 Empty / broken scrape → every child proposed Inactive, every pending superseded [verified]
`build_proposals([], accounts)` proposes `stale` → `Inactive` for all children; `supersede_missing`
then supersedes all pending proposals. A markup change that yields 0 cards (no exception) does this.
Fix: pipeline aborts (run status=error, no upsert/supersede) if `len(locations)` is 0 or drops
>X% vs. last run / below the site's stated count (34/35).

### P0-3 Deployed state DB is not shared with the review app (re-runs re-propose decided items)
`.github/workflows/daily.yml` keeps `data/state.db` in actions/cache; the review app runs
elsewhere on its own DB. Decisions made in the app never reach the pipeline's DB, so the
"never re-propose decided items" guarantee does not hold in the deployed config (cache also
evicts after 7 days → full re-proposal). Pick one: cron (deploy/crontab.txt) on the same host
as the app, or a shared DB. Two schedules (cron 06:17 local + GHA 11:17 UTC) also exist — choose one.

### P1-1 `failed` is treated as decided → item permanently stuck [verified]
`DECIDED` includes `failed`. If a direct re-parent is refused by the executor's CHOW guard
(AR became >0 after the snapshot), the reparent key is blocked forever, so the needed CHOW
proposal is never generated. Fix: exclude `failed` from DECIDED (or allow a new id with a different payload).

### P1-2 Partial-apply audit loss; orphaned CHOW account becomes a "duplicate" [verified]
`apply_proposal` on exception returns only `{"ok": False, "error"}` — the `log`/`refs` of actions
already done (e.g. the created account id) are discarded. If CHOW create succeeds and the
`chow_current_account` PATCH fails, the new account exists, the old account is not retired,
and next run both match strongly → `duplicate` proposal whose survivor (revenue>0) is the OLD
account, marking the new correct-parent account Inactive. Fix: carry partial log in the
failure result; make create idempotent (search for an existing account under parent with same
address before create, or store created id and resume).

### P1-3 Review UI hides `outstanding_ar` [verified]
`normalize()` money filter: `"outstanding_ar"` contains "ar" but fails the second clause
(not in `ar/ar_balance/open_ar`, no revenue/receivable/balance) → Revenue/AR card shows revenue
only. The reviewer cannot see the AR that drove the CHOW decision.

### P1-4 One CRM account can be matched by multiple locations [verified]
`claimed` is only used for stale detection; `pool` is not filtered. Two locations at the same
address both "confidently match" `a1`; one location's needs-fix/new-account is lost, and
conflicting field_fix proposals on the same account are possible. Fix: global assignment
(sort all pairs by score, greedy one-to-one) or flag conflicts as needs_review.

### P1-5 Pagination may silently truncate
`_paged` stops when `len(items) < page_size` (100). API default is 50; if the server caps
`page_size` at 50, page 1 returns 50 < 100 and listing stops → missing accounts → false
`new_account` proposals (duplicates created). Stop only on empty page or `total` reached;
or set `page_size` from the response `page_size`.

### P1-6 Env var / base URL mismatch between modules
- pipeline: `BH_BASE_URL` = site root, appends `/api/v1`.
- crm_client default: `BH_BASE_URL` used as the API base (expects `/api/v1` included).
- app DefaultBackend: reads `BH_CRM_BASE`, not `BH_BASE_URL`.
Pointing the pipeline at a sandbox via `BH_BASE_URL` leaves the app writing to the default host.
Unify on one variable and one convention.

### P2-1 Proposal id churn from volatile text in payload notes
Ids hash the payload, and notes embed volatile values: needs_review note has `score {s[0]}`,
CHOW note has `${ar:,.2f}`. Daily AR/score drift → new id, old pending superseded, reviewer
links break, queue churns. Decided items stay blocked (key check), so not a correctness break,
but move volatile numbers to evidence, or hash a payload with `note` stripped.

### P2-2 Decided-key granularity
Any decided row for (kind, location_key, account_id) blocks future proposals of that kind
forever — a rejected field_fix for `zip` blocks a later, different field_fix for `name`.
Consider keying on (kind, target, set of fields changed).

### P2-3 Weak match suppresses new_account and writes Needs Review to a maybe-unrelated account
Best candidate in [0.5, 0.72) → only `needs_review` (writes `status: Needs Review` on that account);
no `new_account` is offered. A genuinely new location near a similarly named account is never created.

### P2-4 Multi-parent warning is never stored
pipeline drops proposals with empty payload, so the `needs_review` "Multiple Bellhaven parent
candidates" item never reaches the reviewer. Store info items with an `info` flag instead.

### P2-5 Scraper detail failure is silent
`except Exception: d = {}` → location with empty address/zip, matched on name only (location_key
`name|`). Log/count failures and fail the run if any detail page fails.

### P3
- Queue status filter omits `superseded`.
- Already-`Needs Review` stale accounts are re-proposed (blocked only after decision).
- Scraped `url` is site-relative; written to `website` on new accounts.

## Tests to add

```python
# tests/test_review_findings.py
import matcher, store, executor
from app.server import normalize

P = {"id": "P", "name": "Bellhaven Senior Living Corporate"}

def test_no_parent_never_proposes_null_parent():
    locs = [{"name": "Bellhaven Oak", "address": "1 Main St", "zip": "43000"}]
    accs = [{"id": "a1", "name": "Oak", "street": "1 Main St", "zip": "43000", "parent_id": "X"}]
    for p in matcher.build_proposals(locs, accs):
        for a in p["payload"]:
            assert a.get("fields", {}).get("parent_id", "unset") is not None

def test_empty_scrape_does_not_retire_everything(tmp_path):
    import pipeline
    class CRM:
        def list_accounts(self): return [P, {"id": "c1", "name": "Bellhaven X", "parent_id": "P",
                                              "lifetime_revenue": 0, "outstanding_ar": 0}]
    import pytest
    with pytest.raises(Exception):
        pipeline.run(db_path=str(tmp_path / "s.db"), crm=CRM(), locations=[])

def test_failed_does_not_block_reproposal():
    c = store.connect(":memory:")
    p = {"kind": "reparent", "location_key": "k", "account_id": "a1",
         "payload": [{"op": "update", "account_id": "a1", "fields": {"parent_id": "P"}}]}
    pid, _ = store.upsert_proposal(c, p)
    store.set_status(c, pid, "failed")
    _, inserted = store.upsert_proposal(c, dict(p, payload=[{"op": "create", "ref": "new1", "fields": {}}]))
    assert inserted

def test_partial_failure_keeps_created_id():
    class C:
        def create_account(self, f): return {"id": "NEW"}
        def update_account(self, a, f): raise RuntimeError("boom")
        def get_account(self, a): return {}
    r = executor.apply_proposal(C(), {"id": "x", "payload": [
        {"op": "create", "ref": "new1", "fields": {}},
        {"op": "update", "account_id": "old", "fields": {"chow_current_account": "$ref:new1"}}]})
    assert "NEW" in str(r)

def test_review_ui_shows_outstanding_ar():
    d = normalize({"id": "1", "kind": "reparent", "payload": [],
                   "evidence": {"crm": {"lifetime_revenue": 5, "outstanding_ar": 3}}})
    assert "crm.outstanding_ar" in d["money"]

def test_account_matched_by_at_most_one_location():
    locs = [{"name": "Bellhaven Oak", "address": "1 Main St", "zip": "43000"},
            {"name": "Bellhaven Oak Memory", "address": "1 Main St", "zip": "43000"}]
    acc = [P, {"id": "a1", "name": "Bellhaven Oak", "street": "1 Main St", "zip": "43000", "parent_id": "P"}]
    ids = [p["account_id"] for p in matcher.build_proposals(locs, acc)
           if p["kind"] in ("confident_match", "field_fix", "reparent")]
    assert ids.count("a1") <= 1

def test_pagination_survives_server_page_cap():
    from crm_client import CRMClient
    rows = [{"id": str(i)} for i in range(120)]
    c = CRMClient(base_url="http://x", token="t")
    c._req = lambda m, p, params=None, json_body=None: {
        "items": rows[(params["page"]-1)*50: params["page"]*50], "page_size": 50}  # server caps at 50
    assert len(c.list_accounts()) == 120

def test_chow_id_stable_when_ar_changes():
    loc = {"name": "Bellhaven Oak", "address": "1 Main St", "zip": "43000"}
    def acc(ar): return [P, {"id": "a1", "name": "Oak", "street": "1 Main St", "zip": "43000",
                             "parent_id": "X", "lifetime_revenue": 10, "outstanding_ar": ar}]
    p1 = [p for p in matcher.build_proposals([loc], acc(5)) if p["kind"] == "reparent"][0]
    p2 = [p for p in matcher.build_proposals([loc], acc(7)) if p["kind"] == "reparent"][0]
    assert store.proposal_id("reparent", "a1", p1["payload"]) == store.proposal_id("reparent", "a1", p2["payload"])
```
