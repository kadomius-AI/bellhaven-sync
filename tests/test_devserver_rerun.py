"""In-process devserver demo: pipeline -> apply all (except needs_review) -> re-run -> 0 new.

Uses the devserver Flask app via its test client (no sockets, no network)."""
import io
from urllib.parse import urlsplit

import executor
import pipeline
import store
from bellhaven.scraper import scrape_locations
from crm_client import CRMClient
from devserver.app import create_app

TOKEN = "test-token"
BASE = "http://devserver.test"


class _Resp:
    def __init__(self, r):
        self.status_code, self.headers, self.content = r.status_code, r.headers, r.data
        self.text = r.get_data(as_text=True)
        self._r = r

    def json(self):
        return self._r.get_json()


class _Session:
    """requests.Session look-alike backed by a Flask test client."""

    def __init__(self, client):
        self.c, self.headers = client, {}

    def request(self, method, url, params=None, json=None, timeout=None):
        return _Resp(self.c.open(urlsplit(url).path, method=method, query_string=params,
                                 json=json, headers=dict(self.headers)))


def _setup():
    app = create_app(token=TOKEN)
    tc = app.test_client()
    crm = CRMClient(BASE, TOKEN, session=_Session(tc), max_retries=0)

    def fetch(url):
        parts = urlsplit(url)
        return tc.get(parts.path, query_string=parts.query).get_data(as_text=True)

    return app, crm, scrape_locations(BASE, fetch=fetch)


def _apply_all(conn, crm):
    n = 0
    for p in store.list_proposals(conn, "pending"):
        if p["kind"] == "needs_review":
            continue
        assert store.claim_for_apply(conn, p["id"], decided_by="test")
        res = executor.apply_proposal(crm, store.get_proposal(conn, p["id"]), conn)
        assert res["ok"], (p["kind"], res)
        n += 1
    return n


def test_devserver_rerun_is_idempotent(tmp_path):
    app, crm, locs = _setup()
    db = str(tmp_path / "state.db")
    c1 = pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO())
    assert c1["new"] > 0
    conn = store.connect(db)
    assert _apply_all(conn, crm) > 0
    c2 = pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO())
    assert c2["new"] == 0, (c2, [(p["kind"], p.get("account_id"), p.get("location_key")) for p in store.list_proposals(conn, "pending")])
    # and stays stable on a third run
    c3 = pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO())
    assert c3["new"] == 0, c3


def test_devserver_rerun_without_store_proposes_nothing_actionable(tmp_path):
    """Matcher-level check: after applying, a fresh DB sees no actionable proposals except the
    still-open needs_review pair (the store must not be what hides re-proposals)."""
    app, crm, locs = _setup()
    conn = store.connect(str(tmp_path / "a.db"))
    pipeline.run(db_path=str(tmp_path / "a.db"), crm=crm, locations=locs, out=io.StringIO())
    _apply_all(conn, crm)
    c = pipeline.run(db_path=str(tmp_path / "b.db"), crm=crm, locations=locs, out=io.StringIO())
    assert set(c["by_kind"]) <= {"needs_review", "new_account"}, c["by_kind"]


def _granville(name="Bellhaven of Granville", city="Granville", zip_="43023"):
    import matcher
    loc = {"name": "Bellhaven of Granville", "address": "1500 Newark Granville Rd", "city": "Granville",
           "state": "OH", "zip": "43023"}
    accounts = [{"id": "P", "name": "Bellhaven Senior Living", "parent_id": None, "lifetime_revenue": 1},
                {"id": "C1", "name": "Bellhaven of Kent", "street": "1 Main St", "city": "Kent",
                 "state": "OH", "zip": "44240", "parent_id": "P"},
                {"id": "G", "name": name, "street": "1450 Newark Granville Rd", "city": city,
                 "state": "OH", "zip": zip_, "parent_id": "P", "lifetime_revenue": 60000}]
    return [p for p in matcher.build_proposals([loc], accounts) if p["account_id"] == "G"
            or p["kind"] == "new_account"]


def test_street_number_change_is_address_field_fix():
    ps = _granville()
    assert [p["kind"] for p in ps] == ["field_fix"], ps
    p = ps[0]
    assert abs(p["confidence"] - 0.8) < 0.01
    assert p["payload"][0]["fields"]["street"] == "1500 Newark Granville Rd"
    assert "street number changed" in p["evidence"]["scores"]["rule"]


def test_street_number_change_needs_exact_name_city_zip():
    assert "new_account" in {p["kind"] for p in _granville(name="Granville Care Center")}
    assert "new_account" in {p["kind"] for p in _granville(zip_="43024")}
