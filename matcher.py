"""Match Bellhaven website locations to CRM accounts and build reviewable proposals.

Entry point: ``build_proposals(locations, accounts) -> list[Proposal]``. Nothing here
writes to the CRM; every change is a proposal a human approves in the review app.

Pipeline
--------
1. Drop accounts without an id and CHOW-retired accounts (``chow_current_account`` set).
2. ``find_parents`` picks the primary Bellhaven parent; other parent-like candidates
   become ``parent_conflict``. No parent at all -> ``NoParentError`` (propose nothing).
3. ``score_pair`` scores every (location, account) pair in [0, 1] (weighted signals plus
   explicit floors/caps, all recorded in ``scores['rule']`` so the number is auditable).
4. One-to-one greedy assignment, best pair first; an assigned account is consumed.
   Extra strong accounts whose own best location is the same one join a duplicate group.
5. Each location / unclaimed account is classified by the table below.

Decision table
--------------
==================  ======================================================  ==========================
kind                when                                                    payload
==================  ======================================================  ==========================
parent_conflict     extra Bellhaven parent candidate (not already flagged)  update -> Needs Review
duplicate           >= 2 accounts score >= MATCH_T for one location         update losers -> Inactive,
                                                                            duplicate_of_account
reparent            matched account's parent_id is not the Bellhaven        revenue>0 and AR>0 (CHOW):
                    parent                                                  create new + link old;
                                                                            else update parent in place
field_fix           matched, correct parent, website fields differ          update differing fields
confident_match     matched, correct parent, no diffs, not a duplicate      [] (info only)
new_account         no free account scores >= MATCH_T                       create under parent
needs_review        alongside new_account, best free candidate scores in    update -> Needs Review
                    [AMBIG_LO, MATCH_T)
stale               active account under a Bellhaven parent, unclaimed by   revenue/AR: Needs Review,
                    any location                                            else Inactive
==================  ======================================================  ==========================

Output contract (consumed by app.server.normalize and the pipeline; keep stable)
--------------------------------------------------------------------------------
Each proposal is a plain dict: kind, location_key, account_id, confidence, summary,
evidence, payload. Evidence: website (dict), crm (dict, or list for duplicate), scores
(raw signals + weighted ``breakdown`` + ``rule``), diffs (field -> {crm, website}),
reasons (list[str], one concrete signal each), reasoning (reasons joined by "; ") and
old_values ({account_id: {field: current CRM value}} for every field an update writes, for
the executor's stale-approval check). Duplicate proposals use location_key
"dup:<sorted member ids>" so a decided group is stable even if the survivor changes.
Payload is always a list of actions ``{op: create|update, ...}``. Proposals are returned
in a deterministic order (kind, location_key, account_id) independent of input order.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from difflib import SequenceMatcher
from typing import Any, Callable, NotRequired, TypedDict

Record = Mapping[str, Any]  # a raw website location or CRM account dict


# ================================================================ output shapes
class Action(TypedDict, total=False):
    op: str  # "create" | "update"
    ref: str  # create only: placeholder other actions can point to as "$ref:<ref>"
    account_id: Any  # update only
    fields: dict[str, Any]


class Evidence(TypedDict, total=False):
    website: Record | None
    crm: Record | list[Record] | None
    parent_account_id: Any
    scores: dict[str, Any]
    diffs: dict[str, dict[str, Any]]
    reasons: list[str]
    reasoning: str
    # kind-specific extras
    candidates: list[str]
    survivor: Any
    best_candidates: list[dict[str, Any]]
    already_assigned: list[dict[str, Any]]
    alternatives: list[dict[str, Any]]
    old_values: dict[str, dict[str, Any]]  # account_id -> {field: CRM value before the update}


class Proposal(TypedDict):
    kind: str
    location_key: str | None
    account_id: Any
    confidence: float
    summary: str
    evidence: Evidence
    payload: list[Action]


class ScoreDetail(TypedDict):
    address: float
    zip_match: bool
    city_match: bool
    name: float
    phone: float
    website: float
    care_overlap: list[str] | None
    street_number_mismatch: bool
    campus_guard: bool
    breakdown: dict[str, float]
    rule: str
    note: NotRequired[str]


Score = tuple[float, ScoreDetail]


class NoParentError(Exception):
    """No Bellhaven parent account could be identified; nothing must be proposed."""


# ================================================================ fuzzy ratio
try:
    from rapidfuzz import fuzz as _fuzz

    def ratio(a: str, b: str) -> float:
        """Token-order-insensitive similarity in [0, 1]."""
        return _fuzz.token_sort_ratio(a or "", b or "") / 100.0
except Exception:  # rapidfuzz is optional; difflib gives comparable token-sort behaviour
    def ratio(a: str, b: str) -> float:
        """Token-order-insensitive similarity in [0, 1]."""
        a = " ".join(sorted((a or "").split()))
        b = " ".join(sorted((b or "").split()))
        return SequenceMatcher(None, a, b).ratio()


# ================================================================ vocabularies
BRAND = "bellhaven"
# Field-name aliases so we tolerate the CRM's exact naming (see docs/API_NOTES.md).
ALIASES = {
    "address": ["address", "street", "billing_street", "address1", "street_address"],
    "city": ["city", "billing_city"],
    "state": ["state", "billing_state", "region"],
    "zip": ["zip", "postal_code", "zip_code", "billing_postal_code", "zipcode"],
    "phone": ["phone", "phone_number"],
    "url": ["url", "website", "web"],
    "care": ["care_offerings", "care_types", "care_type", "services"],
}
# Logical field -> CRM field name used when writing.
CRM_WRITE_FIELD = {"address": "street", "city": "city", "state": "state", "zip": "zip", "note": "note"}
NOTE = CRM_WRITE_FIELD["note"]  # CRM field our explanatory notes are written to

ABBR = {
    "street": "st", "str": "st", "avenue": "ave", "av": "ave", "avn": "ave", "road": "rd",
    "boulevard": "blvd", "blv": "blvd", "drive": "dr", "drv": "dr", "lane": "ln", "court": "ct",
    "place": "pl", "parkway": "pkwy", "pky": "pkwy", "highway": "hwy", "hiway": "hwy",
    "hwy": "hwy", "circle": "cir", "terrace": "ter", "turnpike": "tpke", "route": "rte",
    "rt": "rte", "square": "sq", "expressway": "expy", "freeway": "fwy", "trail": "trl",
    "mount": "mt", "saint": "st", "fort": "ft", "center": "ctr", "centre": "ctr",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
CITY_ABBR_WORDS = ("saint", "mount", "fort")  # only these are abbreviated inside city names
# Secondary-unit designators: the designator and the token after it are dropped.
UNIT_WORDS = {"suite", "ste", "unit", "apt", "apartment", "#", "no", "bldg", "building",
              "fl", "floor", "rm", "room", "dept", "lot", "spc", "space", "trlr"}
ORDINALS = {"first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th",
            "sixth": "6th", "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th",
            "eleventh": "11th", "twelfth": "12th"}
NAME_STOP = {"senior", "living", "of", "the", "at", "by", "and", "community",
             "communities", "assisted", "memory", "care", "residence", "residences",
             "llc", "inc", "a", "formerly", "fka"}
# Tokens of prior brands that the rebrand removed.
REBRAND_TOKENS = {"bellhaven", "bell", "haven", "brightview", "evergreen", "legacy"}
CORPORATE_WORDS = ("corporate", "corp", "holdings", "hq", "headquarters", "group", "inc", "llc")
INACTIVE_STATUSES = ("inactive", "closed", "merged")
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

# ================================================================ thresholds
# Calibrated on the fixture set; changing any of these changes which proposals appear.
MATCH_T = 0.72   # >= this: same community. Above every pure name-or-address coincidence seen.
AMBIG_LO = 0.5   # [AMBIG_LO, MATCH_T): plausible but unproven -> human review, never auto-merge.
AMBIG_HI = 0.65  # campus-guard cap: inside the review band and safely below MATCH_T.
# Address + zip dominate (they are what the website and CRM most reliably share); name is
# noisy because of the rebrand; phone/URL are rare but strong and get floors below instead.
WEIGHTS = {"address": 0.45, "zip": 0.2, "name": 0.25, "phone": 0.05, "website": 0.05}
CAMPUS_NAME_MAX = 0.35   # below this name similarity, same-address records may be sibling facilities
STREET_NUMBER_PENALTY = 0.5  # different house numbers on one street are different buildings
SAME_ADDRESS_MIN = 0.9       # address ratio treated as "same street line" (floors, campus guard)
SAME_ADDRESS_STRICT = 0.95   # stricter bar when the zip does not also agree
RENUMBERED_FLOOR = 0.8       # same name/city/zip, new house number: clearly above MATCH_T

# Fixed confidences for proposals that are not a pair score.
CONF_PARENT_CONFLICT = 0.5
CONF_STALE = 0.7
CONF_NEW_CLEAR = 0.85     # nothing in the CRM resembles the location
CONF_NEW_CONTESTED = 0.6  # a weak or already-taken candidate exists

PARENT_CONFLICT_NOTE = "Possible duplicate/decoy Bellhaven parent"
STALE_NOTE = "Not listed on Bellhaven website during reconciliation"

KIND_ORDER = {k: n for n, k in enumerate(
    ["parent_conflict", "reparent", "duplicate", "field_fix", "needs_review", "new_account",
     "stale", "confident_match"])}


# ================================================================ field access / normalizers
def get(rec: Record, field: str) -> Any:
    """First non-empty value among `field`'s aliases, or ''."""
    for k in ALIASES.get(field, [field]):
        v = rec.get(k)
        if v not in (None, ""):
            return v
    return ""


def field_name(rec: Record, field: str) -> str | None:
    """The key under which `rec` actually stores `field` (first alias present), or None."""
    return next((k for k in ALIASES.get(field, [field]) if k in rec), None)


def norm_zip(z: Any) -> str:
    """First 5 digits: '07052-1234' -> '07052'. Non-zips -> ''."""
    m = re.search(r"\d{5}", str(z or ""))
    return m.group(0) if m else ""


def norm_state(s: Any) -> str:
    """'New Jersey' / 'nj' / 'N.J.' -> 'NJ'."""
    s = re.sub(r"[^a-z ]", "", str(s or "").lower())
    s = " ".join(s.split())
    return STATES.get(s, s.upper())


def norm_city(c: Any) -> str:
    c = re.sub(r"[.,'’]", "", str(c or "").lower())
    return " ".join(ABBR.get(t, t) if t in CITY_ABBR_WORDS else t for t in c.split())


def norm_address(a: Any) -> str:
    """Canonical street line: lower-case, punctuation stripped, USPS-style suffix/directional
    abbreviations, spelled ordinals -> numeric, secondary unit (suite/unit/#/apt...) removed."""
    a = str(a or "").lower().replace("#", " # ")
    a = re.sub(r"['’]", "", a)
    a = re.sub(r"[.,;:()\-/]", " ", a)
    out: list[str] = []
    skip_next = False
    for t in a.split():
        if skip_next:
            skip_next = False
            continue
        if t in UNIT_WORDS and out:  # never treat the leading token as a unit marker
            skip_next = True
            continue
        t = ORDINALS.get(t, t)
        out.append(ABBR.get(t, t))
    return " ".join(out)


def street_number(a: str) -> str:
    m = re.match(r"\s*(\d+)", a or "")
    return m.group(1) if m else ""


def _name_tokens(n: Any) -> list[str]:
    n = str(n or "").lower().replace("&", " and ")
    n = re.sub(r"['’]", "", n)          # O'Brien -> obrien
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    return n.split()


def norm_name(n: Any, strip_brand: bool = True) -> str:
    """Name without generic words; with strip_brand, also without (old) brand tokens."""
    toks = [t for t in _name_tokens(n) if t not in NAME_STOP]
    if strip_brand:
        toks = [t for t in toks if t not in REBRAND_TOKENS]
    return " ".join(toks)


def norm_care(c: Any) -> tuple[str, ...]:
    """Care offerings (list or comma/semicolon string) -> sorted tuple of canonical labels."""
    items = list(c) if isinstance(c, (list, tuple, set)) else re.split(r"[,;|\n]", str(c or ""))
    out = set()
    for it in items:
        t = " ".join(re.sub(r"[^a-z& ]", " ", str(it).lower()).replace("&", " and ").split())
        if t:
            out.add(t)
    return tuple(sorted(out))


def norm_phone(p: Any) -> str:
    """Last 10 digits (drops a +1 country code); '' if fewer than 10 digits."""
    d = re.sub(r"\D", "", str(p or ""))
    return d[-10:] if len(d) >= 10 else ""


def _care_text(c: Any) -> Any:
    """Care offerings as the CRM stores them: a list is joined to 'a, b'."""
    return ", ".join(c) if isinstance(c, (list, tuple)) else c


def location_key(loc: Record) -> str:
    """Stable id for a website location: full (brand-kept) normalized name + zip."""
    return f"{norm_name(loc.get('name'), strip_brand=False)}|{norm_zip(get(loc, 'zip'))}"


def money(v: Any) -> float:
    """'$1,200.00' -> 1200.0; unparseable -> 0.0."""
    try:
        return float(str(v or 0).replace("$", "").replace(",", ""))
    except ValueError:
        return 0.0


def is_active(a: Record) -> bool:
    """Missing status counts as active."""
    return str(a.get("status") or "active").strip().lower() not in INACTIVE_STATUSES


# ================================================================ parent
def _looks_like_parent(a: Record, child_count: Mapping[Any, int], ids: set) -> bool:
    name = (a.get("name") or "").lower()
    if BRAND not in name or a.get("parent_id") in ids or a.get("duplicate_of_account"):
        return False
    corporate = any(w in name for w in CORPORATE_WORDS)
    # A branded account with its own street address and no children is a community.
    return corporate or child_count.get(a.get("id"), 0) > 0 or not get(a, "address")


def find_parents(accounts: list[Record]) -> tuple[Any, set, list[str]]:
    """Return (primary_parent_id, all_parent_ids, notes). Primary = most children, then
    active, then lifetime revenue, then corporate-sounding name."""
    ids = {a.get("id") for a in accounts}
    child_count: dict[Any, int] = {}
    for a in accounts:
        if a.get("parent_id"):
            child_count[a["parent_id"]] = child_count.get(a["parent_id"], 0) + 1
    cands = []
    for a in accounts:
        if not _looks_like_parent(a, child_count, ids):
            continue
        corporate = any(w in (a.get("name") or "").lower() for w in CORPORATE_WORDS)
        rank = (child_count.get(a["id"], 0), is_active(a), money(a.get("lifetime_revenue")), corporate)
        cands.append((rank, a))
    cands.sort(key=lambda x: x[0], reverse=True)
    if not cands:
        return None, set(), ["No Bellhaven parent account found"]
    primary = cands[0][1]
    notes = [f"Primary parent {primary['id']} ({primary.get('name')}) chosen by child count/active/revenue"]
    notes += [f"Decoy/duplicate parent candidate {a['id']} ({a.get('name')}) not used" for _, a in cands[1:]]
    return primary["id"], {a["id"] for _, a in cands}, notes


# ================================================================ scoring
def _strip_scheme(u: str) -> str:
    return re.sub(r"^https?://", "", u)


def _web_eq(loc: Record, acc: Record) -> bool:
    """Same location-specific URL. A shared corporate domain (no path) does not count."""
    lu = (get(loc, "url") or "").lower().rstrip("/")
    au = (get(acc, "url") or "").lower().rstrip("/")
    if not (lu and au):
        return False
    same = re.sub(r"^www\.", "", _strip_scheme(lu)) == re.sub(r"^www\.", "", _strip_scheme(au))
    return same and "/" in _strip_scheme(lu)


def _apply_floors_and_caps(total: float, s: dict[str, Any]) -> tuple[float, str]:
    """Raise `total` where one signal is conclusive on its own; cap it for campus siblings.
    Returns (total, rule) where rule names the last adjustment that set the score."""
    rule = "weighted sum"

    def floor(value: float, why: str) -> None:
        nonlocal total, rule
        if value > total:
            total, rule = value, why

    addr, name, zip_eq = s["addr"], s["name"], s["zip_eq"]
    lz, az = s["lz"], s["az"]
    # A near-identical street line is strong evidence on its own. The floor keeps a name
    # component so that two facilities on one campus are still ranked by name.
    if addr >= SAME_ADDRESS_MIN and zip_eq:
        floor(0.85 + 0.1 * name, "floor: same street address + zip")
    elif addr >= SAME_ADDRESS_STRICT and ((lz[:3] and lz[:3] == az[:3]) or s["city_eq"]):
        floor(0.75 + 0.1 * name, "floor: same street address, zip differs (typo/reassignment)")
    # Same community re-numbered/moved on the same street: identical (brand-normalized) name,
    # same city and zip, only the street number differs -> a match (address field_fix).
    if s["num_mismatch"] and s["ln"] and s["ln"] == s["an"] and s["city_eq"] and zip_eq:
        floor(RENUMBERED_FLOOR, "floor: same name + city + zip, street number changed")
    if s["phone"] or s["web"]:
        floor(0.75 + 0.2 * addr, "floor: identical phone/location URL")
    if s["campus"] and total >= AMBIG_HI:
        total, rule = AMBIG_HI, "cap: same address but different facility name (possible campus sibling)"
    return total, rule


def score_pair(loc: Record, acc: Record) -> Score:
    """Return (total, scores). scores holds the raw signals plus a 'breakdown' of weighted
    contributions and the 'rule' (if any) that set the final score, so the number is auditable."""
    la, aa = norm_address(get(loc, "address")), norm_address(get(acc, "address"))
    lz, az = norm_zip(get(loc, "zip")), norm_zip(get(acc, "zip"))
    addr = ratio(la, aa) if la and aa else 0.0
    ls, as_ = street_number(la), street_number(aa)
    num_mismatch = bool(ls and as_ and ls != as_)
    if num_mismatch:
        addr *= STREET_NUMBER_PENALTY
    zip_eq = bool(lz) and lz == az
    city_eq = bool(get(loc, "city")) and norm_city(get(loc, "city")) == norm_city(get(acc, "city"))
    ln, an = norm_name(loc.get("name")), norm_name(acc.get("name"))
    name = ratio(ln, an) if ln and an else 0.0
    lp = norm_phone(get(loc, "phone"))
    phone = 1.0 if lp and lp == norm_phone(get(acc, "phone")) else 0.0
    web = 1.0 if _web_eq(loc, acc) else 0.0
    lc, ac = set(norm_care(get(loc, "care"))), set(norm_care(get(acc, "care")))
    both_care = bool(lc and ac)
    # Campus guard: same address but clearly different name (and, if known, disjoint care
    # types) -> never above the match threshold; route to human review instead of merging.
    campus = (addr >= SAME_ADDRESS_MIN and bool(ln and an) and name < CAMPUS_NAME_MAX
              and not (phone or web) and not (lc & ac))

    breakdown = {"address": WEIGHTS["address"] * addr, "zip": WEIGHTS["zip"] * zip_eq,
                 "name": WEIGHTS["name"] * name, "phone": WEIGHTS["phone"] * phone,
                 "website": WEIGHTS["website"] * web}
    total, rule = _apply_floors_and_caps(sum(breakdown.values()), {
        "addr": addr, "name": name, "zip_eq": zip_eq, "city_eq": city_eq, "lz": lz, "az": az,
        "ln": ln, "an": an, "num_mismatch": num_mismatch, "phone": phone, "web": web, "campus": campus})
    return round(min(total, 1.0), 3), {
        "address": round(addr, 3), "zip_match": zip_eq, "city_match": city_eq,
        "name": round(name, 3), "phone": phone, "website": web,
        "care_overlap": sorted(lc & ac) if both_care else None,
        "street_number_mismatch": num_mismatch, "campus_guard": campus,
        "breakdown": {k: round(v, 3) for k, v in breakdown.items()}, "rule": rule}


# ================================================================ explanation / diffs
def rebrand_only(loc_name: Any, acc_name: Any) -> list[str] | None:
    """If the names differ only by brand tokens, return the brand tokens that differ."""
    a, b = norm_name(loc_name, False).split(), norm_name(acc_name, False).split()
    if a == b or not norm_name(loc_name) or norm_name(loc_name) != norm_name(acc_name):
        return None
    return sorted((set(a) ^ set(b)) & REBRAND_TOKENS) or None


def _explain_address(loc: Record, acc: Record, sc: ScoreDetail) -> list[str]:
    out = []
    la, aa = get(loc, "address"), get(acc, "address")
    ln_, an_ = street_number(norm_address(la)), street_number(norm_address(aa))
    if ln_ and ln_ == an_:
        out.append(f"street number {ln_} matches")
    elif sc["street_number_mismatch"]:
        out.append(f"street number differs ({an_} in CRM vs {ln_} on website)")
    if la and aa:
        if norm_address(la) == norm_address(aa):
            verbatim = str(la).strip().lower() == str(aa).strip().lower()
            out.append("street line identical after normalization" + ("" if verbatim else f" ('{aa}' ~ '{la}')"))
        else:
            out.append(f"street similarity {sc['address']:.2f} ('{aa}' vs '{la}')")
    lz, az = norm_zip(get(loc, "zip")), norm_zip(get(acc, "zip"))
    if sc["zip_match"]:
        out.append(f"zip {lz} matches")
    elif lz and az:
        out.append(f"zip differs ({az} in CRM vs {lz} on website)"
                   + (", same 3-digit prefix" if lz[:3] == az[:3] else ""))
    if sc["city_match"]:
        out.append(f"city '{get(loc, 'city')}' matches")
    elif get(loc, "city") and get(acc, "city"):
        out.append(f"city differs ('{get(acc, 'city')}' vs '{get(loc, 'city')}')")
    return out


def _explain_name(loc: Record, acc: Record, sc: ScoreDetail) -> str:
    if norm_name(loc.get("name"), False) == norm_name(acc.get("name"), False):
        return "name matches"
    rb = rebrand_only(loc.get("name"), acc.get("name"))
    if rb:
        return "name differs only by brand token " + ", ".join(f"'{t}'" for t in rb)
    return f"name similarity {sc['name']:.2f} ('{acc.get('name')}' vs '{loc.get('name')}')"


def explain(loc: Record, acc: Record, sc: ScoreDetail) -> list[str]:
    """Human-readable list of the concrete signals behind a score."""
    out = _explain_address(loc, acc, sc)
    out.append(_explain_name(loc, acc, sc))
    if sc["phone"]:
        out.append(f"phone {norm_phone(get(loc, 'phone'))} matches")
    if sc["website"]:
        out.append("location URL matches")
    lc, ac = norm_care(get(loc, "care")), norm_care(get(acc, "care"))
    if lc and ac:
        out.append("care offerings match" if lc == ac else
                   f"care offerings differ (CRM {list(ac)} vs website {list(lc)})")
    elif lc:
        out.append(f"website care offerings: {', '.join(lc)} (no care field in CRM)")
    if sc["campus_guard"]:
        out.append("same address but different facility name: possible sibling on one campus, not merged")
    out.append(f"score via {sc['rule']}")
    return out


def diffs(loc: Record, acc: Record) -> dict[str, dict[str, Any]]:
    """Fields where the website (source of truth) disagrees with the CRM after normalization.
    Keys are logical names (name/address/city/state/zip) or the CRM's own care field name."""
    d: dict[str, dict[str, Any]] = {}

    def differs(field: str, norm: Callable[[Any], Any]) -> bool:
        return bool(get(loc, field)) and norm(get(loc, field)) != norm(get(acc, field))

    if loc.get("name") and norm_name(loc.get("name"), False) != norm_name(acc.get("name"), False):
        d["name"] = {"crm": acc.get("name"), "website": loc.get("name")}
    for field, norm in (("address", norm_address), ("city", norm_city), ("state", norm_state)):
        if differs(field, norm):
            d[field] = {"crm": get(acc, field), "website": get(loc, field)}
    if norm_zip(get(loc, "zip")) and differs("zip", norm_zip):
        d["zip"] = {"crm": get(acc, "zip"), "website": get(loc, "zip")}
    # Care offerings: only proposed when the CRM record actually has a care field.
    cf = field_name(acc, "care")
    lc = norm_care(get(loc, "care"))
    if cf and lc and norm_care(acc.get(cf)) != lc:
        web = get(loc, "care")  # any alias, not only care_offerings
        if isinstance(acc.get(cf), str):
            web = _care_text(web)
        d[cf] = {"crm": acc.get(cf), "website": web}
    return d


def new_fields(loc: Record, parent_id: Any, note: str) -> dict[str, Any]:
    """CRM fields for an account created from a website location."""
    f = {"name": loc.get("name"), CRM_WRITE_FIELD["address"]: get(loc, "address"), "city": get(loc, "city"),
         "state": get(loc, "state"), "zip": get(loc, "zip"), "parent_id": parent_id,
         "status": "Active", NOTE: note}
    if get(loc, "url"):
        f["website"] = get(loc, "url")
    if get(loc, "care"):
        f["care_offerings"] = _care_text(get(loc, "care"))
    return f


# ================================================================ proposal helpers
def _proposal(kind: str, loc: Record | None, acc: Record | None, conf: float, summary: str,
              evidence: Evidence, payload: list[Action]) -> Proposal:
    return {"kind": kind, "location_key": location_key(loc) if loc else None,
            "account_id": acc.get("id") if acc else None, "confidence": round(conf, 3),
            "summary": summary, "evidence": evidence, "payload": payload}


def duplicate_key(account_ids: Iterable[Any]) -> str:
    """Stable location_key of a duplicate group: 'dup:' + sorted member ids."""
    return "dup:" + ",".join(sorted(str(a) for a in account_ids))


def _record_old_values(p: Proposal, accounts_by_id: Mapping[Any, Record]) -> None:
    """evidence.old_values = {account_id: {field: current CRM value}} for every field an update
    action writes, so the executor can refuse an approval whose CRM data changed since."""
    old: dict[str, dict[str, Any]] = {}
    for act in p["payload"]:
        if act.get("op") == "update":
            acc = accounts_by_id.get(act["account_id"], {})
            old.setdefault(str(act["account_id"]), {}).update(
                {f: acc.get(f) for f in act.get("fields", {})})
    p["evidence"]["old_values"] = old


def _reasons(items: Iterable[Any]) -> dict[str, Any]:
    """evidence.reasons: list of signals; evidence.reasoning: the same joined (the review app
    renders reasoning as text)."""
    items = [str(x) for x in items if x]
    return {"reasons": items, "reasoning": "; ".join(items)}


def _update(account_id: Any, fields: dict[str, Any]) -> Action:
    return {"op": "update", "account_id": account_id, "fields": fields}


def _already_flagged(acc: Record, note_prefix: str) -> bool:
    """True if an earlier run already set this account to Needs Review with our note."""
    return (str(acc.get("status") or "").strip().lower() == "needs review"
            and str(acc.get("note") or "").startswith(note_prefix))


def _candidate_note(loc: Record) -> str:
    return (f"Reconciliation: possible match for website location '{loc.get('name')}' "
            "(below match threshold); a new account was also proposed. Verify which is correct.")


# ================================================================ assignment
class _Run:
    """State shared by the per-kind builders for one build_proposals call."""

    def __init__(self, locations: list[Record], accounts: list[Record]):
        self.parent_id, self.parent_ids, self.parent_notes = find_parents(accounts)
        if self.parent_id is None:
            raise NoParentError("No Bellhaven parent account found in CRM; refusing to propose any change")
        self.accounts = accounts
        self.names = {a.get("id"): a.get("name") for a in accounts}
        # Deterministic: pool by id, locations by stable key (input order never changes results).
        # Accounts already retired as duplicates are settled; never match/dedupe/stale them again.
        self.pool = sorted((a for a in accounts if a.get("id") not in self.parent_ids
                            and not a.get("duplicate_of_account")), key=lambda a: str(a["id"]))
        self.by_id = {a["id"]: a for a in self.pool}
        self.locations = sorted(locations, key=lambda l: (location_key(l), norm_address(get(l, "address"))))
        self.scores: dict[tuple[int, Any], Score] = {
            (i, a["id"]): score_pair(loc, a) for i, loc in enumerate(self.locations) for a in self.pool}
        self.groups: dict[int, list[Any]] = {}  # location index -> matched account ids (first = best)
        self.consumed: set = set()              # account ids assigned to some location
        self.claimed: set = set()               # consumed + needs_review candidates (not stale)
        self.proposals: list[Proposal] = []

    def score(self, i: int, aid: Any) -> float:
        return self.scores[(i, aid)][0]

    def detail(self, i: int, aid: Any) -> ScoreDetail:
        return self.scores[(i, aid)][1]

    def pname(self, pid: Any) -> str:
        return f"{pid} = '{self.names[pid]}'" if pid in self.names else f"{pid} (not in CRM)"

    def assign(self) -> None:
        """Greedy one-to-one assignment over all pairs >= MATCH_T, best first. An account that
        loses its location to a better account joins that location's duplicate group only if
        the location is also its own best one and the names are similar (not a campus sibling)."""
        best_loc: dict[Any, int] = {}
        for (i, aid), (s, _) in self.scores.items():
            if aid not in best_loc or s > self.score(best_loc[aid], aid):
                best_loc[aid] = i
        pairs = sorted(((s, i, aid) for (i, aid), (s, _) in self.scores.items() if s >= MATCH_T),
                       key=lambda x: (-x[0], x[1], str(x[2])))
        for _, i, aid in pairs:
            if aid in self.consumed:
                continue
            if i not in self.groups:
                self.groups[i] = [aid]
            elif best_loc[aid] == i and self._same_facility(i, aid):
                self.groups[i].append(aid)
            else:
                continue
            self.consumed.add(aid)
        self.claimed = set(self.consumed)

    def _same_facility(self, i: int, aid: Any) -> bool:
        d = self.detail(i, aid)
        return not d["campus_guard"] and d["name"] >= CAMPUS_NAME_MAX

    # ------------------------------------------------------------ per-kind builders
    def parent_conflicts(self) -> None:
        for decoy in sorted(self.parent_ids - {self.parent_id}, key=str):
            acc = next(a for a in self.accounts if a.get("id") == decoy)
            if _already_flagged(acc, PARENT_CONFLICT_NOTE):
                continue  # flagged on an earlier run; a human owns it now
            self.proposals.append(_proposal(
                "parent_conflict", None, acc, CONF_PARENT_CONFLICT,
                f"Multiple Bellhaven parent candidates; using {self.parent_id}, flag {decoy} for review",
                {"crm": acc, **_reasons(self.parent_notes), "candidates": sorted(map(str, self.parent_ids))},
                [_update(decoy, {"status": "Needs Review",
                                 NOTE: f"{PARENT_CONFLICT_NOTE}; reconciliation uses {self.parent_id}."})]))

    def unmatched(self, i: int, loc: Record, base_ev: Evidence) -> None:
        """new_account, plus needs_review for the best weak candidate if any."""
        free = sorted(((self.scores[(i, a["id"])], a) for a in self.pool if a["id"] not in self.claimed),
                      key=lambda x: x[0][0], reverse=True)
        taken = [{"id": a["id"], "score": self.score(i, a["id"])} for a in self.pool
                 if a["id"] in self.consumed and self.score(i, a["id"]) >= MATCH_T]
        weak = [(s, a) for s, a in free if AMBIG_LO <= s[0] < MATCH_T]
        note = f"Created by website reconciliation from {get(loc, 'url') or 'Bellhaven website'}."
        why = "No unassigned CRM account scored above the match threshold."
        if taken:
            why += " Strong candidates were already assigned to better-matching locations."
        if weak:
            why += " A low-confidence candidate exists and is flagged Needs Review separately."
        reasons = [why] + [f"best free candidate {a['id']} '{a.get('name')}' scored {s[0]:.2f} "
                           f"(threshold {MATCH_T})" for s, a in free[:1]]
        self.proposals.append(_proposal(
            "new_account", loc, None, CONF_NEW_CONTESTED if (weak or taken) else CONF_NEW_CLEAR,
            f"New location '{loc.get('name')}' ({get(loc, 'city')}, {get(loc, 'state')}) not matched in CRM; "
            f"create under parent {self.parent_id}",
            {**base_ev, "crm": None, "scores": {},
             "best_candidates": [{"id": a["id"], "score": s[0]} for s, a in free[:3]],
             "already_assigned": taken, **_reasons(reasons)},
            [{"op": "create", "ref": "new1", "fields": new_fields(loc, self.parent_id, note)}]))
        if not weak:
            return
        (conf, sc), a = weak[0]
        self.claimed.add(a["id"])  # not also stale-flagged
        self.proposals.append(_proposal(
            "needs_review", loc, a, conf,
            f"Low-confidence match '{loc.get('name')}' ~ {a['id']} '{a.get('name')}' ({conf})",
            {**base_ev, "crm": a, "scores": sc, "diffs": diffs(loc, a),
             "alternatives": [{"id": x["id"], "score": y[0]} for y, x in weak[1:4]],
             **_reasons([f"best unassigned candidate, score {conf:.2f} is below match threshold "
                         f"{MATCH_T}; a new account is proposed separately - approve whichever is correct"]
                        + explain(loc, a, sc))},
            [_update(a["id"], {"status": "Needs Review", NOTE: _candidate_note(loc)})]))

    def _survivor_rank(self, i: int, a: Record) -> tuple:
        """Which duplicate to keep: has revenue, active, under the right parent, not already
        retired, revenue amount, then match score."""
        return (money(a.get("lifetime_revenue")) > 0, is_active(a), a.get("parent_id") == self.parent_id,
                not a.get("duplicate_of_account"), money(a.get("lifetime_revenue")), self.score(i, a["id"]))

    def duplicates(self, i: int, loc: Record, group: list[Record], base_ev: Evidence) -> Record:
        """Propose retiring all but one account of the group; return the survivor."""
        group = sorted(group, key=lambda a: self._survivor_rank(i, a), reverse=True)
        survivor, losers = group[0], group[1:]
        payload = [_update(loser["id"], {
            "duplicate_of_account": survivor["id"], "status": "Inactive",
            NOTE: (f"Duplicate of {survivor['id']} for website location '{loc.get('name')}'; "
                     "survivor chosen by revenue/active status/correct parent. Marked by reconciliation.")})
            for loser in losers]
        reasons = [f"{len(group)} accounts score above {MATCH_T} for this location with similar names",
                   f"survivor {survivor['id']} ranked by revenue>0, active, under parent {self.parent_id}, revenue"]
        reasons += [f"{a['id']}: " + ", ".join(explain(loc, a, self.detail(i, a["id"]))[:4]) for a in group]
        self.proposals.append(_proposal(
            "duplicate", loc, survivor, min(self.score(i, a["id"]) for a in group),
            f"{len(group)} CRM accounts for '{loc.get('name')}': keep {survivor['id']}, "
            f"retire {', '.join(str(a['id']) for a in losers)}",
            {**base_ev, "crm": group, "survivor": survivor["id"],
             "scores": {str(a["id"]): self.detail(i, a["id"]) for a in group}, **_reasons(reasons)},
            payload))
        # Key the group by its members, not the survivor/location, so a decided group is
        # recognised on re-runs even if the survivor ranking changes.
        self.proposals[-1]["location_key"] = duplicate_key(a["id"] for a in group)
        return survivor

    def reparent(self, loc: Record, acc: Record, conf: float, d: dict, ev: Evidence, signals: list[str]) -> None:
        """CHOW SOP: an account with both revenue and open AR is kept untouched (except for a
        link to its successor) and a new account is created; otherwise reparent in place."""
        pid = self.parent_id
        rev, ar = money(acc.get("lifetime_revenue")), money(acc.get("outstanding_ar"))
        chow = rev > 0 and ar > 0
        if chow:
            note = (f"Change of ownership: location now operated by Bellhaven (parent {pid}). "
                    f"Old account {acc['id']} retained for open AR.")
            payload: list[Action] = [
                {"op": "create", "ref": "new1", "fields": new_fields(loc, pid, note)},
                _update(acc["id"], {"chow_current_account": "$ref:new1"}),  # nothing else changes
            ]
            reason = (f"CHOW SOP: revenue>0 and AR>0 (open AR ${ar:,.2f}), so old account {acc['id']} is left "
                      "exactly as is except chow_current_account -> new account; a new account is created "
                      "under the correct parent.")
        else:
            fields = {"parent_id": pid,
                      NOTE: f"Reparented from {acc.get('parent_id')} to Bellhaven parent {pid} by reconciliation."}
            fields.update({CRM_WRITE_FIELD.get(k, k): v["website"] for k, v in d.items()})
            payload = [_update(acc["id"], fields)]
            reason = "CHOW SOP: no revenue+AR combination, so parent_id is updated in place."
        ev.update(_reasons([f"parent_id {self.pname(acc.get('parent_id'))}, expected {self.pname(pid)}", reason]
                           + signals))
        self.proposals.append(_proposal(
            "reparent", loc, acc, conf,
            f"'{acc.get('name')}' ({acc['id']}) has parent {acc.get('parent_id')}, should be {pid}"
            + (" — CHOW: create new account" if chow else ""), ev, payload))

    def matched(self, i: int, loc: Record, base_ev: Evidence) -> None:
        group = [self.by_id[aid] for aid in self.groups[i]]
        acc = self.duplicates(i, loc, group, base_ev) if len(group) > 1 else group[0]
        conf, sc = self.scores[(i, acc["id"])]
        d = diffs(loc, acc)
        ev: Evidence = {**base_ev, "crm": acc, "scores": sc, "diffs": d}
        signals = explain(loc, acc, sc)
        if acc.get("parent_id") != self.parent_id:
            self.reparent(loc, acc, conf, d, ev, signals)
        elif d:
            fields = {CRM_WRITE_FIELD.get(k, k): v["website"] for k, v in d.items()}
            fields[NOTE] = "Updated to match website: " + ", ".join(
                f"{k} '{v['crm']}' -> '{v['website']}'" for k, v in d.items())
            ev.update(_reasons([f"matched (score {conf:.2f}); outdated: {', '.join(d)}"] + signals))
            self.proposals.append(_proposal(
                "field_fix", loc, acc, conf, f"Update {acc['id']} {', '.join(d)} to match website ('{loc.get('name')}')",
                ev, [_update(acc["id"], fields)]))
        elif len(group) == 1:  # a clean duplicate survivor is already covered by the duplicate proposal
            ev.update(_reasons([f"matched (score {conf:.2f}); no field differences"] + signals))
            self.proposals.append(_proposal("confident_match", loc, acc, conf,
                                            f"'{loc.get('name')}' matches {acc['id']} — no change", ev, []))

    def stale(self) -> None:
        """Active accounts under a Bellhaven parent that no website location claimed."""
        for a in self.pool:
            if (a["id"] in self.claimed or a.get("parent_id") not in self.parent_ids or not is_active(a)
                    or _already_flagged(a, STALE_NOTE)):
                continue
            has_money = money(a.get("lifetime_revenue")) > 0 or money(a.get("outstanding_ar")) > 0
            status = "Needs Review" if has_money else "Inactive"
            self.proposals.append(_proposal(
                "stale", None, a, CONF_STALE,
                f"'{a.get('name')}' ({a['id']}) under Bellhaven but not on website -> {status}",
                {"website": None, "crm": a, **_reasons([
                    f"under parent {self.pname(a.get('parent_id'))} but no website location scored >= {MATCH_T}",
                    "has revenue/AR so flagged for review" if has_money else "no revenue/AR so marked Inactive",
                    "parent left unchanged"])},
                [_update(a["id"], {"status": status,
                                   NOTE: STALE_NOTE + "; verify closure/sale. Parent left unchanged."})]))


# ================================================================ main
def build_proposals(locations: list[Record], accounts: list[Record]) -> list[Proposal]:
    """Build all proposals (see module docstring for the decision table).
    Raises NoParentError if no Bellhaven parent is found."""
    # CHOW-retired accounts (chow_current_account set) are intentionally kept as-is for billing;
    # never match, dedupe or stale-flag them again.
    accounts = [a for a in accounts if a.get("id") is not None and not a.get("chow_current_account")]
    run = _Run(locations, accounts)
    run.parent_conflicts()
    run.assign()
    for i, loc in enumerate(run.locations):
        base_ev: Evidence = {"website": loc, "parent_account_id": run.parent_id}
        if i in run.groups:
            run.matched(i, loc, base_ev)
        else:
            run.unmatched(i, loc, base_ev)
    run.stale()
    by_id = {a["id"]: a for a in accounts}
    for p in run.proposals:
        _record_old_values(p, by_id)
    return sorted(run.proposals, key=lambda p: (KIND_ORDER.get(p["kind"], 99), str(p["location_key"] or ""),
                                                str(p["account_id"] or "")))
