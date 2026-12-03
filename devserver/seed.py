"""Seed data: website locations and a deliberately messy CRM.

Each CRM account carries a `_case` key (stripped from API responses) documenting
which reconciliation case it exercises.
"""
CORP = "ACC-1000"
DECOY = "ACC-1001"
EVERGREEN = "ACC-1002"   # previous operator (wrong parent)
SUNRISE = "ACC-1003"     # unrelated operator

# slug, name, street, city, state, zip, phone, admin, care offerings
# The three fixture slugs are served verbatim from tests/fixtures.
LOCATIONS = [
    ("bellhaven-of-maplewood", "Bellhaven of Maplewood", "210 Orchard Lane", "Maplewood", "OH", "44280",
     "(614) 250-9447", "Nadia Duval", ["Assisted Living"]),
    ("bellhaven-shores-of-erie", "Bellhaven Shores of Erie", "4930 W Lake Rd", "Erie", "PA", "16505",
     "(614) 792-9343", "Angela Quinn", ["Assisted Living", "Memory Support"]),
    ("amberly-manor", "Amberly Manor", "4390 Darrow Rd", "Hudson", "OH", "44236",
     "(330) 228-4392", "Tom Trent", ["Assisted Living"]),
    ("bellhaven-of-chesterton", "Bellhaven of Chesterton", "700 Indian Boundary Rd", "Chesterton", "IN", "46304",
     "(219) 926-1100", "Rosa Kim", ["Short-Term Rehabilitation & Nursing"]),
    ("bellhaven-of-dublin", "Bellhaven of Dublin", "6470 Post Rd", "Dublin", "OH", "43016",
     "(614) 889-3000", "Evan Shaw", ["Assisted Living", "Memory Support"]),
    ("bellhaven-of-westerville", "Bellhaven of Westerville", "1060 Eastwind Dr", "Westerville", "OH", "43081",
     "(614) 882-5100", "Dana Ruiz", ["Assisted Living"]),
    ("bellhaven-of-granville", "Bellhaven of Granville", "1500 Newark Granville Rd", "Granville", "OH", "43023",
     "(740) 587-2200", "Paul Ng", ["Memory Support"]),
    ("bellhaven-of-kent", "Bellhaven of Kent", "1290 Fairchild Ave", "Kent", "OH", "44240",
     "(330) 678-4912", "Lena Ortiz", ["Assisted Living"]),
    ("bellhaven-of-medina", "Bellhaven of Medina", "555 Lafayette Rd", "Medina", "OH", "44256",
     "(330) 725-1700", "Owen Pratt", ["Assisted Living", "Short-Term Rehabilitation & Nursing"]),
    ("bellhaven-of-stow", "Bellhaven of Stow", "4291 Allen Rd", "Stow", "OH", "44224",
     "(330) 686-0101", "Ivy Brooks", ["Memory Support"]),
    ("bellhaven-of-akron", "Bellhaven of Akron", "100 W Market St", "Akron", "OH", "44303",
     "(330) 762-0300", "Sam Cole", ["Assisted Living"]),
    ("bellhaven-of-canton", "Bellhaven of Canton", "2300 Whipple Ave NW", "Canton", "OH", "44708",
     "(330) 477-8800", "Mia Park", ["Assisted Living"]),
    ("bellhaven-of-mentor", "Bellhaven of Mentor", "8200 Mentor Ave", "Mentor", "OH", "44060",
     "(440) 255-6000", "Luis Vega", ["Short-Term Rehabilitation & Nursing"]),
    ("bellhaven-of-zanesville", "Bellhaven of Zanesville", "3100 Maple Ave", "Zanesville", "OH", "43701",
     "(740) 452-3100", "Kara Long", ["Assisted Living"]),
]


def _a(id_, name, street="", city="", state="", zip_="", parent=CORP, rev=0, ar=0, status="Active",
       phone="", case="", **extra):
    return {"id": id_, "name": name, "street": street, "city": city, "state": state, "zip": zip_,
            "phone": phone, "parent_id": parent, "status": status, "lifetime_revenue": rev,
            "outstanding_ar": ar, "chow_current_account": None, "duplicate_of_account": None,
            "website": "", "note": "", "_case": case, **extra}


ACCOUNTS = [
    # --- parents
    _a(CORP, "Bellhaven Senior Living", "400 Bellhaven Way", "Columbus", "OH", "43215", parent=None,
       rev=12_500_000, case="primary parent"),
    _a(DECOY, "Bellhaven Senior Living Holdings LLC", parent=None, case="decoy parent (no children)"),
    _a(EVERGREEN, "Evergreen Health Partners", "1 Evergreen Plz", "Cleveland", "OH", "44114", parent=None,
       rev=3_000_000, case="previous operator parent"),
    _a(SUNRISE, "Sunrise Care Group", "9 Sunrise Blvd", "Toledo", "OH", "43604", parent=None,
       case="unrelated operator parent"),
    # --- exact matches (messy formatting that should still normalize equal)
    _a("ACC-2001", "Bellhaven of Maplewood", "210 Orchard Ln.", "Maplewood", "OH", "44280-0001",
       rev=410_000, ar=1200, phone="614.250.9447", case="match (abbrev/zip+4)"),
    _a("ACC-2002", "Bellhaven of Medina", "555 Lafayette Road", "Medina", "OH", "44256", rev=380_000,
       case="match"),
    _a("ACC-2003", "BELLHAVEN OF STOW", "4291 Allen Rd, Suite 2", "stow", "OH", "44224", rev=90_000,
       case="match (case/suite) - city case only"),
    _a("ACC-2004", "Bellhaven of Canton", "2300 Whipple Ave NW", "Canton", "OH", "44708", rev=250_000,
       case="match"),
    # --- rename / field fixes
    _a("ACC-2010", "Lakeview Shores of Erie", "4930 West Lake Road", "Erie", "PA", "16505", rev=520_000,
       ar=3000, case="rename (old brand name)"),
    _a("ACC-2011", "Bellhaven of Granville", "1450 Newark Granville Rd", "Granville", "OH", "43023",
       rev=60_000, case="address changed (street number)"),
    _a("ACC-2012", "Bellhaven of Kent", "1290 Fairchild Ave", "Kent", "OH", "44420", rev=75_000,
       phone="(330) 678-4912", case="zip typo"),
    # --- wrong parent, CHOW branch 1: revenue>0 AND AR>0 -> keep old, create new
    _a("ACC-2020", "Amberly Manor", "4390 Darrow Rd", "Hudson", "OH", "44236", parent=EVERGREEN,
       rev=880_000, ar=14_250.50, case="wrong parent, CHOW create-new (rev>0, AR>0)"),
    # --- wrong parent, CHOW branch 2: revenue>0, AR=0 -> re-parent in place
    _a("ACC-2021", "Evergreen of Chesterton", "700 Indian Boundary Road", "Chesterton", "IN", "46304",
       parent=EVERGREEN, rev=300_000, ar=0, case="wrong parent + rename, re-parent in place (AR=0)"),
    # --- wrong parent, CHOW branch 2b: revenue=0, AR>0 -> re-parent in place
    _a("ACC-2022", "Bellhaven of Mentor", "8200 Mentor Ave", "Mentor", "OH", "44060", parent=SUNRISE,
       rev=0, ar=500, case="wrong parent, re-parent in place (rev=0)"),
    # --- duplicates
    _a("ACC-2030", "Bellhaven of Dublin", "6470 Post Rd", "Dublin", "OH", "43016", rev=640_000, ar=900,
       case="duplicate survivor"),
    _a("ACC-2031", "Bellhaven Dublin", "6470 Post Road", "Dublin", "OH", "43016", rev=0,
       case="duplicate loser"),
    _a("ACC-2032", "Bellhaven of Akron", "100 W Market St", "Akron", "OH", "44303", rev=0,
       parent=SUNRISE, case="duplicate loser (wrong parent, no revenue)"),
    _a("ACC-2033", "Bellhaven - Akron", "100 West Market Street", "Akron", "OH", "44303", rev=210_000,
       case="duplicate survivor"),
    # --- stale (under Bellhaven, not on website)
    _a("ACC-2040", "Bellhaven of Ashland", "12 Center St", "Ashland", "OH", "44805", rev=150_000, ar=2_000,
       case="stale with revenue/AR -> Needs Review"),
    _a("ACC-2041", "Bellhaven of Lima", "77 Elm St", "Lima", "OH", "45801", case="stale, no money"),
    _a("ACC-2042", "Bellhaven of Sandusky", "5 Bay Rd", "Sandusky", "OH", "44870", status="Inactive",
       case="already inactive - not re-flagged"),
    # --- weak candidate for new location (needs_review + new_account)
    _a("ACC-2050", "Zanesville Care Center", "3300 Maple Ave", "Zanesville", "OH", "43701",
       parent=SUNRISE, rev=40_000, case="weak candidate for Zanesville"),
    # --- already CHOW-retired from an earlier run: must be ignored by matcher
    _a("ACC-2060", "Canton Assisted Living (old)", "2300 Whipple Ave NW", "Canton", "OH", "44708",
       parent=EVERGREEN, rev=90_000, ar=100, chow_current_account="ACC-2004",
       case="previously CHOW-retired, ignore"),
    # --- unrelated accounts (other operators), must be left alone
    _a("ACC-3001", "Sunrise of Toledo", "9 Sunrise Blvd", "Toledo", "OH", "43604", parent=SUNRISE,
       rev=500_000, case="unrelated"),
    _a("ACC-3002", "Sunrise of Findlay", "1 Main St", "Findlay", "OH", "45840", parent=SUNRISE,
       case="unrelated"),
    _a("ACC-3003", "Evergreen of Parma", "6800 Ridge Rd", "Parma", "OH", "44129", parent=EVERGREEN,
       rev=700_000, ar=5_000, case="unrelated"),
    _a("ACC-3004", "Evergreen of Lorain", "300 Broadway", "Lorain", "OH", "44052", parent=EVERGREEN,
       case="unrelated"),
    _a("ACC-3005", "Maple Grove Home Health", "15 Oak St", "Westerville", "OH", "43081", parent=None,
       case="unrelated standalone"),
]
# New location with no CRM account: bellhaven-of-westerville.

# Expected outcome per website slug (for scripts/verify_crm.py).
EXPECTED = {
    "bellhaven-of-maplewood": {"case": "match", "account": "ACC-2001"},
    "bellhaven-shores-of-erie": {"case": "rename", "account": "ACC-2010"},
    "amberly-manor": {"case": "chow_new", "old": "ACC-2020"},
    "bellhaven-of-chesterton": {"case": "reparent", "account": "ACC-2021"},
    "bellhaven-of-dublin": {"case": "duplicate", "account": "ACC-2030", "dupes": ["ACC-2031"]},
    "bellhaven-of-westerville": {"case": "new"},
    "bellhaven-of-granville": {"case": "field_fix", "account": "ACC-2011"},
    "bellhaven-of-kent": {"case": "field_fix", "account": "ACC-2012"},
    "bellhaven-of-medina": {"case": "match", "account": "ACC-2002"},
    "bellhaven-of-stow": {"case": "match", "account": "ACC-2003"},
    "bellhaven-of-akron": {"case": "duplicate", "account": "ACC-2033", "dupes": ["ACC-2032"]},
    "bellhaven-of-canton": {"case": "match", "account": "ACC-2004"},
    "bellhaven-of-mentor": {"case": "reparent", "account": "ACC-2022"},
    "bellhaven-of-zanesville": {"case": "new_weak", "candidate": "ACC-2050"},
}
STALE = ["ACC-2040", "ACC-2041"]
