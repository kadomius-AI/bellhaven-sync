"""Resumable CHOW apply, decided_at on applied/failed, and first-live-run error messages."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import crm_client  # noqa: E402
import executor  # noqa: E402
import store  # noqa: E402
from tests.test_core import FakeClient  # noqa: E402

CHOW = [{"op": "create", "ref": "newparent", "fields": {"name": "New Owner LLC"}},
        {"op": "update", "account_id": "C1", "fields": {"parent_id": "$ref:newparent"}}]


def _accounts(ar="500"):
    return [{"id": "C1", "name": "Loc", "parent_id": "OLD", "lifetime_revenue": "1000", "outstanding_ar": ar}]


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.c = store.connect(":memory:")
        self.pid, _ = store.upsert_proposal(self.c, {"kind": "chow", "location_key": "L", "account_id": "C1",
                                                     "payload": CHOW})

    def _apply(self, client):
        self.assertTrue(store.claim_for_apply(self.c, self.pid, decided_by="rev"))
        return executor.apply_proposal(client, store.get_proposal(self.c, self.pid), self.c)

    def test_failed_after_create_reuses_id_on_reapply(self):
        client = FakeClient(_accounts(ar="500"))  # CHOW guard refuses the re-parent
        r1 = self._apply(client)
        self.assertFalse(r1["ok"])
        self.assertTrue(r1["partial"])
        self.assertEqual(r1["refs"], {"newparent": "new-1"})
        row = store.get_proposal(self.c, self.pid)
        self.assertEqual(row["status"], "failed")
        self.assertIsNotNone(row["decided_at"])
        self.assertEqual(row["decided_by"], "rev")  # approver kept

        client.a["C1"]["outstanding_ar"] = "0"  # AR cleared; re-propose and re-apply
        _, reopened = store.upsert_proposal(self.c, {"kind": "chow", "location_key": "L", "account_id": "C1",
                                                     "payload": CHOW})
        self.assertTrue(reopened)
        r2 = self._apply(client)
        self.assertTrue(r2["ok"], r2)
        self.assertTrue(r2["resumed"])
        self.assertEqual([c[0] for c in client.calls].count("create"), 1)  # no second account
        self.assertEqual(client.a["C1"]["parent_id"], "new-1")
        self.assertTrue(r2["log"][0]["reused"])
        row = store.get_proposal(self.c, self.pid)
        self.assertEqual(row["status"], "applied")
        self.assertIsNotNone(row["decided_at"])

    def test_without_conn_uses_result_on_proposal(self):  # app/server.py path
        client = FakeClient(_accounts(ar="0"))
        prop = {"id": "x", "payload": CHOW,
                "result": {"ok": False, "log": [{"i": 0, "op": "create", "ref": "newparent", "id": "EXIST"}]}}
        r = executor.apply_proposal(client, prop)
        self.assertTrue(r["ok"])
        self.assertEqual(client.calls, [("update", "C1", {"parent_id": "EXIST"})])

    def test_successful_prior_result_not_resumed(self):
        self.assertEqual(executor.prior_creates({"ok": True, "log": [{"i": 0, "op": "create", "id": "Z"}]}), {})
        self.assertEqual(executor.prior_creates(None), {})


class ErrorMessageTests(unittest.TestCase):
    def _client(self, status, body="x", content=b"x"):
        resp = mock.Mock(status_code=status, text=body, content=content, headers={})
        resp.json.return_value = body
        sess = mock.Mock(headers={})
        sess.request.return_value = resp
        return crm_client.CRMClient("https://h", "t", session=sess, max_retries=0)

    def test_401_403_mention_token(self):
        for st in (401, 403):
            with self.assertRaises(crm_client.CRMError) as e:
                self._client(st).get_account("A")
            self.assertIn("check BH_TOKEN", str(e.exception))
            self.assertEqual(e.exception.status, st)

    def test_404_on_endpoint_hints_api_notes(self):
        with self.assertRaises(crm_client.CRMError) as e:
            self._client(404).list_accounts()
        self.assertIn("API_NOTES", str(e.exception))

    def test_unexpected_shape_shows_300_chars(self):
        with self.assertRaises(crm_client.CRMError) as e:
            crm_client.CRMClient._items({"weird": "y" * 1000})
        msg = str(e.exception)
        self.assertIn("y" * 280, msg)
        self.assertNotIn("y" * 400, msg)


if __name__ == "__main__":
    unittest.main()
