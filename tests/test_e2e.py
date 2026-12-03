"""End-to-end offline: fixture HTML -> fake in-memory CRM -> pipeline -> approve -> executor -> re-run."""
import copy, io, os
import pipeline, store, executor
from bellhaven.scraper import scrape_locations

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def fake_fetch(url):
    if "/communities/" in url:
        name = "detail_" + url.rstrip("/").rsplit("/", 1)[1] + ".html"
    else:
        name = "listing_page2.html" if "page=" in url and not url.endswith("page=1") else "listing_page1.html"
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


class FakeCRM:
    def __init__(self, accounts):
        self.accounts = {a["id"]: a for a in copy.deepcopy(accounts)}
        self.writes = []
        self._n = 0

    def list_accounts(self, **_):
        return [dict(a) for a in self.accounts.values()]

    def get_account(self, aid):
        return dict(self.accounts[aid])

    def create_account(self, fields):
        self._n += 1
        aid = f"NEW{self._n}"
        self.accounts[aid] = {"id": aid, "lifetime_revenue": 0, "outstanding_ar": 0,
                              "chow_current_account": None, "duplicate_of_account": None, **fields}
        self.writes.append(("create", aid, fields))
        return self.accounts[aid]

    def update_account(self, aid, fields):
        self.accounts[aid].update(fields)
        self.writes.append(("update", aid, fields))
        return self.accounts[aid]


def acct(id_, name, street="", city="", state="", zip_="", parent="CORP", rev=0, ar=0, status="Active"):
    return {"id": id_, "name": name, "street": street, "city": city, "state": state, "zip": zip_,
            "parent_id": parent, "status": status, "lifetime_revenue": rev, "outstanding_ar": ar,
            "chow_current_account": None, "duplicate_of_account": None, "note": ""}


def test_end_to_end(tmp_path):
    locs = scrape_locations("https://example.test", fetch=fake_fetch)
    assert locs, "fixture scrape returned nothing"
    l0 = locs[0]
    accounts = [acct("CORP", "Bellhaven Senior Living", parent=None, rev=5e6),
                acct("OTHER", "Evergreen Holdings", parent=None),
                # first location sits under the wrong parent and has revenue+AR -> CHOW create-new
                acct("A1", l0["name"], l0["address"], l0["city"], l0["state"], l0["zip"],
                     parent="OTHER", rev=1000, ar=50),
                acct("GONE", "Bellhaven of Nowhere", "1 Nope Rd", "Nowhere", "OH", "43000")]
    crm = FakeCRM(accounts)
    db = str(tmp_path / "state.db")

    out = io.StringIO()
    dry = pipeline.run(dry_run=True, db_path=db, crm=crm, locations=locs, out=out, min_locations=1)
    assert not os.path.exists(db) and crm.writes == []

    c1 = pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO(), min_locations=1)
    assert c1["new"] == dry["proposals"] > 0 and crm.writes == []
    conn = store.connect(db)
    pend = store.list_proposals(conn, "pending")
    kinds = {p["kind"] for p in pend}
    assert "reparent" in kinds and "stale" in kinds, kinds

    # CHOW: old account only gets chow_current_account
    chow = next(p for p in pend if p["kind"] == "reparent")
    upd = [a for a in chow["payload"] if a["op"] == "update"][0]
    assert set(upd["fields"]) == {"chow_current_account"}

    assert store.claim_for_apply(conn, chow["id"], "tester")
    assert not store.claim_for_apply(conn, chow["id"], "tester")  # second claim loses
    res = executor.apply_proposal(crm, store.get_proposal(conn, chow["id"]), conn)
    assert res["ok"], res
    assert crm.accounts["A1"]["parent_id"] == "OTHER"
    assert crm.accounts["A1"]["chow_current_account"].startswith("NEW")
    stale = next(p for p in pend if p["kind"] == "stale")
    store.set_status(conn, stale["id"], "rejected", decided_by="tester")

    # re-run: decided items not re-proposed; nothing new
    c2 = pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO(), min_locations=1)
    assert c2["new"] == 0, c2
    statuses = [p["status"] for p in store.list_proposals(conn)]
    assert statuses.count("applied") == 1 and statuses.count("rejected") == 1
    assert len(store.list_runs(conn)) == 2
