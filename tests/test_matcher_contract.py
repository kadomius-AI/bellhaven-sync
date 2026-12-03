"""Contract tests for matcher: old_values evidence, stable duplicate keys, note field, care aliases."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import matcher  # noqa: E402
from matcher import build_proposals, diffs, duplicate_key, new_fields  # noqa: E402


def A(id_, name, street, rev=0, parent="P1", **kw):
    d = {"id": id_, "name": name, "street": street, "city": "Montclair", "state": "NJ", "zip": "07042",
         "parent_id": parent, "status": "Active", "note": "old note", "lifetime_revenue": rev}
    d.update(kw)
    return d


PARENT = {"id": "P1", "name": "Bellhaven Corporate", "parent_id": None, "status": "Active"}
LOC = {"name": "Bellhaven Montclair", "address": "100 Valley Road", "city": "Montclair", "state": "NJ",
       "zip": "07042"}


def kinds(props, k):
    return [p for p in props if p["kind"] == k]


def test_every_update_records_old_values():
    accs = [PARENT, A("a1", "Bellhaven Montclair", "100 Valley Rd", city="Montclare"),
            A("a9", "Bellhaven Trenton", "1 State St", zip="08608")]
    props = build_proposals([LOC], accs)
    assert kinds(props, "field_fix") and kinds(props, "stale")
    for p in props:
        for act in p["payload"]:
            if act["op"] == "update":
                old = p["evidence"]["old_values"][str(act["account_id"])]
                acc = next(a for a in accs if a["id"] == act["account_id"])
                assert old == {f: acc.get(f) for f in act["fields"]}
    fix = kinds(props, "field_fix")[0]
    assert fix["evidence"]["old_values"]["a1"]["city"] == "Montclare"
    assert fix["evidence"]["old_values"]["a1"]["note"] == "old note"


def test_duplicate_key_is_member_based_and_survivor_independent():
    def run(rev1, rev2):
        accs = [PARENT, A("a1", "Bellhaven Montclair", "100 Valley Rd", rev=rev1),
                A("a2", "Montclair Bellhaven", "100 Valley Road", rev=rev2)]
        (dup,) = kinds(build_proposals([LOC], accs), "duplicate")
        return dup
    d1, d2 = run(100, 0), run(0, 100)
    assert d1["account_id"] != d2["account_id"]  # survivor flips
    assert d1["location_key"] == d2["location_key"] == duplicate_key(["a2", "a1"]) == "dup:a1,a2"


def test_note_field_name_comes_from_crm_write_field(monkeypatch):
    monkeypatch.setattr(matcher, "NOTE", "description")
    accs = [PARENT, A("a1", "Bellhaven Montclair", "100 Valley Rd", city="Montclare")]
    (fix,) = kinds(build_proposals([LOC], accs), "field_fix")
    fields = fix["payload"][0]["fields"]
    assert "description" in fields and "note" not in fields


def test_care_under_alias_key_is_used_for_diffs_and_create():
    # Bug fix: a location using an alias key (care_types) used to yield website=None in diffs
    # and no care_offerings on create, because those paths read only "care_offerings".
    loc = {**LOC, "care_types": ["Assisted Living", "Memory Care"]}
    acc = A("a1", "Bellhaven Montclair", "100 Valley Rd", care_offerings="Assisted Living")
    assert diffs(loc, acc)["care_offerings"]["website"] == "Assisted Living, Memory Care"
    assert new_fields(loc, "P1", "n")["care_offerings"] == "Assisted Living, Memory Care"
