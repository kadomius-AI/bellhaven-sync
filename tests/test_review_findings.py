"""Regression tests for docs/reviews/correctness.md + efficiency.md, adjusted to intended behavior."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import executor  # noqa: E402
import matcher  # noqa: E402
import pipeline  # noqa: E402
import store  # noqa: E402
from app.server import normalize  # noqa: E402

P = {"id": "P", "name": "Bellhaven Senior Living Corporate"}


def _locs(n):
    return [{"name": f"Bellhaven Site {i}", "address": f"{100 + i} Main St", "zip": "43000"} for i in range(n)]


class CRM:
    def __init__(self, accounts):
        self.accounts = accounts

    def list_accounts(self):
        return [dict(a) for a in self.accounts]


# P0-1
def test_no_parent_aborts_with_zero_proposals():
    locs = [{"name": "Bellhaven Oak", "address": "1 Main St", "zip": "43000"}]
    accs = [{"id": "a1", "name": "Oak", "street": "1 Main St", "zip": "43000", "parent_id": "X"}]
    with pytest.raises(matcher.NoParentError):
        matcher.build_proposals(locs, accs)


def test_no_parent_pipeline_stores_nothing(tmp_path):
    db = str(tmp_path / "s.db")
    with pytest.raises(matcher.NoParentError):
        pipeline.run(db_path=db, crm=CRM([{"id": "a1", "name": "Oak", "parent_id": "X",
                                           "lifetime_revenue": 0, "outstanding_ar": 0}]),
                     locations=_locs(12))
    c = store.connect(db)
    assert store.list_proposals(c) == [] and store.list_runs(c)[0]["status"] == "error"


# P0-2
def test_empty_scrape_does_not_retire_everything(tmp_path):
    crm = CRM([P, {"id": "c1", "name": "Bellhaven X", "parent_id": "P",
                   "lifetime_revenue": 0, "outstanding_ar": 0}])
    with pytest.raises(pipeline.ScrapeGuardError):
        pipeline.run(db_path=str(tmp_path / "s.db"), crm=crm, locations=[])


def test_scrape_drop_vs_last_run_aborts_without_superseding(tmp_path):
    db = str(tmp_path / "s.db")
    crm = CRM([P, {"id": "c1", "name": "Bellhaven Gone", "street": "9 Elm", "zip": "11111",
                   "parent_id": "P", "lifetime_revenue": 0, "outstanding_ar": 0}])
    pipeline.run(db_path=db, crm=crm, locations=_locs(30))
    c = store.connect(db)
    pending = len(store.list_proposals(c, "pending"))
    assert pending > 0
    with pytest.raises(pipeline.ScrapeGuardError):
        pipeline.run(db_path=db, crm=crm, locations=_locs(14))  # < 50% of 30
    assert len(store.list_proposals(c, "pending")) == pending
    assert store.list_runs(c)[0]["status"] == "error"


# P1-1
def test_failed_does_not_block_reproposal():
    c = store.connect(":memory:")
    p = {"kind": "reparent", "location_key": "k", "account_id": "a1",
         "payload": [{"op": "update", "account_id": "a1", "fields": {"parent_id": "P"}}]}
    pid, _ = store.upsert_proposal(c, p)
    store.set_status(c, pid, "failed")
    _, inserted = store.upsert_proposal(c, dict(p, payload=[{"op": "create", "ref": "new1", "fields": {}}]))
    assert inserted
    # identical payload after failure is reopened as pending
    pid2, reopened = store.upsert_proposal(c, p)
    assert pid2 == pid and reopened and store.get_proposal(c, pid)["status"] == "pending"


def test_decided_still_blocks():
    c = store.connect(":memory:")
    p = {"kind": "field_fix", "location_key": "k", "account_id": "a1",
         "payload": [{"op": "update", "account_id": "a1", "fields": {"zip": "1"}}]}
    pid, _ = store.upsert_proposal(c, p)
    store.set_status(c, pid, "rejected", decided_by="t")
    assert not store.upsert_proposal(c, p)[1]


# P1-2
def test_partial_failure_keeps_created_id():
    class C:
        def create_account(self, f): return {"id": "NEW"}
        def update_account(self, a, f): raise RuntimeError("boom")
        def get_account(self, a): return {}
    r = executor.apply_proposal(C(), {"id": "x", "payload": [
        {"op": "create", "ref": "new1", "fields": {}},
        {"op": "update", "account_id": "old", "fields": {"chow_current_account": "$ref:new1"}}]})
    assert not r["ok"] and r["refs"] == {"new1": "NEW"} and r["log"][0]["id"] == "NEW"


def test_chow_guard_parses_formatted_money():
    assert executor.chow_blocks_reparent({"lifetime_revenue": "$1,200.00", "outstanding_ar": "$1,200"})


# P1-3
def test_review_ui_shows_outstanding_ar():
    d = normalize({"id": "1", "kind": "reparent", "payload": [],
                   "evidence": {"crm": {"lifetime_revenue": 5, "outstanding_ar": 3}}})
    assert d["money"]["crm.outstanding_ar"] == 3 and d["money"]["crm.lifetime_revenue"] == 5


# P1-4 / P2-3
def test_account_matched_by_at_most_one_location():
    locs = [{"name": "Bellhaven Oak", "address": "1 Main St", "zip": "43000"},
            {"name": "Bellhaven Oak Memory", "address": "1 Main St", "zip": "43000"}]
    acc = [P, {"id": "a1", "name": "Bellhaven Oak", "street": "1 Main St", "zip": "43000", "parent_id": "P"}]
    props = matcher.build_proposals(locs, acc)
    ids = [p["account_id"] for p in props if p["kind"] in ("confident_match", "field_fix", "reparent")]
    assert ids.count("a1") == 1
    assert [p["location_key"] for p in props if p["kind"] == "new_account"] == [matcher.location_key(locs[1])]


def test_weak_match_proposes_new_account_and_flags_candidate():
    locs = [{"name": "Bellhaven Paramus", "address": "300 Forest Avenue", "zip": "07652"}]
    acc = [P, {"id": "a8", "name": "Paramus Gardens", "street": "310 Forest Ave", "zip": "07652", "parent_id": "P"}]
    props = matcher.build_proposals(locs, acc)
    kinds = {p["kind"]: p for p in props}
    assert "new_account" in kinds and kinds["needs_review"]["account_id"] == "a8"
    assert kinds["needs_review"]["payload"][0]["fields"]["status"] == "Needs Review"
    assert not [p for p in props if p["kind"] == "stale"]


# P2-4
def test_parent_conflict_is_storable():
    acc = [P, {"id": "P2", "name": "Bellhaven Holdings LLC"},
           {"id": "c", "name": "Bellhaven Oak", "street": "1 Main St", "zip": "43000", "parent_id": "P"},
           {"id": "c2", "name": "Bellhaven Elm", "street": "2 Elm St", "zip": "43000", "parent_id": "P2"}]
    pc = [p for p in matcher.build_proposals([], acc) if p["kind"] == "parent_conflict"]
    assert pc and pc[0]["payload"] and pc[0]["account_id"] in ("P", "P2")
    assert store.upsert_proposal(store.connect(":memory:"), pc[0])[1]


# P1-5
def test_pagination_survives_server_page_cap():
    from crm_client import CRMClient
    rows = [{"id": str(i)} for i in range(120)]
    c = CRMClient(base_url="http://x", token="t")
    assert c.base_url == "http://x/api/v1"  # BH_BASE_URL is the site root
    c._req = lambda m, p, params=None, json_body=None: {
        "items": rows[(params["page"] - 1) * 50: params["page"] * 50], "page_size": 50}  # server caps at 50
    assert len(c.list_accounts()) == 120


# P2-1
def test_chow_id_stable_when_ar_changes():
    loc = {"name": "Bellhaven Oak", "address": "1 Main St", "zip": "43000"}

    def acc(ar):
        return [P, {"id": "a1", "name": "Oak", "street": "1 Main St", "zip": "43000",
                    "parent_id": "X", "lifetime_revenue": 10, "outstanding_ar": ar}]
    p1 = [p for p in matcher.build_proposals([loc], acc(5)) if p["kind"] == "reparent"][0]
    p2 = [p for p in matcher.build_proposals([loc], acc(7)) if p["kind"] == "reparent"][0]
    assert store.proposal_id("reparent", "a1", p1["payload"]) == store.proposal_id("reparent", "a1", p2["payload"])


def test_note_text_does_not_change_id():
    pl = [{"op": "update", "account_id": "a", "fields": {"status": "Inactive", "note": "x"}}]
    pl2 = [{"op": "update", "account_id": "a", "fields": {"status": "Inactive", "note": "y"}}]
    assert store.proposal_id("stale", "a", pl) == store.proposal_id("stale", "a", pl2)


# P3: scraped url absolute
def test_scraper_urls_absolute():
    from bellhaven.scraper import scrape_locations
    listing = '<main><h3><a href="/communities/oak">Bellhaven Oak</a></h3><p>Akron, OH</p></main>'
    detail = "<main><h1>Bellhaven Oak</h1><p>Address</p><p>1 Main St</p><p>Akron, OH 44301</p></main>"
    locs = scrape_locations("https://site.test", fetch=lambda u: detail if u.endswith("/oak") else listing)
    assert locs[0]["url"] == "https://site.test/communities/oak" and locs[0]["zip"] == "44301"
