"""End-state report: re-fetch CRM accounts and check each website location against the SOP.

Usage: BH_BASE_URL=http://127.0.0.1:5055 BH_TOKEN=dev-token python scripts/verify_crm.py [--strict]
Exit 1 on SOP violations (wrong parent on an active matched account, CHOW guard broken,
duplicate not inactive/linked, location with no account). Unfinished work (pending proposals)
is reported as WARN; --strict turns warnings into failures.
"""
import argparse
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import matcher  # noqa: E402
from crm_client import CRMClient, site_base  # noqa: E402
from bellhaven.scraper import scrape_locations  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--strict", action="store_true", help="treat warnings as violations")
    a = ap.parse_args(argv)
    crm = CRMClient(site_base())
    accounts = crm.list_accounts()
    locations = scrape_locations(site_base())
    by_id = {x["id"]: x for x in accounts}
    parent_id, parent_ids, _ = matcher.find_parents(accounts)
    errors, warns = [], []
    if parent_id is None:
        print("FAIL: no Bellhaven parent account found")
        return 1

    chow_old = defaultdict(list)  # new account id -> old (retired) accounts
    for x in accounts:
        if x.get("chow_current_account"):
            chow_old[x["chow_current_account"]].append(x)
    dupes_of = defaultdict(list)
    for x in accounts:
        if x.get("duplicate_of_account"):
            dupes_of[x["duplicate_of_account"]].append(x)

    live = [x for x in accounts if x["id"] not in parent_ids and matcher.is_active(x)
            and not x.get("chow_current_account") and not x.get("duplicate_of_account")]
    print(f"CRM accounts: {len(accounts)}   website locations: {len(locations)}   parent: {parent_id}\n")
    hdr = f"{'location':32} {'account':10} {'parent':6} {'chow (old->new)':22} {'duplicates':24} status"
    print(hdr + "\n" + "-" * len(hdr))
    used = set()
    for loc in locations:
        cands = sorted(((matcher.score_pair(loc, x)[0], x) for x in live), key=lambda t: -t[0])
        strong = [x for s, x in cands if s >= matcher.MATCH_T]
        acc = None
        if strong:  # prefer the one under the correct parent
            strong.sort(key=lambda x: x.get("parent_id") != parent_id)
            acc = strong[0]
        name = loc["name"][:32]
        if acc is None:
            errors.append(f"{loc['name']}: no active CRM account matches")
            print(f"{name:32} {'-':10} {'-':6} {'':22} {'':24} MISSING")
            continue
        used.add(acc["id"])
        p_ok = acc.get("parent_id") == parent_id
        if not p_ok:
            errors.append(f"{loc['name']}: {acc['id']} parent {acc.get('parent_id')} != {parent_id}")
        if len(strong) > 1:
            warns.append(f"{loc['name']}: other active accounts still match: {[x['id'] for x in strong[1:]]}")
        chows = chow_old.get(acc["id"], [])
        for old in chows:  # SOP: old account keeps its parent and stays active for billing
            if old.get("parent_id") == parent_id and matcher.money(old.get("outstanding_ar")) > 0:
                errors.append(f"{old['id']}: CHOW-retired account was re-parented")
        dup = dupes_of.get(acc["id"], [])
        for d in dup:
            if str(d.get("status")).lower() != "inactive":
                errors.append(f"{d['id']}: duplicate_of_account set but status {d.get('status')!r}")
        d = matcher.diffs(loc, acc)
        status = "OK" if p_ok and not d else ("FIELDS " + ",".join(d) if p_ok else "WRONG PARENT")
        if d:
            warns.append(f"{loc['name']}: {acc['id']} fields differ from website: {sorted(d)}")
        print(f"{name:32} {acc['id']:10} {'ok' if p_ok else 'NO':6} "
              f"{','.join(o['id'] for o in chows) + ('->' + acc['id'] if chows else ''):22} "
              f"{','.join(x['id'] for x in dup) + (' (inactive)' if dup else ''):24} {status}")

    # Accounts that still look wrong: duplicates for a location but not linked, stale not flagged
    print("\nAccounts under Bellhaven not matched to any website location:")
    for x in accounts:
        if x["id"] in used or x["id"] in parent_ids or x.get("parent_id") not in parent_ids:
            continue
        st = x.get("status") or ""
        flagged = st in ("Needs Review", "Inactive") or x.get("duplicate_of_account")
        tag = "flagged" if flagged else "NOT FLAGGED"
        print(f"  {x['id']:10} {x.get('name','')[:34]:34} status={st!r:16} {tag}")
        if not flagged:
            warns.append(f"{x['id']}: under Bellhaven, not on website, status {st!r} (stale not flagged)")
    for x in accounts:
        if x.get("duplicate_of_account") and x["duplicate_of_account"] not in by_id:
            errors.append(f"{x['id']}: duplicate_of_account points at unknown {x['duplicate_of_account']}")
        if x.get("chow_current_account") and x["chow_current_account"] not in by_id:
            errors.append(f"{x['id']}: chow_current_account points at unknown {x['chow_current_account']}")

    print()
    for w in warns:
        print("WARN ", w)
    for e in errors:
        print("FAIL ", e)
    bad = errors or (a.strict and warns)
    print(f"\n{'SOP VIOLATIONS' if bad else 'END STATE OK'}: {len(errors)} errors, {len(warns)} warnings")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
