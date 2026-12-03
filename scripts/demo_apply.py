"""Demo helper: approve+apply pending proposals via the executor (same path as the review app).

Usage: python scripts/demo_apply.py [--kinds reparent,duplicate,...] [--all] [--list]
Uses BH_STATE_DB / BH_BASE_URL / BH_TOKEN like the rest of the tooling.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import executor  # noqa: E402
import store  # noqa: E402
from crm_client import CRMClient, site_base  # noqa: E402


def _summary(p):
    return str((p.get('evidence') or {}).get('summary') or p.get('account_id') or p.get('location_key'))[:90]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--kinds", default="field_fix,reparent,duplicate,new_account,stale,parent_conflict")
    ap.add_argument("--skip-kinds", default="needs_review", help="never auto-apply these")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    kinds, skip = set(a.kinds.split(",")), set(a.skip_kinds.split(","))
    conn = store.connect()
    client = CRMClient(site_base())
    pending = store.list_proposals(conn, "pending")
    ok = fail = 0
    for p in pending:
        if a.list or p["kind"] not in kinds or p["kind"] in skip:
            print(f"  skip  {p['kind']:15} {_summary(p)}")
            continue
        if not store.claim_for_apply(conn, p["id"], decided_by="demo_apply"):
            continue
        p = store.get_proposal(conn, p["id"])
        r = executor.apply_proposal(client, p, conn)
        ok += r["ok"]
        fail += not r["ok"]
        print(f"  {'APPLY' if r['ok'] else 'FAIL '} {p['kind']:15} {_summary(p)}"
              + ("" if r["ok"] else "\n        " + json.dumps(r.get("error"))))
    print(f"applied {ok}, failed {fail}")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
