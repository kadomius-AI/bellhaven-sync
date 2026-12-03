import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import store, executor


class FakeClient:
    def __init__(self, accounts):
        self.a = {x["id"]: dict(x) for x in accounts}
        self.n = 0
        self.calls = []

    def get_account(self, i): return dict(self.a[i])
    def list_accounts(self): return list(self.a.values())
    def create_account(self, f):
        self.n += 1; i = f"new-{self.n}"; self.a[i] = dict(f, id=i)
        self.calls.append(("create", f)); return self.a[i]
    def update_account(self, i, f):
        self.a[i].update(f); self.calls.append(("update", i, f)); return self.a[i]


class StoreTests(unittest.TestCase):
    def setUp(self): self.c = store.connect(":memory:")

    def test_dedupe_and_decided(self):
        p = {"kind": "reparent", "location_key": "k1", "account_id": "A",
             "payload": [{"op": "update", "account_id": "A", "fields": {"parent_id": "P"}}]}
        pid, ins = store.upsert_proposal(self.c, p); self.assertTrue(ins)
        self.assertFalse(store.upsert_proposal(self.c, p)[1])
        store.set_status(self.c, pid, "rejected", decided_by="me")
        p2 = dict(p, payload=[{"op": "update", "account_id": "A", "fields": {"parent_id": "Q"}}])
        self.assertFalse(store.upsert_proposal(self.c, p2)[1])
        self.assertEqual(len(store.list_proposals(self.c)), 1)
        self.assertEqual(store.get_proposal(self.c, pid)["decided_by"], "me")

    def test_pending_allows_new_variant(self):
        p = {"kind": "k", "location_key": "L", "account_id": None, "payload": [1]}
        store.upsert_proposal(self.c, p)
        self.assertTrue(store.upsert_proposal(self.c, dict(p, payload=[2]))[1])

    def test_runs(self):
        r = store.start_run(self.c); store.finish_run(self.c, r, stats={"n": 1})
        self.assertEqual(store.list_runs(self.c)[0]["status"], "ok")


class ExecTests(unittest.TestCase):
    def setUp(self): self.c = store.connect(":memory:")

    def _prop(self, payload):
        pid, _ = store.upsert_proposal(self.c, {"kind": "x", "location_key": "L", "payload": payload})
        store.set_status(self.c, pid, "approved")
        return store.get_proposal(self.c, pid)

    def test_create_then_ref(self):
        fc = FakeClient([{"id": "A", "parent_id": None, "lifetime_revenue": 0, "outstanding_ar": 0}])
        p = self._prop([{"op": "create", "ref": "new1", "fields": {"name": "Parent"}},
                        {"op": "update", "account_id": "A", "fields": {"parent_id": "$ref:new1"}}])
        r = executor.apply_proposal(fc, p, self.c)
        self.assertTrue(r["ok"], r)
        self.assertEqual(fc.a["A"]["parent_id"], "new-1")
        self.assertEqual(store.get_proposal(self.c, p["id"])["status"], "applied")

    def test_chow_guard(self):
        fc = FakeClient([{"id": "A", "parent_id": "old", "lifetime_revenue": 10, "outstanding_ar": "5"}])
        p = self._prop([{"op": "update", "account_id": "A", "fields": {"parent_id": "P", "note": "x"}}])
        r = executor.apply_proposal(fc, p, self.c)
        self.assertFalse(r["ok"]); self.assertIn("CHOW", r["error"])
        self.assertEqual(fc.calls, [])
        self.assertEqual(store.get_proposal(self.c, p["id"])["status"], "failed")

    def test_chow_allows_zero_ar(self):
        fc = FakeClient([{"id": "A", "parent_id": "old", "lifetime_revenue": 10, "outstanding_ar": 0}])
        r = executor.apply_proposal(fc, {"id": "z", "payload": {"actions": [
            {"op": "update", "account_id": "A", "fields": {"parent_id": "P"}}]}})
        self.assertTrue(r["ok"]); self.assertEqual(fc.a["A"]["parent_id"], "P")

    def test_unknown_op(self):
        r = executor.apply_proposal(FakeClient([]), {"id": "z", "payload": [{"op": "delete"}]})
        self.assertFalse(r["ok"])


class ClientTests(unittest.TestCase):
    def test_pagination_and_retry(self):
        import crm_client

        class R:
            def __init__(s, code, data): s.status_code, s._d, s.headers, s.text, s.content = code, data, {}, "", b"x"
            def json(s): return s._d

        class S:
            headers = {}
            def __init__(s): s.n = 0
            def request(s, m, url, params=None, json=None, timeout=None):
                s.n += 1
                if s.n == 1: return R(503, None)
                pg = params["page"]
                return R(200, {"items": [{"id": f"{pg}-{i}"} for i in range(2 if pg < 3 else (1 if pg == 3 else 0))]})

        c = crm_client.CRMClient("http://x", "t", page_size=2, session=S())
        crm_client.time.sleep = lambda s: None
        self.assertEqual(len(c.list_accounts()), 5)


if __name__ == "__main__":
    unittest.main()
