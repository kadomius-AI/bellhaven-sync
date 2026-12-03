"""Match Bellhaven website locations to CRM accounts and build reviewable proposals.

build_proposals(locations, accounts) -> list[dict]
Each proposal: kind, location_key, account_id, confidence, summary, evidence, payload.
Kinds: confident_match (info, empty payload), field_fix, reparent, new_account,
duplicate, stale, needs_review, parent_conflict.
Evidence contract (used by app.server.normalize): website (dict), crm (dict, or list for
duplicate), scores (dict: raw signals + weighted breakdown + rule), diffs (field -> {crm, website}),
reasons (list[str], one concrete signal each) and reasoning (str, reasons joined by "; ").
Proposals are returned in a deterministic order (kind, location_key, account_id).
Payload is always a list of actions {op: create|update, ...}.
"""
import re
from difflib import SequenceMatcher

try:
    from rapidfuzz import fuzz as _fuzz

    def ratio(a, b):
        return _fuzz.token_sort_ratio(a or "", b or "") / 100.0
except Exception:  # difflib fallback
    def ratio(a, b):
        a = " ".join(sorted((a or "").split()))
        b = " ".join(sorted((b or "").split()))
        return SequenceMatcher(None, a, b).ratio()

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
CRM_WRITE_FIELD = {"address": "street", "city": "city", "state": "state", "zip": "zip"}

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


def get(rec, field):
    for k in ALIASES.get(field, [field]):
        v = rec.get(k)
        if v not in (None, ""):
            return v
    return ""


def field_name(rec, field):
    """The key under which `rec` actually stores `field` (first alias present), or None."""
    return next((k for k in ALIASES.get(field, [field]) if k in rec), None)


def norm_zip(z):
    """First 5 digits: '07052-1234' -> '07052'. Non-zips -> ''."""
    m = re.search(r"\d{5}", str(z or ""))
    return m.group(0) if m else ""


def norm_state(s):
    s = re.sub(r"[^a-z ]", "", str(s or "").lower())
    s = " ".join(s.split())
    return STATES.get(s, s.upper())


def norm_city(c):
    c = re.sub(r"[.,'’]", "", str(c or "").lower())
    return " ".join(ABBR.get(t, t) if t in ("saint", "mount", "fort") else t for t in c.split())


def norm_address(a):
    """Canonical street line: lower-case, punctuation stripped, USPS-style suffix/directional
    abbreviations, spelled ordinals -> numeric, secondary unit (suite/unit/#/apt...) removed."""
    a = str(a or "").lower().replace("#", " # ")
    a = re.sub(r"['’]", "", a)
    a = re.sub(r"[.,;:()\-/]", " ", a)
    out, skip = [], False
    for t in a.split():
        if skip:
            skip = False
            continue
        if t in UNIT_WORDS and out:  # never treat the leading token as a unit marker
            skip = True
            continue
        t = ORDINALS.get(t, t)
        out.append(ABBR.get(t, t))
    return " ".join(out)


def street_number(a):
    m = re.match(r"\s*(\d+)", a or "")
    return m.group(1) if m else ""


def _name_tokens(n):
    n = str(n or "").lower().replace("&", " and ")
    n = re.sub(r"['’]", "", n)          # O'Brien -> obrien
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    return n.split()


def norm_name(n, strip_brand=True):
    toks = [t for t in _name_tokens(n) if t not in NAME_STOP]
    if strip_brand:
        toks = [t for t in toks if t not in REBRAND_TOKENS]
    return " ".join(toks)


def norm_care(c):
    """Care offerings (list or comma/semicolon string) -> sorted tuple of canonical labels."""
    if isinstance(c, (list, tuple, set)):
        items = list(c)
    else:
        items = re.split(r"[,;|\n]", str(c or ""))
    out = set()
    for it in items:
        t = " ".join(re.sub(r"[^a-z& ]", " ", str(it).lower()).replace("&", " and ").split())
        if t:
            out.add(t)
    return tuple(sorted(out))


def norm_phone(p):
    d = re.sub(r"\D", "", str(p or ""))
    return d[-10:] if len(d) >= 10 else ""


def norm_domain(u):
    u = (u or "").lower()
    u = re.sub(r"^https?://", "", u).split("/")[0]
    return u[4:] if u.startswith("www.") else u


def location_key(loc):
    return f"{norm_name(loc.get('name'), strip_brand=False)}|{norm_zip(get(loc, 'zip'))}"


def money(v):
    try:
        return float(str(v or 0).replace("$", "").replace(",", ""))
    except ValueError:
        return 0.0


def is_active(a):
    return str(a.get("status") or "active").strip().lower() not in ("inactive", "closed", "merged")


# ---------------------------------------------------------------- parent
def find_parents(accounts):
    """Return (primary_parent_id, all_parent_ids, notes)."""
    ids = {a.get("id") for a in accounts}
    child_count = {}
    for a in accounts:
        if a.get("parent_id"):
            child_count[a["parent_id"]] = child_count.get(a["parent_id"], 0) + 1
    cands = []
    for a in accounts:
        name = (a.get("name") or "").lower()
        if BRAND not in name or a.get("parent_id") in ids:
            continue
        if a.get("duplicate_of_account"):
            continue
        corporate = any(w in name for w in ("corporate", "corp", "holdings", "hq",
                                            "headquarters", "group", "inc", "llc"))
        if not corporate and child_count.get(a.get("id"), 0) == 0 and get(a, "address"):
            continue  # looks like a standalone community, not a parent
        score = (child_count.get(a["id"], 0), is_active(a), money(a.get("lifetime_revenue")),
                 corporate)
        cands.append((score, a))
    cands.sort(key=lambda x: x[0], reverse=True)
    if not cands:
        return None, set(), ["No Bellhaven parent account found"]
    primary = cands[0][1]
    notes = [f"Primary parent {primary['id']} ({primary.get('name')}) chosen by child count/active/revenue"]
    for _, a in cands[1:]:
        notes.append(f"Decoy/duplicate parent candidate {a['id']} ({a.get('name')}) not used")
    return primary["id"], {a["id"] for _, a in cands}, notes


# ---------------------------------------------------------------- scoring
MATCH_T, AMBIG_LO = 0.72, 0.5
AMBIG_HI = 0.65  # campus-guard cap: inside the review band, below MATCH_T

WEIGHTS = {"address": 0.45, "zip": 0.2, "name": 0.25, "phone": 0.05, "website": 0.05}
CAMPUS_NAME_MAX = 0.35   # below this name similarity, same-address records may be sibling facilities


def _web_eq(loc, acc):
    lu, au = (get(loc, "url") or "").lower().rstrip("/"), (get(acc, "url") or "").lower().rstrip("/")
    strip = lambda u: re.sub(r"^https?://(www\.)?", "", u)
    # only a location-specific URL (with a path) counts; a shared corporate domain does not
    return bool(lu and au and strip(lu) == strip(au) and "/" in re.sub(r"^https?://", "", lu))


def score_pair(loc, acc):
    """Return (total, scores). scores holds the raw signals plus a 'breakdown' of weighted
    contributions and the 'rule' (if any) that set the final score, so the number is auditable."""
    la, aa = norm_address(get(loc, "address")), norm_address(get(acc, "address"))
    lz, az = norm_zip(get(loc, "zip")), norm_zip(get(acc, "zip"))
    addr = ratio(la, aa) if la and aa else 0.0
    num_mismatch = bool(street_number(la) and street_number(aa) and street_number(la) != street_number(aa))
    if num_mismatch:
        addr *= 0.5
    zip_eq = bool(lz) and lz == az
    city_eq = bool(get(loc, "city")) and norm_city(get(loc, "city")) == norm_city(get(acc, "city"))
    ln, an = norm_name(loc.get("name")), norm_name(acc.get("name"))
    name = ratio(ln, an) if ln and an else 0.0
    lp, ap = norm_phone(get(loc, "phone")), norm_phone(get(acc, "phone"))
    phone = 1.0 if lp and lp == ap else 0.0
    web = 1.0 if _web_eq(loc, acc) else 0.0
    lc, ac = norm_care(get(loc, "care")), norm_care(get(acc, "care"))
    care_disjoint = bool(lc and ac and not set(lc) & set(ac))

    breakdown = {"address": WEIGHTS["address"] * addr, "zip": WEIGHTS["zip"] * zip_eq,
                 "name": WEIGHTS["name"] * name, "phone": WEIGHTS["phone"] * phone,
                 "website": WEIGHTS["website"] * web}
    total, rule = sum(breakdown.values()), "weighted sum"
    # Floors: a near-identical street line is strong evidence on its own. The floor keeps a
    # name component so that two facilities on one campus are still ranked by name.
    if addr >= 0.9 and zip_eq:
        f = 0.85 + 0.1 * name
        if f > total:
            total, rule = f, "floor: same street address + zip"
    elif addr >= 0.95 and ((lz[:3] and lz[:3] == az[:3]) or city_eq):
        f = 0.75 + 0.1 * name
        if f > total:
            total, rule = f, "floor: same street address, zip differs (typo/reassignment)"
    # Same community re-numbered/moved on the same street: identical (brand-normalized) name,
    # same city and zip, only the street number differs -> a match (address field_fix).
    if num_mismatch and ln and ln == an and city_eq and zip_eq and 0.8 > total:
        total, rule = 0.8, "floor: same name + city + zip, street number changed"
    if phone or web:
        f = 0.75 + 0.2 * addr
        if f > total:
            total, rule = f, "floor: identical phone/location URL"
    # Campus guard: same address but clearly different name (and, if known, disjoint care
    # types) -> never above the match threshold; route to human review instead of merging.
    campus = addr >= 0.9 and bool(ln and an) and name < CAMPUS_NAME_MAX and not (phone or web) \
        and (care_disjoint or not (lc and ac))
    if campus and total >= AMBIG_HI:
        total, rule = AMBIG_HI, "cap: same address but different facility name (possible campus sibling)"
    total = round(min(total, 1.0), 3)
    return total, {"address": round(addr, 3), "zip_match": zip_eq, "city_match": city_eq,
                   "name": round(name, 3), "phone": phone, "website": web,
                   "care_overlap": (None if not (lc and ac) else sorted(set(lc) & set(ac))),
                   "street_number_mismatch": num_mismatch, "campus_guard": campus,
                   "breakdown": {k: round(v, 3) for k, v in breakdown.items()}, "rule": rule}


def rebrand_only(loc_name, acc_name):
    """If the names differ only by brand tokens, return the brand tokens that differ."""
    a, b = norm_name(loc_name, False).split(), norm_name(acc_name, False).split()
    if a == b or norm_name(loc_name) != norm_name(acc_name) or not norm_name(loc_name):
        return None
    return sorted((set(a) ^ set(b)) & REBRAND_TOKENS) or None


def explain(loc, acc, sc):
    """Human-readable list of the concrete signals behind a score."""
    out = []
    la, aa = get(loc, "address"), get(acc, "address")
    ln_, an_ = street_number(norm_address(la)), street_number(norm_address(aa))
    if ln_ and ln_ == an_:
        out.append(f"street number {ln_} matches")
    elif sc["street_number_mismatch"]:
        out.append(f"street number differs ({an_} in CRM vs {ln_} on website)")
    if la and aa:
        if norm_address(la) == norm_address(aa):
            out.append("street line identical after normalization" +
                       ("" if str(la).strip().lower() == str(aa).strip().lower()
                        else f" ('{aa}' ~ '{la}')"))
        else:
            out.append(f"street similarity {sc['address']:.2f} ('{aa}' vs '{la}')")
    lz, az = norm_zip(get(loc, "zip")), norm_zip(get(acc, "zip"))
    if sc["zip_match"]:
        out.append(f"zip {lz} matches")
    elif lz and az:
        out.append(f"zip differs ({az} in CRM vs {lz} on website)" +
                   (", same 3-digit prefix" if lz[:3] == az[:3] else ""))
    if sc["city_match"]:
        out.append(f"city '{get(loc, 'city')}' matches")
    elif get(loc, "city") and get(acc, "city"):
        out.append(f"city differs ('{get(acc, 'city')}' vs '{get(loc, 'city')}')")
    rb = rebrand_only(loc.get("name"), acc.get("name"))
    if norm_name(loc.get("name"), False) == norm_name(acc.get("name"), False):
        out.append("name matches")
    elif rb:
        out.append("name differs only by brand token " + ", ".join(f"'{t}'" for t in rb))
    else:
        out.append(f"name similarity {sc['name']:.2f} ('{acc.get('name')}' vs '{loc.get('name')}')")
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


def diffs(loc, acc):
    d = {}
    if loc.get("name") and norm_name(loc.get("name"), False) != norm_name(acc.get("name"), False):
        d["name"] = {"crm": acc.get("name"), "website": loc.get("name")}
    if norm_address(get(loc, "address")) != norm_address(get(acc, "address")) and get(loc, "address"):
        d["address"] = {"crm": get(acc, "address"), "website": get(loc, "address")}
    if get(loc, "city") and norm_city(get(loc, "city")) != norm_city(get(acc, "city")):
        d["city"] = {"crm": get(acc, "city"), "website": get(loc, "city")}
    if get(loc, "state") and norm_state(get(loc, "state")) != norm_state(get(acc, "state")):
        d["state"] = {"crm": get(acc, "state"), "website": get(loc, "state")}
    if norm_zip(get(loc, "zip")) != norm_zip(get(acc, "zip")) and norm_zip(get(loc, "zip")):
        d["zip"] = {"crm": get(acc, "zip"), "website": get(loc, "zip")}
    # Care offerings: only proposed when the CRM record actually has a care field.
    cf = field_name(acc, "care")
    lc = norm_care(get(loc, "care"))
    if cf and lc and norm_care(acc.get(cf)) != lc:
        web = loc.get("care_offerings")
        if isinstance(acc.get(cf), str) and isinstance(web, (list, tuple)):
            web = ", ".join(web)
        d[cf] = {"crm": acc.get(cf), "website": web}
    return d


def new_fields(loc, parent_id, note):
    f = {"name": loc.get("name"), CRM_WRITE_FIELD["address"]: get(loc, "address"), "city": get(loc, "city"),
         "state": get(loc, "state"), "zip": get(loc, "zip"), "parent_id": parent_id,
         "status": "Active", "note": note}
    if get(loc, "url"):
        f["website"] = get(loc, "url")
    if loc.get("care_offerings"):
        co = loc["care_offerings"]
        f["care_offerings"] = ", ".join(co) if isinstance(co, (list, tuple)) else co
    return f


def _p(kind, loc, acc, conf, summary, evidence, payload):
    return {"kind": kind, "location_key": location_key(loc) if loc else None,
            "account_id": acc.get("id") if acc else None, "confidence": round(conf, 3),
            "summary": summary, "evidence": evidence, "payload": payload}




# ---------------------------------------------------------------- main
class NoParentError(Exception):
    """No Bellhaven parent account could be identified; nothing must be proposed."""


KIND_ORDER = {k: n for n, k in enumerate(
    ["parent_conflict", "reparent", "duplicate", "field_fix", "needs_review", "new_account",
     "stale", "confident_match"])}


def _reasons(items):
    """evidence.reasons: list of signals; evidence.reasoning: the same joined (the review app
    renders reasoning as text)."""
    items = [str(x) for x in items if x]
    return {"reasons": items, "reasoning": "; ".join(items)}


PARENT_CONFLICT_NOTE = "Possible duplicate/decoy Bellhaven parent"
STALE_NOTE = "Not listed on Bellhaven website during reconciliation"


def _already_flagged(acc, note_prefix):
    """True if an earlier run already set this account to Needs Review with our note."""
    return (str(acc.get("status") or "").strip().lower() == "needs review"
            and str(acc.get("note") or "").startswith(note_prefix))


def _candidate_note(loc):
    return (f"Reconciliation: possible match for website location '{loc.get('name')}' "
            "(below match threshold); a new account was also proposed. Verify which is correct.")


def build_proposals(locations, accounts):
    """One-to-one matching: all (location, account) pairs are ranked by score and assigned
    greedily (best first); an assigned account is consumed and cannot match another location.
    Extra strong accounts for an already-assigned location (whose own best location is that
    one) form a duplicate group. Raises NoParentError if no Bellhaven parent is found."""
    accounts = [a for a in accounts if a.get("id") is not None]
    # CHOW-retired accounts (chow_current_account set) are intentionally kept as-is for billing;
    # never match, dedupe or stale-flag them again.
    accounts = [a for a in accounts if not a.get("chow_current_account")]
    parent_id, parent_ids, parent_notes = find_parents(accounts)
    if parent_id is None:
        raise NoParentError("No Bellhaven parent account found in CRM; refusing to propose any change")
    proposals = []
    for decoy in sorted(parent_ids - {parent_id}, key=str):
        acc = next(a for a in accounts if a.get("id") == decoy)
        if _already_flagged(acc, PARENT_CONFLICT_NOTE):
            continue  # flagged on an earlier run; a human owns it now
        proposals.append(_p("parent_conflict", None, acc, 0.5,
            f"Multiple Bellhaven parent candidates; using {parent_id}, flag {decoy} for review",
            {"crm": acc, **_reasons(parent_notes),
             "candidates": sorted(map(str, parent_ids))},
            [{"op": "update", "account_id": decoy, "fields": {
                "status": "Needs Review",
                "note": f"{PARENT_CONFLICT_NOTE}; reconciliation uses {parent_id}."}}]))
    names = {a.get("id"): a.get("name") for a in accounts}
    pname = lambda pid: f"{pid} = '{names[pid]}'" if pid in names else f"{pid} (not in CRM)"
    # Deterministic: pool by id, locations by stable key (input order never changes results).
    # Accounts already retired as duplicates are settled; never match/dedupe/stale them again.
    pool = sorted((a for a in accounts if a.get("id") not in parent_ids
                   and not a.get("duplicate_of_account")), key=lambda a: str(a["id"]))
    locations = sorted(locations, key=lambda l: (location_key(l), norm_address(get(l, "address"))))

    scores = {}  # (loc index, account id) -> score_pair result
    for i, loc in enumerate(locations):
        for a in pool:
            scores[(i, a["id"])] = score_pair(loc, a)
    by_id = {a["id"]: a for a in pool}
    best_loc = {}
    for (i, aid), s in scores.items():
        if aid not in best_loc or s[0] > scores[(best_loc[aid], aid)][0]:
            best_loc[aid] = i
    pairs = sorted(((s[0], i, aid) for (i, aid), s in scores.items() if s[0] >= MATCH_T),
                   key=lambda x: (-x[0], x[1], str(x[2])))
    assigned, groups, consumed = {}, {}, set()
    for sc, i, aid in pairs:
        if aid in consumed:
            continue
        if i not in assigned:
            assigned[i] = aid
            groups[i] = [aid]
            consumed.add(aid)
        elif best_loc[aid] == i and not scores[(i, aid)][1]["campus_guard"] \
                and scores[(i, aid)][1]["name"] >= CAMPUS_NAME_MAX:
            groups[i].append(aid)
            consumed.add(aid)
    claimed = set(consumed)

    for i, loc in enumerate(locations):
        base_ev = {"website": loc, "parent_account_id": parent_id}
        if i not in assigned:
            free = sorted(((scores[(i, a["id"])], a) for a in pool if a["id"] not in claimed),
                          key=lambda x: x[0][0], reverse=True)
            taken = [{"id": a["id"], "score": scores[(i, a["id"])][0]} for a in pool
                     if a["id"] in consumed and scores[(i, a["id"])][0] >= MATCH_T]
            weak = [(s, a) for s, a in free if AMBIG_LO <= s[0] < MATCH_T]
            note = f"Created by website reconciliation from {get(loc, 'url') or 'Bellhaven website'}."
            reasoning = "No unassigned CRM account scored above the match threshold."
            if taken:
                reasoning += " Strong candidates were already assigned to better-matching locations."
            if weak:
                reasoning += " A low-confidence candidate exists and is flagged Needs Review separately."
            reasoning = [reasoning] + [f"best free candidate {a['id']} '{a.get('name')}' scored {s[0]:.2f} "
                                       f"(threshold {MATCH_T})" for s, a in free[:1]]
            proposals.append(_p("new_account", loc, None, 0.6 if (weak or taken) else 0.85,
                f"New location '{loc.get('name')}' ({get(loc, 'city')}, {get(loc, 'state')}) not matched in CRM; create under parent {parent_id}",
                {**base_ev, "crm": None, "scores": {},
                 "best_candidates": [{"id": a["id"], "score": s[0]} for s, a in free[:3]],
                 "already_assigned": taken, **_reasons(reasoning)},
                [{"op": "create", "ref": "new1", "fields": new_fields(loc, parent_id, note)}]))
            if weak:
                s, a = weak[0]
                claimed.add(a["id"])  # not also stale-flagged
                proposals.append(_p("needs_review", loc, a, s[0],
                    f"Low-confidence match '{loc.get('name')}' ~ {a['id']} '{a.get('name')}' ({s[0]})",
                    {**base_ev, "crm": a, "scores": s[1], "diffs": diffs(loc, a),
                     "alternatives": [{"id": x["id"], "score": y[0]} for y, x in weak[1:4]],
                     **_reasons([f"best unassigned candidate, score {s[0]:.2f} is below match threshold "
                                 f"{MATCH_T}; a new account is proposed separately - approve whichever is correct"]
                                + explain(loc, a, s[1]))},
                    [{"op": "update", "account_id": a["id"],
                      "fields": {"status": "Needs Review", "note": _candidate_note(loc)}}]))
            continue

        group = [by_id[aid] for aid in groups[i]]
        if len(group) > 1:
            def surv_key(a):
                return (money(a.get("lifetime_revenue")) > 0, is_active(a),
                        a.get("parent_id") == parent_id, not a.get("duplicate_of_account"),
                        money(a.get("lifetime_revenue")), scores[(i, a["id"])][0])
            group.sort(key=surv_key, reverse=True)
            survivor = group[0]
            payload = [{"op": "update", "account_id": loser["id"], "fields": {
                "duplicate_of_account": survivor["id"], "status": "Inactive",
                "note": (f"Duplicate of {survivor['id']} for website location '{loc.get('name')}'; "
                         "survivor chosen by revenue/active status/correct parent. Marked by reconciliation.")}}
                for loser in group[1:]]
            proposals.append(_p("duplicate", loc, survivor, min(scores[(i, a["id"])][0] for a in group),
                f"{len(group)} CRM accounts for '{loc.get('name')}': keep {survivor['id']}, retire {', '.join(str(a['id']) for a in group[1:])}",
                {**base_ev, "crm": group, "survivor": survivor["id"],
                 "scores": {str(a["id"]): scores[(i, a["id"])][1] for a in group},
                 **_reasons([f"{len(group)} accounts score above {MATCH_T} for this location with similar names",
                             f"survivor {survivor['id']} ranked by revenue>0, active, under parent {parent_id}, revenue"]
                            + [f"{a['id']}: " + ", ".join(explain(loc, a, scores[(i, a['id'])][1])[:4]) for a in group])},
                payload))
            acc = survivor
        else:
            acc = group[0]
        conf, sc = scores[(i, acc["id"])]
        d = diffs(loc, acc)
        ev = {**base_ev, "crm": acc, "scores": sc, "diffs": d}
        signals = explain(loc, acc, sc)

        if acc.get("parent_id") != parent_id:
            rev, ar = money(acc.get("lifetime_revenue")), money(acc.get("outstanding_ar"))
            if rev > 0 and ar > 0:
                note = (f"Change of ownership: location now operated by Bellhaven (parent {parent_id}). "
                        f"Old account {acc['id']} retained for open AR.")
                payload = [
                    {"op": "create", "ref": "new1", "fields": new_fields(loc, parent_id, note)},
                    {"op": "update", "account_id": acc["id"], "fields": {
                        "chow_current_account": "$ref:new1"}},  # SOP: nothing else on the old account changes
                ]
                reason = (f"CHOW SOP: revenue>0 and AR>0 (open AR ${ar:,.2f}), so old account {acc['id']} is left exactly as is "
                          "except chow_current_account -> new account; a new account is created under the correct parent.")
            else:
                fields = {"parent_id": parent_id,
                          "note": f"Reparented from {acc.get('parent_id')} to Bellhaven parent {parent_id} by reconciliation."}
                for k, v in d.items():
                    fields[CRM_WRITE_FIELD.get(k, k)] = v["website"]
                payload = [{"op": "update", "account_id": acc["id"], "fields": fields}]
                reason = "CHOW SOP: no revenue+AR combination, so parent_id is updated in place."
            ev.update(_reasons([f"parent_id {pname(acc.get('parent_id'))}, expected {pname(parent_id)}", reason]
                               + signals))
            proposals.append(_p("reparent", loc, acc, conf,
                f"'{acc.get('name')}' ({acc['id']}) has parent {acc.get('parent_id')}, should be {parent_id}"
                + (" — CHOW: create new account" if len(payload) == 2 else ""), ev, payload))
        elif d:
            fields = {CRM_WRITE_FIELD.get(k, k): v["website"] for k, v in d.items()}
            fields["note"] = "Updated to match website: " + ", ".join(f"{k} '{v['crm']}' -> '{v['website']}'" for k, v in d.items())
            ev.update(_reasons([f"matched (score {conf:.2f}); outdated: {', '.join(d)}"] + signals))
            proposals.append(_p("field_fix", loc, acc, conf,
                f"Update {acc['id']} {', '.join(d)} to match website ('{loc.get('name')}')", ev,
                [{"op": "update", "account_id": acc["id"], "fields": fields}]))
        elif len(group) == 1:
            ev.update(_reasons([f"matched (score {conf:.2f}); no field differences"] + signals))
            proposals.append(_p("confident_match", loc, acc, conf,
                f"'{loc.get('name')}' matches {acc['id']} — no change", ev, []))

    # Stale: under Bellhaven parent(s) but not on website
    for a in pool:
        if a["id"] in claimed or a.get("parent_id") not in parent_ids or not is_active(a):
            continue
        if a.get("duplicate_of_account") or _already_flagged(a, STALE_NOTE):
            continue
        has_money = money(a.get("lifetime_revenue")) > 0 or money(a.get("outstanding_ar")) > 0
        status = "Needs Review" if has_money else "Inactive"
        proposals.append(_p("stale", None, a, 0.7,
            f"'{a.get('name')}' ({a['id']}) under Bellhaven but not on website -> {status}",
            {"website": None, "crm": a, **_reasons([
                f"under parent {pname(a.get('parent_id'))} but no website location scored >= {MATCH_T}",
                "has revenue/AR so flagged for review" if has_money else "no revenue/AR so marked Inactive",
                "parent left unchanged"])},
            [{"op": "update", "account_id": a["id"], "fields": {"status": status,
              "note": STALE_NOTE + "; verify closure/sale. Parent left unchanged."}}]))
    return sorted(proposals, key=lambda p: (KIND_ORDER.get(p["kind"], 99), str(p["location_key"] or ""),
                                            str(p["account_id"] or "")))
