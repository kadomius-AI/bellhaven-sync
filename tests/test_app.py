import json, os, re, sqlite3, sys, tempfile
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.server import create_app


class FakeBackend:
    """Temp-SQLite store matching the proposals schema + fake executor."""
    def __init__(self, path, fail=False):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""create table proposals(id integer primary key, kind text, location_key text, account_id text,
            payload_json text, evidence_json text, confidence real, status text default 'pending', created_at text,
            decided_at text, decided_by text, result_json text)""")
        self.applied, self.fail = [], fail

    def add(self, **kw):
        cur = self.db.execute("insert into proposals(kind,location_key,account_id,payload_json,evidence_json,confidence,status,created_at)"
                              " values(?,?,?,?,?,?,?,datetime('now'))",
                              (kw.get("kind", "update"), "loc-1", kw.get("account_id", "A1"), json.dumps(kw.get("payload", {})),
                               json.dumps(kw.get("evidence", {})), kw.get("confidence", 0.9), kw.get("status", "pending")))
        return cur.lastrowid

    def list(self, status=None):
        q, a = "select * from proposals", ()
        if status:
            q, a = q + " where status=?", (status,)
        return [dict(r) for r in self.db.execute(q, a)]

    def get(self, pid):
        r = self.db.execute("select * from proposals where id=?", (pid,)).fetchone()
        return dict(r) if r else None

    def set_status(self, pid, status, decided_by=None, decided_at=None, result_json=None):
        self.db.execute("update proposals set status=?, decided_by=?, decided_at=?, result_json=? where id=?",
                        (status, decided_by, decided_at, result_json, pid))

    def apply(self, proposal):
        self.applied.append(proposal["id"])
        if self.fail:
            raise RuntimeError("CRM 500")
        return {"ok": True, "calls": 1}


EV = {"summary": "Phone changed", "website": {"phone": "555-1", "name": "Acme"},
      "crm": {"id": "A1", "phone": "555-2", "name": "Acme", "lifetime_revenue": 120000, "outstanding_ar": 3400},
      "diffs": {"phone": {"website": "555-1", "crm": "555-2"}}, "scores": {"name": 1.0},
      "reasoning": "Same name and address"}


@pytest.fixture
def setup(tmp_path):
    def make(fail=False):
        b = FakeBackend(str(tmp_path / "state.db"), fail=fail)
        app = create_app(b, secret_key="t")
        app.testing = True
        return b, app.test_client()
    return make


def csrf(client, pid):
    html = client.get(f"/proposal/{pid}").get_data(as_text=True)
    return re.search(r'name=csrf value="([0-9a-f]+)"', html).group(1)


def test_queue_filters_and_counts(setup):
    b, c = setup()
    b.add(kind="update", evidence=EV); b.add(kind="chow", confidence=0.4); b.add(kind="update", status="rejected")
    h = c.get("/").get_data(as_text=True)
    assert "kind=update&sort=created\">" in h and ">update</span><b>2</b>" in h and ">chow</span><b>1</b>" in h and "Phone changed" in h and "40%" in h
    h = c.get("/?status=pending&kind=chow").get_data(as_text=True)
    assert "#2" in h and "#1<" not in h


def test_detail_shows_diffs_actions_money_chow(setup):
    b, c = setup()
    pid = b.add(kind="reparent", evidence=EV, payload=[
        {"op": "create", "ref": "new1", "fields": {"name": "NewCo", "note": "mentions chow and create"}},
        {"op": "update", "account_id": "A1", "fields": {"chow_current_account": "$ref:new1"}}])
    h = c.get(f"/proposal/{pid}").get_data(as_text=True)
    assert 'class="diff"' in h and "POST /accounts" in h and "chow_current_account on the OLD account" in h
    assert "crm.outstanding_ar" in h and "crm.lifetime_revenue" in h and "/accounts/A1" in h
    # CHOW banner is driven by actions, not by text in notes
    pid2 = b.add(kind="field_fix", evidence=EV, payload=[
        {"op": "update", "account_id": "A1", "fields": {"note": "create chow"}}])
    assert "chow_current_account on the OLD account" not in c.get(f"/proposal/{pid2}").get_data(as_text=True)


def test_get_approve_not_allowed_and_csrf_required(setup):
    b, c = setup()
    pid = b.add(evidence=EV)
    assert c.get(f"/proposal/{pid}/approve").status_code == 405
    c.get(f"/proposal/{pid}")
    assert c.post(f"/proposal/{pid}/approve", data={"csrf": "bad"}).status_code == 400
    assert b.applied == [] and b.get(pid)["status"] == "pending"


def test_approve_applies_once(setup):
    b, c = setup()
    pid = b.add(evidence=EV)
    t = csrf(c, pid)
    c.post(f"/proposal/{pid}/approve", data={"csrf": t, "reviewer": "abdel", "note": "looks right"})
    c.post(f"/proposal/{pid}/approve", data={"csrf": t, "reviewer": "abdel"})
    row = b.get(pid)
    assert b.applied == [pid] and row["status"] == "applied" and row["decided_by"] == "abdel"
    assert json.loads(row["result_json"])["reviewer_note"] == "looks right"


def test_approve_uses_claim_and_applying_blocks(setup, monkeypatch):
    b, c = setup()
    pid = b.add(evidence=EV)
    seen = []

    def claim(p, decided_by=None):
        cur = b.db.execute("update proposals set status='applying', decided_by=? where id=? and status='pending'",
                           (decided_by, p))
        return cur.rowcount == 1
    b.claim = claim
    orig_set = b.set_status
    b.set_status = lambda p, st, **kw: (seen.append(st), orig_set(p, st, **kw))
    tok = csrf(c, pid)
    c.post(f"/proposal/{pid}/approve", data={"csrf": tok, "reviewer": "abdel"})
    assert seen == ["applied"] and b.get(pid)["status"] == "applied"  # never overwritten with 'approved'
    pid2 = b.add(evidence=EV, status="applying")
    h = c.post(f"/proposal/{pid2}/approve", data={"csrf": tok}, follow_redirects=True).get_data(as_text=True)
    assert "being applied" in h and b.applied == [pid] and b.get(pid2)["status"] == "applying"
    assert "st-applying" in c.get("/").get_data(as_text=True)
    assert f"#{pid2}" in c.get("/history").get_data(as_text=True)


def test_app_decided_matches_store():
    import store
    from app import server
    assert server.DECIDED is store.DECIDED and "applying" in server.STATUSES


def test_persistent_secret_stable(tmp_path, monkeypatch):
    from app import server
    f = tmp_path / "d" / ".secret"
    s1 = server.persistent_secret(str(f))
    assert s1 and server.persistent_secret(str(f)) == s1 and (os.stat(f).st_mode & 0o777) == 0o600
    monkeypatch.delenv("BH_SECRET", raising=False)
    monkeypatch.setattr(server, "SECRET_FILE", str(f))
    assert server.create_app(object()).secret_key == s1


def test_approve_failure_recorded(setup):
    b, c = setup(fail=True)
    pid = b.add(evidence=EV)
    c.post(f"/proposal/{pid}/approve", data={"csrf": csrf(c, pid), "reviewer": "x"})
    assert b.get(pid)["status"] == "failed"
    assert "CRM 500" in c.get(f"/proposal/{pid}").get_data(as_text=True)


def test_reject_requires_reason_and_never_applies(setup):
    b, c = setup()
    pid = b.add(evidence=EV)
    t = csrf(c, pid)
    assert c.post(f"/proposal/{pid}/reject", data={"csrf": t, "reason": ""}).status_code == 400
    c.post(f"/proposal/{pid}/reject", data={"csrf": t, "reason": "wrong match", "reviewer": "x"})
    assert b.get(pid)["status"] == "rejected" and b.applied == []
    c.post(f"/proposal/{pid}/approve", data={"csrf": t})
    assert b.applied == []


def test_summary_column_and_bad_json(setup):
    b, c = setup()
    pid = b.add(evidence=EV)
    b.db.execute("update proposals set evidence_json='not json' where id=?", (pid,))
    assert c.get(f"/proposal/{pid}").status_code == 200 and c.get("/").status_code == 200


CHOW_PAYLOAD = [{"op": "create", "ref": "new1", "fields": {"name": "NewCo", "parent_id": "P1"}},
                {"op": "update", "account_id": "A1", "fields": {"chow_current_account": "$ref:new1"}}]


def test_queue_header_last_run_sort_and_kind_badges(setup):
    b, c = setup()
    b.runs = lambda limit=5: [{"id": 3, "started_at": "2026-12-01T06:00:00", "finished_at": "2026-12-01T06:01:00",
                               "status": "ok", "error": None}]
    b.add(kind="field_fix", confidence=0.9); b.add(kind="stale", confidence=0.3); b.add(kind="duplicate", status="applied")
    h = c.get("/?sort=conf_asc").get_data(as_text=True)
    assert "2026-12-01T06:01:00" in h and "Last pipeline run" in h
    assert "k-fix" in h and "k-stale" in h and "k-dup" in h
    assert h.index('href="/proposal/2"') < h.index('href="/proposal/1"')  # low confidence first
    h = c.get("/?sort=conf_desc").get_data(as_text=True)
    assert h.index('href="/proposal/1"') < h.index('href="/proposal/2"')
    assert "Proposals</div><div class=n>3</div>" in h and "no runs logged" not in h


def test_queue_without_runs_backend(setup):
    b, c = setup()
    assert "no runs logged" in c.get("/").get_data(as_text=True)


def test_detail_before_after_and_chow_branch(setup):
    b, c = setup()
    pid = b.add(kind="reparent", evidence={**EV, "parent_account_id": "P1",
                                           "crm": {**EV["crm"], "parent_id": "OLD"}}, payload=CHOW_PAYLOAD)
    h = c.get(f"/proposal/{pid}").get_data(as_text=True)
    assert "What will change" in h and "Account A1" in h and "New account" in h
    assert "Branch A: preserve old account" in h and "$120,000.00" in h and "$3,400.00" in h
    assert "OLD → P1" in h and "do not match this branch" not in h
    assert "<details><summary>JSON body" in h and "Create account &#39;NewCo&#39; under parent P1" in h
    # zero AR -> branch B; a CHOW payload with no AR is flagged as inconsistent
    ev2 = {**EV, "crm": {**EV["crm"], "outstanding_ar": 0}}
    pid2 = b.add(kind="reparent", evidence=ev2, payload=CHOW_PAYLOAD)
    h2 = c.get(f"/proposal/{pid2}").get_data(as_text=True)
    assert "Branch B: re-parent in place" in h2 and "do not match this branch" in h2
    # field_fix: before/after shows old value and new value
    pid3 = b.add(kind="field_fix", evidence=EV, payload=[{"op": "update", "account_id": "A1", "fields": {"phone": "555-1"}}])
    h3 = c.get(f"/proposal/{pid3}").get_data(as_text=True)
    assert 'class="old">555-2' in h3 and 'class="new">555-1' in h3 and "Branch" not in h3
    assert "<span>Same name and address</span></li>" in h3


def test_keyboard_nav_links(setup):
    b, c = setup()
    p1, p2, p3 = b.add(), b.add(), b.add()
    h = c.get(f"/proposal/{p2}").get_data(as_text=True)
    assert f'href="/proposal/{p1}" id=prev' in h and f'href="/proposal/{p3}" id=next' in h
    assert "e.key==='a'" in h and "e.key==='j'" in h


def test_approve_and_next_shows_result_and_crm_link(setup):
    b, c = setup()
    p1, p2 = b.add(evidence=EV), b.add(evidence=EV)
    r = c.post(f"/proposal/{p1}/approve", data={"csrf": csrf(c, p1), "reviewer": "abdel", "next": "1"})
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/proposal/{p2}")
    h = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "applied to the CRM" in h and 'value="abdel"' in h  # flash + remembered reviewer
    h = c.get(f"/proposal/{p1}").get_data(as_text=True)
    assert "<h3>Result <span class=\"badge st-applied\">" in h and "Applied" in h and "/accounts/A1" in h and "Raw result JSON" in h
    # last pending -> back to queue
    r = c.post(f"/proposal/{p2}/approve", data={"csrf": csrf(c, p2), "reviewer": "abdel", "next": "1"})
    assert "status=pending" in r.headers["Location"]
    assert b.applied == [p1, p2]


def test_history_lists_decisions(setup):
    b, c = setup()
    p1, p2, p3 = b.add(evidence=EV), b.add(evidence=EV), b.add(evidence=EV)
    c.post(f"/proposal/{p1}/approve", data={"csrf": csrf(c, p1), "reviewer": "ann", "note": "verified on site"})
    c.post(f"/proposal/{p2}/reject", data={"csrf": csrf(c, p2), "reviewer": "bob", "reason": "wrong facility"})
    h = c.get("/history").get_data(as_text=True)
    assert "ann" in h and "verified on site" in h and "bob" in h and "wrong facility" in h
    assert f'href="/proposal/{p3}"' not in h and "st-applied" in h and "st-rejected" in h
    assert c.post("/history").status_code == 405


def test_xss_escaped(setup):
    b, c = setup()
    pid = b.add(evidence={**EV, "reasoning": "<script>alert(1)</script>"})
    assert "<script>alert(1)</script>" not in c.get(f"/proposal/{pid}").get_data(as_text=True)
