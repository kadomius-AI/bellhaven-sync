"""SQLite proposal/run state (data/state.db)."""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.environ.get("BH_STATE_DB", "data/state.db")
STATUSES = ("pending", "approved", "rejected", "applied", "failed", "superseded")
# Statuses that block re-proposal of the same (kind, location_key, account_id).
# 'failed' is deliberately NOT here: a failed apply (e.g. CHOW guard refusal) must be re-proposable.
DECIDED = ("approved", "rejected", "applied")
REOPENABLE = ("failed", "superseded")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path=None):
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


def _canon(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), default=str)


VOLATILE_FIELDS = ("note",)


def _stable_payload(payload):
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


def proposal_id(kind, target, payload):
    """Deterministic id from stable inputs only: kind, account id or location key, and the
    payload with notes stripped (scores/evidence are never hashed)."""
    h = hashlib.sha256(_canon([kind, str(target or ""), _stable_payload(payload)]).encode()).hexdigest()
    return h[:16]


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("payload", "evidence", "result"):
        v = d.pop(k + "_json")
        d[k] = json.loads(v) if v else None
    return d


def upsert_proposal(conn, p):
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


def get_proposal(conn, pid):
    return _row(conn.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone())


def list_proposals(conn, status=None):
    if status:
        rows = conn.execute("SELECT * FROM proposals WHERE status=? ORDER BY created_at, id", (status,))
    else:
        rows = conn.execute("SELECT * FROM proposals ORDER BY created_at, id")
    return [_row(r) for r in rows]


def set_status(conn, pid, status, decided_by=None, result=None):
    if status not in STATUSES:
        raise ValueError(f"bad status {status}")
    sets, args = ["status=?"], [status]
    if status in ("approved", "rejected"):
        sets += ["decided_at=?", "decided_by=?"]
        args += [_now(), decided_by]
    if result is not None:
        sets.append("result_json=?")
        args.append(_canon(result))
    cur = conn.execute(f"UPDATE proposals SET {','.join(sets)} WHERE id=?", (*args, pid))
    conn.commit()
    if cur.rowcount == 0:
        raise KeyError(pid)


def claim_for_apply(conn, pid, decided_by=None):
    """Atomically move pending -> approved. Returns True only for the one caller that won."""
    cur = conn.execute("UPDATE proposals SET status='approved', decided_at=?, decided_by=? "
                       "WHERE id=? AND status='pending'", (_now(), decided_by, pid))
    conn.commit()
    return cur.rowcount == 1


def supersede_missing(conn, current_ids):
    """Mark pending proposals not produced by the current run as superseded
    (the underlying data now match, or the proposal changed shape). Returns count."""
    ids = list(current_ids)
    q = "UPDATE proposals SET status='superseded', decided_at=?, decided_by='pipeline' WHERE status='pending'"
    if ids:
        q += " AND id NOT IN (%s)" % ",".join("?" * len(ids))
    cur = conn.execute(q, (_now(), *ids))
    conn.commit()
    return cur.rowcount


def start_run(conn):
    cur = conn.execute("INSERT INTO runs(started_at,status) VALUES(?, 'running')", (_now(),))
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id, status="ok", stats=None, error=None):
    conn.execute("UPDATE runs SET finished_at=?, status=?, stats_json=?, error=? WHERE id=?",
                 (_now(), status, _canon(stats), error, run_id))
    conn.commit()


def last_ok_stats(conn):
    r = conn.execute("SELECT stats_json FROM runs WHERE status='ok' AND stats_json IS NOT NULL "
                     "ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(r["stats_json"]) if r and r["stats_json"] else None


def list_runs(conn, limit=20):
    return [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]
