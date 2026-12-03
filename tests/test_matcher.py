import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from matcher import build_proposals, norm_address, norm_name, find_parents

def L(name, address, city, state, zip_, url=""):
    return {"name": name, "address": address, "city": city, "state": state, "zip": zip_,
            "care_offerings": ["Assisted Living", "Memory Care"], "url": url}

def A(id_, name, address, city, state, zip_, parent="P1", rev=0, ar=0, status="Active", **kw):
    d = {"id": id_, "name": name, "address": address, "city": city, "state": state, "zip": zip_,
         "parent_id": parent, "status": status, "note": "", "duplicate_of_account": None,
         "chow_current_account": None, "lifetime_revenue": rev, "outstanding_ar": ar}
    d.update(kw); return d

LOCS = [
    L("Bellhaven Senior Living of Montclair", "100 Valley Road", "Montclair", "NJ", "07042"),
    L("Bellhaven Princeton", "22 Nassau Street, Suite 5", "Princeton", "NJ", "08542"),
    L("Bellhaven Cherry Hill", "500 Kings Hwy N", "Cherry Hill", "NJ", "08034"),
    L("Bellhaven Red Bank", "75 Broad Street", "Red Bank", "NJ", "07701"),
    L("Bellhaven Morristown", "9 Speedwell Ave", "Morristown", "NJ", "07960"),
    L("Bellhaven Hoboken", "1 Hudson Pl", "Hoboken", "NJ", "07030"),
    L("Bellhaven Paramus", "300 Forest Avenue", "Paramus", "NJ", "07652"),
    L("Bellhaven Edison", "45 Oak Tree Road", "Edison", "NJ", "08820"),
]
ACCS = [
    A("P1", "Bellhaven Senior Living Corporate", "", "", "", "", parent=None, rev=1e6),
    A("P2", "Bellhaven Senior Living (dup)", "", "", "", "", parent=None, status="Inactive"),
    A("OTH", "Evergreen Holdings Corporate", "", "", "", "", parent=None),
    A("a1", "Bellhaven Montclair", "100 Valley Rd.", "Montclair", "NJ", "07042"),          # confident
    A("a2", "Brightview Princeton", "22 Nassau St", "Princetn", "NJ", "08540"),              # field_fix
    A("a3", "Cherry Hill Senior Living", "500 Kings Highway North", "Cherry Hill", "NJ", "08034",
      parent="OTH", rev=50000, ar=1200),                                                    # CHOW new
    A("a4", "Red Bank Senior Living", "75 Broad St", "Red Bank", "NJ", "07701",
      parent="OTH", rev=0, ar=0),                                                           # reparent direct
    A("a5", "Bellhaven Morristown", "9 Speedwell Avenue", "Morristown", "NJ", "07960", rev=90000),
    A("a6", "Morristown Bellhaven", "9 Speedwell Ave.", "Morristown", "NJ", "07960", status="Inactive"),
    A("a7", "Bellhaven Trenton", "1 State St", "Trenton", "NJ", "08608"),                   # stale
    A("a8", "Paramus Gardens", "310 Forest Ave", "Paramus", "NJ", "07652"),                  # ambiguous
]
# Edison and Hoboken have no CRM match -> new_account

class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.props = build_proposals(LOCS, ACCS)
        cls.by_loc = {}
        for p in cls.props:
            cls.by_loc.setdefault((p["kind"], p["account_id"]), p)

    def kinds(self, k): return [p for p in self.props if p["kind"] == k]

    def test_normalizers(self):
        self.assertEqual(norm_address("22 Nassau Street, Suite 5"), norm_address("22 nassau st."))
        self.assertEqual(norm_name("Bellhaven Senior Living of Montclair"), "montclair")

    def test_parent(self):
        pid, ids, _ = find_parents(ACCS)
        self.assertEqual(pid, "P1"); self.assertNotIn("OTH", ids)

    def test_shape(self):
        for p in self.props:
            self.assertTrue({"kind", "location_key", "account_id", "confidence", "summary",
                             "evidence", "payload"} <= p.keys())
            self.assertTrue(0 <= p["confidence"] <= 1)

    def test_confident(self):
        p = [p for p in self.kinds("confident_match") if p["account_id"] == "a1"][0]
        self.assertEqual(p["payload"], [])

    def test_field_fix(self):
        p = [p for p in self.kinds("field_fix") if p["account_id"] == "a2"][0]
        f = p["payload"][0]["fields"]
        self.assertEqual(f["zip"], "08542"); self.assertEqual(f["city"], "Princeton")
        self.assertIn("note", f)

    def test_chow_new_account(self):
        p = [p for p in self.kinds("reparent") if p["account_id"] == "a3"][0]
        create, upd = p["payload"]
        self.assertEqual(create["op"], "create"); self.assertEqual(create["fields"]["parent_id"], "P1")
        self.assertEqual(upd["fields"]["chow_current_account"], "$ref:new1")
        self.assertNotIn("parent_id", upd["fields"])

    def test_reparent_direct(self):
        p = [p for p in self.kinds("reparent") if p["account_id"] == "a4"][0]
        self.assertEqual(len(p["payload"]), 1)
        self.assertEqual(p["payload"][0]["fields"]["parent_id"], "P1")

    def test_duplicate(self):
        p = self.kinds("duplicate")[0]
        self.assertEqual(p["account_id"], "a5")
        f = p["payload"][0]["fields"]
        self.assertEqual(p["payload"][0]["account_id"], "a6")
        self.assertEqual(f["duplicate_of_account"], "a5"); self.assertEqual(f["status"], "Inactive")

    def test_new_accounts(self):
        names = {p["payload"][0]["fields"]["name"] for p in self.kinds("new_account")}
        # Paramus is ambiguous: new account proposed alongside a Needs Review flag on a8
        self.assertEqual(names, {"Bellhaven Hoboken", "Bellhaven Edison", "Bellhaven Paramus"})

    def test_stale(self):
        ids = {p["account_id"] for p in self.kinds("stale")}
        self.assertEqual(ids, {"a7"})
        self.assertNotIn("parent_id", self.kinds("stale")[0]["payload"][0]["fields"])

    def test_ambiguous(self):
        ids = {p["account_id"] for p in self.kinds("needs_review")}
        self.assertIn("a8", ids)
        self.assertEqual(self.kinds("needs_review")[0]["payload"][0]["fields"]["status"], "Needs Review")
        # multiple parent candidates: decoy flagged with a storable (non-empty) payload
        pc = self.kinds("parent_conflict")
        self.assertEqual({p["account_id"] for p in pc}, {"P2"})
        self.assertTrue(pc[0]["payload"])

if __name__ == "__main__":
    unittest.main()
