"""SQLite proposal/run state (data/state.db)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

DB_PATH = os.environ.get("BH_STATE_DB", "data/state.db")
STATUSES = ("pending", "approved", "applying", "rejected", "applied", "failed", "superseded")
# "applying": claimed, CRM calls in flight. "approved" is a legacy alias kept for compatibility.
# Statuses that block re-proposal of the same (kind, location_key, account_id).
# 'failed' is deliberately NOT here: a failed apply (e.g. CHOW guard refusal) must be re-proposable.
DECIDED = ("approved", "applying", "rejected", "applied")
STUCK_AFTER_MINUTES = 10
REOPENABLE = ("failed", "superseded")


def _now() -> str:
    """UTC timestamp, ISO-8601 seconds."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    """Open (creating if needed) the state DB with the schema applied."""
    path = path or DB_PATH
    if path != ":memory:":
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS proposals(
      id TEXT PRIMARY KEY, kind TEXT NOT NULL, location_key TEXT, account_id TEXT,
      payload_json TEXT NOT NULL, evidence_json TEXT, confidence REAL,
      status TEXT NOT NULL DEFAULT 'pending', created_at TEXT, decided_at TEXT,
      decided_by TEXT, result_json TEXT);
    CREATE INDEX IF NOT EXISTS ix_prop_key ON proposals(kind, location_key, account_id);
    CREATE TABLE IF NOT EXISTS runs(
      id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT,
      status TEXT, stats_json TEXT, error TEXT);
    """)
    return c


def _canon(x: Any) -> str:
    """Canonical JSON (sorted keys, compact)."""
    return json.dumps(x, sort_keys=True, separators=(",", ":"), default=str)


VOLATILE_FIELDS = ("note",)


def _stable_payload(payload: Any) -> Any:
    """Payload with free-text/volatile fields (notes embedding AR, scores, dates) removed."""
    if isinstance(payload, dict):
        payload = payload.get("actions", payload)
    if not isinstance(payload, list):
        return payload
    out = []
    for a in payload:
        if isinstance(a, dict) and isinstance(a.get("fields"), dict):
            a = dict(a)
            a["fields"] = {k: v for k, v in a["fields"].items() if k not in VOLATILE_FIELDS}
        out.append(a)
    return out


def proposal_id(kind: str, target: str | None, payload: Any) -> str:
    """Deterministic id from stable inputs only: kind, account id or location key, and the
    payload with notes stripped (scores/evidence are never hashed)."""
    h = hashlib.sha256(_canon([kind, str(target or ""), _stable_payload(payload)]).encode()).hexdigest()
    return h[:16]


def _row(r: sqlite3.Row | None) -> dict | None:
    """Row -> dict with *_json columns decoded."""
    if r is None:
        return None
    d = dict(r)
    for k in ("payload", "evidence", "result"):
        v = d.pop(k + "_json")
        d[k] = json.loads(v) if v else None
    return d


def upsert_proposal(conn: sqlite3.Connection, p: dict) -> tuple[str, bool]:
    """Insert proposal dict (kind, location_key, account_id, payload, evidence, confidence).
    Skips if same id exists OR an approved/applied/rejected row exists for the same
    (kind, location_key, account_id). A same-id row that is failed/superseded is reopened
    to pending (counts as inserted). Returns (id, inserted: bool)."""
    target = p.get("account_id") or p.get("location_key")
    pid = p.get("id") or proposal_id(p["kind"], target, p["payload"])
    evidence = p.get("evidence")
    if p.get("summary") and isinstance(evidence, dict):
        evidence = dict(evidence, summary=p["summary"])
    q = ("SELECT 1 FROM proposals WHERE kind=? AND IFNULL(location_key,'')=IFNULL(?,'') "
         "AND IFNULL(account_id,'')=IFNULL(?,'') AND status IN (%s)" % ",".join("?" * len(DECIDED)))
    blocked = conn.execute(q, (p["kind"], p.get("location_key"), p.get("account_id"), *DECIDED)).fetchone()
    row = conn.execute("SELECT status FROM proposals WHERE id=?", (pid,)).fetchone()
    if row:
        if row["status"] in REOPENABLE and not blocked:
            conn.execute("UPDATE proposals SET status='pending', decided_at=NULL, decided_by=NULL, "
                         "payload_json=?, evidence_json=?, confidence=? WHERE id=?",
                         (_canon(p["payload"]), _canon(evidence), p.get("confidence"), pid))
            conn.commit()
            return pid, True
        return pid, False
    if blocked:
        return pid, False
    conn.execute(
        "INSERT INTO proposals(id,kind,location_key,account_id,payload_json,evidence_json,"
        "confidence,status,created_at) VALUES(?,?,?,?,?,?,?,'pending',?)",
        (pid, p["kind"], p.get("location_key"), p.get("account_id"), _canon(p["payload"]),
         _canon(evidence), p.get("confidence"), _now()))
    conn.commit()
    return pid, True


def get_proposal(conn: sqlite3.Connection, pid: str) -> dict | None:
    """One proposal by id, or None."""
    return _row(conn.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone())


def list_proposals(conn: sqlite3.Connection, status: str | None = None) -> list[dict]:
    """All proposals (optionally with one status), oldest first."""
    if status:
        rows = conn.execute("SELECT * FROM proposals WHERE status=? ORDER BY created_at, id", (status,))
    else:
        rows = conn.execute("SELECT * FROM proposals ORDER BY created_at, id")
    return [_row(r) for r in rows]


def set_status(conn: sqlite3.Connection, pid: str, status: str, decided_by: str | None = None,
               result: Any = None) -> None:
    """Set status (and result). Terminal states approved/rejected/applied/failed stamp decided_at;
    decided_by is overwritten only when given (keeps the approver on applied/failed).
    Raises KeyError for an unknown id."""
    if status not in STATUSES:
        raise ValueError(f"bad status {status}")
    sets, args = ["status=?"], [status]
    if status in ("approved", "applying", "rejected", "applied", "failed"):
        sets.append("decided_at=?")
        args.append(_now())
        if decided_by is not None or status in ("approved", "applying", "rejected"):
            sets.append("decided_by=?")
            args.append(decided_by)
    if result is not None:
        sets.append("result_json=?")
        args.append(_canon(result))
    cur = conn.execute(f"UPDATE proposals SET {','.join(sets)} WHERE id=?", (*args, pid))
    conn.commit()
    if cur.rowcount == 0:
        raise KeyError(pid)


def claim_for_apply(conn: sqlite3.Connection, pid: str, decided_by: str | None = None) -> bool:
    """Atomically move pending -> applying (timestamped). True only for the one caller that won."""
    cur = conn.execute("UPDATE proposals SET status='applying', decided_at=?, decided_by=? "
                       "WHERE id=? AND status='pending'", (_now(), decided_by, pid))
    conn.commit()
    return cur.rowcount == 1


def recover_stuck(conn: sqlite3.Connection, minutes: int = STUCK_AFTER_MINUTES) -> list[str]:
    """Mark approved/applying rows older than `minutes` (process died mid-apply) as failed and
    retryable, so they surface in the queue and can be re-proposed. Returns their ids."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    rows = conn.execute("SELECT id, result_json FROM proposals WHERE status IN ('approved','applying') "
                        "AND IFNULL(decided_at,'') < ?", (cutoff,)).fetchall()
    for r in rows:
        prev = json.loads(r["result_json"]) if r["result_json"] else {}
        res = dict(prev or {}, ok=False, retryable=True,
                   error=f"stuck in applying > {minutes} min (process died?) - verify in CRM before retrying")
        conn.execute("UPDATE proposals SET status='failed', result_json=? WHERE id=?", (_canon(res), r["id"]))
    conn.commit()
    return [r["id"] for r in rows]


def supersede_missing(conn: sqlite3.Connection, current_ids: Iterable[str]) -> int:
    """Mark pending proposals not produced by the current run as superseded
    (the underlying data now match, or the proposal changed shape). Returns count."""
    ids = list(current_ids)
    q = "UPDATE proposals SET status='superseded', decided_at=?, decided_by='pipeline' WHERE status='pending'"
    if ids:
        q += " AND id NOT IN (%s)" % ",".join("?" * len(ids))
    cur = conn.execute(q, (_now(), *ids))
    conn.commit()
    return cur.rowcount


def start_run(conn: sqlite3.Connection) -> int:
    """Insert a running run row; returns its id."""
    cur = conn.execute("INSERT INTO runs(started_at,status) VALUES(?, 'running')", (_now(),))
    conn.commit()
    return cur.lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, status: str = "ok", stats: dict | None = None,
               error: str | None = None) -> None:
    """Close a run with status, stats and optional error text."""
    conn.execute("UPDATE runs SET finished_at=?, status=?, stats_json=?, error=? WHERE id=?",
                 (_now(), status, _canon(stats), error, run_id))
    conn.commit()


def last_ok_stats(conn: sqlite3.Connection) -> dict | None:
    """Stats of the most recent successful run, if any."""
    r = conn.execute("SELECT stats_json FROM runs WHERE status='ok' AND stats_json IS NOT NULL "
                     "ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(r["stats_json"]) if r and r["stats_json"] else None


def list_runs(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    """Most recent runs first."""
    return [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]
