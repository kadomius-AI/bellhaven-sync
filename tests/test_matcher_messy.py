"""Property-style tests for normalizers + table-driven tricky pairs for the matcher.
Seeded random generation (no extra dependency): every run checks the same cases."""
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from matcher import (MATCH_T, build_proposals, norm_address, norm_care, norm_city, norm_name,
                     norm_state, norm_zip, score_pair)

RNG = random.Random(20261203)
STREETS = ["Valley", "Main", "Oak Tree", "Kings", "Nassau", "Speedwell", "Forest", "Broad"]
SUFFIX = [("Road", "Rd"), ("Street", "St."), ("Avenue", "Ave"), ("Highway", "Hwy"),
          ("Boulevard", "Blvd."), ("Drive", "Dr"), ("Parkway", "Pkwy")]
DIRS = [("North", "N."), ("South", "S"), ("East", "E."), ("West", "W"), ("", "")]
UNITS = ["", ", Suite 200", " Ste. 4B", " #12", " Unit C", ", Apt 3", " Bldg 2"]


def _variant_pair():
    num = str(RNG.randint(1, 9999))
    street = RNG.choice(STREETS)
    long_s, short_s = RNG.choice(SUFFIX)
    long_d, short_d = RNG.choice(DIRS)
    a = " ".join(x for x in [num, long_d, street, long_s] if x) + RNG.choice(UNITS)
    b = " ".join(x for x in [num, short_d, street, short_s] if x) + RNG.choice(UNITS)
    if RNG.random() < 0.5:
        b = b.upper()
    return a, "  " + b + " ,  "


# ------------------------------------------------------------ properties
@pytest.mark.parametrize("seed", range(200))
def test_address_variants_normalize_equal(seed):
    a, b = _variant_pair()
    assert norm_address(a) == norm_address(b), (a, b)


@pytest.mark.parametrize("s", ["", None, "100 Valley Rd", "22 Nassau St, Suite 5", "#5 Main",
                               "1st Ave", "First Avenue", "O'Neil Ln", "500 Kings Hwy N # 12"])
def test_address_idempotent(s):
    once = norm_address(s)
    assert norm_address(once) == once
    assert once == once.lower() and "  " not in once


def test_address_keeps_street_number_and_never_strips_leading_token():
    for _ in range(200):
        n = RNG.randint(1, 99999)
        assert norm_address(f"{n} Main Street Suite {n + 1}").split()[0] == str(n)
    assert norm_address("Unit 5 Main St")  # leading 'unit' is not treated as a designator


@pytest.mark.parametrize("a,b", [("First Avenue", "1st Ave"), ("Second St", "2nd Street"),
                                 ("10 Route 9", "10 Rte. 9"), ("5 Mount Pleasant Rd", "5 Mt Pleasant Road"),
                                 ("12 Saint Marks Pl", "12 St. Marks Place")])
def test_address_ordinals_and_abbreviations(a, b):
    assert norm_address(a) == norm_address(b)


def test_zip_properties():
    for _ in range(300):
        z = f"{RNG.randint(0, 99999):05d}"
        plus4 = f"{z}-{RNG.randint(0, 9999):04d}"
        assert norm_zip(z) == norm_zip(plus4) == norm_zip(f" {plus4} ") == z
        assert norm_zip(norm_zip(plus4)) == z
    assert norm_zip("") == norm_zip(None) == norm_zip("n/a") == ""


@pytest.mark.parametrize("raw,want", [("NJ", "NJ"), (" nj ", "NJ"), ("N.J.", "NJ"), ("New Jersey", "NJ"),
                                      ("new  york", "NY"), ("oh\n", "OH")])
def test_state(raw, want):
    assert norm_state(raw) == want


def test_city():
    assert norm_city(" St. Louis ") == norm_city("Saint Louis")
    assert norm_city("Mount Laurel") == norm_city("Mt. Laurel")


@pytest.mark.parametrize("a,b", [
    ("The Gardens at Edison", "Gardens of Edison"),
    ("Smith & Wesson House", "Smith and Wesson House"),
    ("O'Brien Manor", "OBrien Manor"),
    ("O’Brien Manor", "O'Brien Manor"),
    ("Bellhaven Senior Living of Montclair", "Brightview Montclair"),
    ("  BELLHAVEN montclair ", "Montclair Senior Living"),
])
def test_name_equivalences(a, b):
    assert norm_name(a) == norm_name(b)


def test_name_idempotent_and_case_insensitive():
    for n in ["The Willows & Pines", "Bellhaven O'Hara Court", "Brightview Senior Living at Red Bank"]:
        assert norm_name(norm_name(n)) == norm_name(n) == norm_name(n.upper())


def test_care():
    assert norm_care(["Memory Support", "Assisted Living"]) == norm_care("assisted living; memory support")
    assert norm_care("Short-Term Rehabilitation & Nursing") == ("short term rehabilitation and nursing",)
    assert norm_care(None) == ()


# ------------------------------------------------------------ tricky pairs
def L(name, address, city="Montclair", state="NJ", zip_="07042", **kw):
    return {"name": name, "address": address, "city": city, "state": state, "zip": zip_, "url": "", **kw}


def A(name, address, city="Montclair", state="NJ", zip_="07042", **kw):
    return {"id": "x", "name": name, "street": address, "city": city, "state": state, "zip": zip_,
            "parent_id": "P1", "status": "Active", **kw}


MATCH, NO = True, False
PAIRS = [
    ("suite + abbrev", L("Bellhaven Montclair", "100 Valley Road, Suite 5"),
     A("Bellhaven Montclair", "100 Valley Rd."), MATCH),
    ("hash unit", L("Bellhaven Montclair", "100 Valley Rd #12"), A("Bellhaven Montclair", "100 Valley Road"), MATCH),
    ("ordinal", L("Bellhaven Newark", "20 First Avenue"), A("Bellhaven Newark", "20 1st Ave"), MATCH),
    ("directional", L("Bellhaven Cherry Hill", "500 Kings Highway North"),
     A("Bellhaven Cherry Hill", "500 N Kings Hwy"), MATCH),
    ("zip+4 + state case", L("Bellhaven Montclair", "100 Valley Rd", zip_="07042-1234"),
     A("Bellhaven Montclair", "100 Valley Rd", state=" nj "), MATCH),
    ("rebrand", L("Bellhaven Princeton", "22 Nassau St"), A("Brightview Princeton", "22 Nassau Street"), MATCH),
    ("The / & / apostrophe", L("The O'Hara & Smith House", "1 Elm St"),
     A("OHara and Smith House", "1 Elm Street"), MATCH),
    ("zip typo same street+city", L("Bellhaven Princeton", "22 Nassau St", zip_="08542"),
     A("Bellhaven Princeton", "22 Nassau St", zip_="08540"), MATCH),
    ("same street, other city, zip typo", L("Bellhaven Westfield", "12 Elm St", city="Westfield", zip_="07090"),
     A("Bellhaven Westfield", "12 Elm St", city="Cranford", zip_="07091"), MATCH),
    ("different street number", L("Bellhaven Paramus", "300 Forest Ave", zip_="07652"),
     A("Paramus Gardens", "310 Forest Ave", zip_="07652"), NO),
    ("same street name, different town", L("Bellhaven Summit", "10 Main St", city="Summit", zip_="07901"),
     A("Bellhaven Trenton", "10 Main St", city="Trenton", zip_="08608"), NO),
    ("campus sibling, disjoint care", L("Bellhaven Oaks", "1 Campus Dr", care_offerings=["Assisted Living"]),
     A("Bellhaven Pines", "1 Campus Dr", care_offerings="Short-Term Rehabilitation & Nursing"), NO),
    ("campus sibling, no care in CRM", L("Bellhaven Oaks", "1 Campus Dr"), A("Willow Pines", "1 Campus Dr"), NO),
]


@pytest.mark.parametrize("label,loc,acc,should", PAIRS, ids=[p[0] for p in PAIRS])
def test_tricky_pairs(label, loc, acc, should):
    total, sc = score_pair(loc, acc)
    assert (total >= MATCH_T) is should, (label, total, sc)
    assert set(sc["breakdown"]) == {"address", "zip", "name", "phone", "website"} and sc["rule"]


# ------------------------------------------------------------ end-to-end behaviours
PARENTS = [{"id": "P1", "name": "Bellhaven Senior Living Corporate", "parent_id": None, "status": "Active",
            "lifetime_revenue": 1},
           {"id": "S9", "name": "Sunrise Holdings", "parent_id": None, "status": "Active"}]


def _acc(id_, name, street, parent="P1", **kw):
    return {"id": id_, "name": name, "street": street, "city": "Montclair", "state": "NJ", "zip": "07042",
            "parent_id": parent, "status": "Active", "lifetime_revenue": 0, "outstanding_ar": 0, **kw}


def test_campus_two_locations_same_address_each_matched_by_name():
    locs = [L("Bellhaven Oaks", "1 Campus Dr"), L("Bellhaven Pines Memory Care", "1 Campus Drive")]
    accs = PARENTS + [_acc("a1", "Bellhaven Pines", "1 Campus Dr"), _acc("a2", "Bellhaven Oaks", "1 Campus Dr.")]
    props = build_proposals(locs, accs)
    assert not [p for p in props if p["kind"] == "duplicate"]
    got = {p["location_key"].split("|")[0]: p["account_id"] for p in props
           if p["kind"] in ("confident_match", "field_fix")}
    assert got == {"bellhaven oaks": "a2", "bellhaven pines": "a1"}


def test_campus_sibling_not_merged_as_duplicate():
    locs = [L("Bellhaven Oaks", "1 Campus Dr", care_offerings=["Assisted Living"])]
    accs = PARENTS + [_acc("a1", "Bellhaven Oaks", "1 Campus Dr"),
                      _acc("a2", "Bellhaven Pines", "1 Campus Dr", care_type="Short-Term Rehabilitation & Nursing")]
    props = build_proposals(locs, accs)
    assert not [p for p in props if p["kind"] == "duplicate"]


def test_reparent_reasoning_names_both_parents():
    accs = PARENTS + [_acc("a1", "Montclair Senior Living", "100 Valley Rd", parent="S9")]
    [p] = [p for p in build_proposals([L("Bellhaven Montclair", "100 Valley Road")], accs) if p["kind"] == "reparent"]
    reasons = p["evidence"]["reasons"]
    assert reasons[0] == "parent_id S9 = 'Sunrise Holdings', expected P1 = 'Bellhaven Senior Living Corporate'"
    assert "street number 100 matches" in reasons and "zip 07042 matches" in reasons
    assert p["evidence"]["reasoning"] == "; ".join(reasons)
    assert p["evidence"]["scores"]["breakdown"]["zip"] == 0.2


def test_rebrand_signal_in_reasons():
    accs = PARENTS + [_acc("a1", "Brightview Montclair", "100 Valley Rd")]
    [p] = [p for p in build_proposals([L("Bellhaven Montclair", "100 Valley Rd")], accs) if p["account_id"] == "a1"]
    assert any("only by brand token" in r and "'brightview'" in r for r in p["evidence"]["reasons"])


def test_care_fix_proposed_only_when_crm_has_care_field():
    loc = L("Bellhaven Montclair", "100 Valley Rd", care_offerings=["Assisted Living", "Memory Support"])
    with_field = PARENTS + [_acc("a1", "Bellhaven Montclair", "100 Valley Rd", care_type="Assisted Living")]
    [p] = [p for p in build_proposals([loc], with_field) if p["account_id"] == "a1"]
    assert p["kind"] == "field_fix"
    assert p["payload"][0]["fields"]["care_type"] == "Assisted Living, Memory Support"
    without = PARENTS + [_acc("a1", "Bellhaven Montclair", "100 Valley Rd")]
    [p] = [p for p in build_proposals([loc], without) if p["account_id"] == "a1"]
    assert p["kind"] == "confident_match"
    assert any("care offerings" in r for r in p["evidence"]["reasons"])
    same = PARENTS + [_acc("a1", "Bellhaven Montclair", "100 Valley Rd",
                           care_offerings=["memory support", "assisted living"])]
    assert [p["kind"] for p in build_proposals([loc], same) if p["account_id"] == "a1"] == ["confident_match"]


def test_output_deterministic_under_input_shuffle():
    locs = [L(f"Bellhaven Town{i}", f"{i} Main St", zip_=f"0{7000 + i}") for i in range(1, 9)]
    accs = PARENTS + [_acc(f"a{i}", f"Bellhaven Town{i}", f"{i} Main Street", zip=f"0{7000 + i}")
                      for i in range(1, 7)] + [_acc("old", "Bellhaven Gone", "99 Nowhere Rd")]
    base = build_proposals(locs, accs)
    for seed in range(5):
        r = random.Random(seed)
        l2, a2 = locs[:], accs[:]
        r.shuffle(l2)
        r.shuffle(a2)
        assert build_proposals(l2, a2) == base
