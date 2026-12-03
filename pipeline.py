"""Daily reconciliation pipeline: scrape -> snapshot CRM -> propose -> store.

Usage:
  python pipeline.py            full run (writes data/state.db + CRM snapshot)
  python pipeline.py --dry-run  scrape + snapshot-in-memory + match; no file/DB writes
  python pipeline.py --check    verify token via GET /me and print one raw account

Read-only with respect to the CRM. Changes are applied only by executor.py after a
human approves proposals in the review app.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import matcher  # noqa: E402
import store  # noqa: E402

# Fields the matcher / CHOW SOP depend on. Fail loudly if the live CRM names them differently.
REQUIRED_ACCOUNT_FIELDS = ("id", "name", "parent_id", "lifetime_revenue", "outstanding_ar")
# Scrape sanity guard: a markup change or outage that yields few/no cards must not turn into
# "every child is stale" + "supersede every pending proposal".
MIN_LOCATIONS = int(os.environ.get("BH_MIN_LOCATIONS", "10"))
MIN_RATIO_OF_LAST = 0.5


class ScrapeGuardError(RuntimeError):
    pass


def check_scrape(n: int, last_count: int | None, min_locations: int = MIN_LOCATIONS) -> None:
    if n < min_locations:
        raise ScrapeGuardError(f"Scrape returned {n} locations (< {min_locations}); aborting, nothing stored")
    if last_count and n < MIN_RATIO_OF_LAST * last_count:
        raise ScrapeGuardError(f"Scrape returned {n} locations, < {MIN_RATIO_OF_LAST:.0%} of last successful "
                               f"run ({last_count}); aborting, nothing stored or superseded")


from crm_client import site_base  # noqa: E402  (BH_BASE_URL = site root, single source of truth)


def make_client(token: str | None = None):
    from crm_client import CRMClient
    token = token or os.environ.get("BH_TOKEN")
    if not token:
        raise SystemExit("BH_TOKEN is not set")
    return CRMClient(site_base(), token)  # client appends /api/v1


def check_fields(accounts: list[dict], out=sys.stdout) -> None:
    if not accounts:
        print("WARNING: CRM returned 0 accounts", file=out)
        return
    keys = set().union(*(a.keys() for a in accounts))
    missing = [f for f in REQUIRED_ACCOUNT_FIELDS if f not in keys]
    if missing:
        raise SystemExit(f"CRM accounts are missing expected fields {missing}; present: {sorted(keys)}. "
                         "Update matcher.ALIASES / CRM_WRITE_FIELD before running again.")


def run(*, dry_run: bool = False, db_path: str | None = None, crm=None, locations=None,
        out=sys.stdout, min_locations: int = MIN_LOCATIONS) -> dict:
    """One reconciliation pass. `crm` and `locations` may be injected (tests / offline demo).
    Aborts (raises, run logged as error, nothing upserted or superseded) on a suspicious scrape
    or when no Bellhaven parent account is found."""
    if locations is None:
        from bellhaven.scraper import scrape_locations
        locations = scrape_locations(site_base())
    conn = None if dry_run else store.connect(db_path)
    run_id = None if conn is None else store.start_run(conn)
    counts = {"locations": len(locations)}
    try:
        last = (store.last_ok_stats(conn) or {}).get("locations") if conn else None
        check_scrape(len(locations), last, min_locations)
        crm = crm or make_client()
        accounts = crm.list_accounts()
        check_fields(accounts, out)
        counts["accounts"] = len(accounts)
        # confident_match is informational (empty payload): not stored
        proposals = [p for p in matcher.build_proposals(locations, accounts) if p.get("payload")]
        counts.update(proposals=len(proposals), by_kind=dict(Counter(p["kind"] for p in proposals)),
                      new=0, already_known=0, superseded=0)
        if conn is not None:
            # snapshot from the same fetch the matcher sees
            snap = ROOT / "data" / "snapshots" / time.strftime("crm-%Y%m%dT%H%M%SZ.json", time.gmtime())
            snap.parent.mkdir(parents=True, exist_ok=True)
            snap.write_text(json.dumps({"count": len(accounts), "accounts": accounts}, indent=2, default=str))
            ids = []
            for p in proposals:
                pid, inserted = store.upsert_proposal(conn, p)
                ids.append(pid)
                counts["new" if inserted else "already_known"] += 1
            counts["superseded"] = store.supersede_missing(conn, ids)
            store.finish_run(conn, run_id, "ok", counts)
    except BaseException as e:
        if conn is not None:
            store.finish_run(conn, run_id, "error", counts, f"{type(e).__name__}: {e}")
        raise
    finally:
        if conn is not None:
            conn.close()

    if dry_run:
        print(f"[dry-run] {len(proposals)} actionable proposals; no DB, snapshot or CRM writes", file=out)
    print(f"Locations scraped: {counts['locations']}   CRM accounts: {counts['accounts']}", file=out)
    print(f"Proposals: {counts['proposals']}  {counts['by_kind']}", file=out)
    if not dry_run:
        print(f"  new: {counts['new']}  already proposed/decided: {counts['already_known']}  "
              f"superseded: {counts['superseded']}", file=out)
    print("CRM writes: 0 (approve in review app to apply)", file=out)
    return counts


def check(out=sys.stdout) -> int:
    crm = make_client()
    print("GET /me ->", json.dumps(crm._req("GET", "/me"), default=str), file=out)
    data = crm._req("GET", "/accounts", params={"page": 1, "page_size": 1})
    items, _ = crm._items(data)
    if items:
        print("First raw CRM account record (confirm field names):", file=out)
        print(json.dumps(items[0], indent=2, default=str), file=out)
    check_fields(items, out)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Bellhaven website <-> CRM reconciliation")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true", help="verify token and show one account")
    ap.add_argument("--db", default=None, help="sqlite path (default data/state.db or BH_STATE_DB)")
    a = ap.parse_args(argv)
    if a.check:
        return check()
    run(dry_run=a.dry_run, db_path=a.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
