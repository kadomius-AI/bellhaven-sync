"""Round-3 review fixes: resume after PATCH failure, no POST retry, applying/stuck,
CRM partial-fetch guards, stale-approval guard, --check write-field warning."""
import io
import os
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import crm_client  # noqa: E402
import executor  # noqa: E402
import pipeline  # noqa: E402
import store  # noqa: E402
from tests.test_core import FakeClient  # noqa: E402

CHOW = [{"op": "create", "ref": "n", "fields": {"name": "New"}},
        {"op": "update", "account_id": "C1", "fields": {"chow_current_account": "$ref:n"}}]


class FlakyPatch(FakeClient):
    def __init__(self, accounts, fail=1):
        super().__init__(accounts)
        self.fail = fail

    def update_account(self, i, f):
        if self.fail:
            self.fail -= 1
            raise crm_client.CRMError("PATCH /accounts: HTTP 503", 503)
        return super().update_account(i, f)


class ResumeAfterPatchFailure(unittest.TestCase):
    def test_create_ok_patch_fails_reapprove_no_second_post(self):
        c = store.connect(":memory:")
        p = {"kind": "chow", "location_key": "L", "account_id": "C1", "payload": CHOW}
        pid, _ = store.upsert_proposal(c, p)
        cl = FlakyPatch([{"id": "C1", "name": "Old", "parent_id": "P"}])
        self.assertTrue(store.claim_for_apply(c, pid, "rev"))
        self.assertEqual(store.get_proposal(c, pid)["status"], "applying")
        r1 = executor.apply_proposal(cl, store.get_proposal(c, pid), c)
        self.assertFalse(r1["ok"])
        self.assertTrue(store.upsert_proposal(c, p)[1])  # reopened, result kept
        self.assertTrue(store.claim_for_apply(c, pid, "rev"))
        r2 = executor.apply_proposal(cl, store.get_proposal(c, pid), c)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(sum(1 for x in cl.calls if x[0] == "create"), 1)
        self.assertEqual(cl.a["C1"]["chow_current_account"], "new-1")
        self.assertEqual(store.get_proposal(c, pid)["status"], "applied")


def _client(responses, **kw):
    sess = mock.Mock(headers={})
    sess.request.side_effect = responses
    return crm_client.CRMClient("https://h", "t", session=sess, **kw), sess


def _resp(status, body=None):
    r = mock.Mock(status_code=status, text=str(body), content=b"x" if body is not None else b"", headers={})
    r.json.return_value = body
    return r


@mock.patch("crm_client.time.sleep", lambda s: None)
class NoPostRetry(unittest.TestCase):
    def test_post_timeout_not_retried(self):
        cl, sess = _client([requests.Timeout("t"), _resp(201, {"id": "X"})])
        with self.assertRaises(crm_client.CRMError) as e:
            cl.create_account({"name": "a"})
        self.assertEqual(sess.request.call_count, 1)
        self.assertIn("verify in the CRM", str(e.exception))

    def test_post_5xx_not_retried(self):
        cl, sess = _client([_resp(502, "bad"), _resp(201, {"id": "X"})])
        with self.assertRaises(crm_client.CRMError):
            cl.create_account({"name": "a"})
        self.assertEqual(sess.request.call_count, 1)

    def test_get_and_patch_still_retried(self):
        cl, sess = _client([_resp(503, "x"), _resp(200, {"id": "A"})])
        self.assertEqual(cl.get_account("A"), {"id": "A"})
        cl, sess = _client([requests.ConnectionError("x"), _resp(200, {"id": "A"})])
        cl.update_account("A", {"name": "b"})
        self.assertEqual(sess.request.call_count, 2)

    def test_server_ignoring_page_with_total_raises(self):
        page = {"items": [{"id": "1"}, {"id": "2"}], "total": 5}
        cl, _ = _client([_resp(200, page), _resp(200, page)])
        with self.assertRaises(crm_client.CRMError) as e:
            cl.list_accounts()
        self.assertIn("total=5", str(e.exception))


class StuckApplying(unittest.TestCase):
    def test_old_applying_becomes_failed_retryable(self):
        c = store.connect(":memory:")
        pid, _ = store.upsert_proposal(c, {"kind": "k", "location_key": "L", "account_id": "A", "payload": [1]})
        store.claim_for_apply(c, pid, "rev")
        self.assertEqual(store.recover_stuck(c), [])  # fresh: left alone
        c.execute("UPDATE proposals SET decided_at='2000-01-01T00:00:00+00:00' WHERE id=?", (pid,))
        self.assertEqual(store.recover_stuck(c), [pid])
        row = store.get_proposal(c, pid)
        self.assertEqual(row["status"], "failed")
        self.assertTrue(row["result"]["retryable"])
        self.assertTrue(store.upsert_proposal(c, {"kind": "k", "location_key": "L", "account_id": "A",
                                                  "payload": [1]})[1])


class StaleApproval(unittest.TestCase):
    def _prop(self):
        return {"id": "s", "payload": [{"op": "update", "account_id": "A", "fields": {"city": "Newark", "note": "n"}}],
                "evidence": {"crm": {"id": "A", "city": "Nwk"}, "diffs": {"city": {"crm": "Nwk", "website": "Newark"}}}}

    def test_field_drift_aborts(self):
        cl = FakeClient([{"id": "A", "city": "Hoboken"}])
        r = executor.apply_proposal(cl, self._prop())
        self.assertFalse(r["ok"])
        self.assertIn("stale proposal", r["error"])
        self.assertEqual(cl.calls, [])

    def test_unchanged_applies(self):
        cl = FakeClient([{"id": "A", "city": "Nwk"}])
        self.assertTrue(executor.apply_proposal(cl, self._prop())["ok"])

    def test_no_evidence_no_guard(self):
        cl = FakeClient([{"id": "A", "city": "Hoboken"}])
        p = dict(self._prop(), evidence=None)
        self.assertTrue(executor.apply_proposal(cl, p)["ok"])

    def test_old_values_preferred_over_crm_snapshot(self):
        # matcher's evidence.old_values says city was "Nwk"; the crm snapshot (if used) would say "Hoboken"
        ev = {"old_values": {"A": {"city": "Nwk"}}, "crm": {"id": "A", "city": "Hoboken"}}
        p = dict(self._prop(), evidence=ev)
        self.assertEqual(executor.expected_old_values(ev, "A"), {"city": "Nwk"})
        self.assertTrue(executor.apply_proposal(FakeClient([{"id": "A", "city": "Nwk"}]), p)["ok"])
        cl = FakeClient([{"id": "A", "city": "Hoboken"}])
        r = executor.apply_proposal(cl, p)
        self.assertFalse(r["ok"])
        self.assertIn("stale proposal", r["error"])
        self.assertEqual(cl.calls, [])

    def test_old_values_for_other_account_falls_back(self):
        ev = {"old_values": {"B": {"city": "X"}}, "crm": {"id": "A", "city": "Nwk"}}
        self.assertEqual(executor.expected_old_values(ev, "A")["city"], "Nwk")


class PipelineGuards(unittest.TestCase):
    def test_account_ratio_guard(self):
        pipeline.check_accounts(60, 100)
        pipeline.check_accounts(10, None)
        with self.assertRaises(pipeline.ScrapeGuardError):
            pipeline.check_accounts(40, 100)

    def test_check_warns_missing_write_fields(self):
        cl = mock.Mock()
        acct = {k: None for k in pipeline.REQUIRED_ACCOUNT_FIELDS}
        cl._req.side_effect = [{"me": 1}, [acct]]
        cl._items.side_effect = crm_client.CRMClient._items
        out = io.StringIO()
        with mock.patch.object(pipeline, "make_client", return_value=cl):
            self.assertEqual(pipeline.check(out), 0)
        self.assertIn("chow_current_account", out.getvalue())
        self.assertIn("WARNING", out.getvalue())


if __name__ == "__main__":
    unittest.main()
