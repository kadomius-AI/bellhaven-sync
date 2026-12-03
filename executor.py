"""Apply approved proposals' payload actions against the CRM.

Resumable: if a proposal previously failed after some `create` steps succeeded, the stored
partial result (proposal['result']) is used on re-apply so already-created accounts are
reused instead of being created a second time.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

import store
from matcher import money as _num  # single money parser: handles "$1,200.00"

log = _LOG = logging.getLogger(__name__)

REF = "$ref:"


class ExecutionAborted(Exception):
    """An action could not be executed safely (guard refusal, bad reference, unknown op)."""


def chow_blocks_reparent(account: dict) -> bool:
    """CHOW SOP: an account with revenue>0 AND outstanding AR>0 must not be re-parented."""
    return _num(account.get("lifetime_revenue")) > 0 and _num(account.get("outstanding_ar")) > 0


def _resolve(v: Any, refs: dict[str, str]) -> Any:
    """Substitute "$ref:<name>" strings (recursively) with created account ids."""
    if isinstance(v, str) and v.startswith(REF):
        k = v[len(REF):]
        if k not in refs:
            raise ExecutionAborted(f"unresolved reference {v}")
        return refs[k]
    if isinstance(v, dict):
        return {k: _resolve(x, refs) for k, x in v.items()}
    if isinstance(v, list):
        return [_resolve(x, refs) for x in v]
    return v


def prior_steps(result: Any) -> dict[int, dict]:
    """Completed steps (creates with an id, and updates) from a stored failed result,
    keyed by action index. A successful or absent result yields {}."""
    if not isinstance(result, dict) or result.get("ok"):
        return {}
    return {e["i"]: e for e in result.get("log") or []
            if isinstance(e, dict) and isinstance(e.get("i"), int)
            and (e.get("op") == "update" or (e.get("op") == "create" and e.get("id") is not None))}


def prior_creates(result: Any) -> dict[int, dict]:
    """Completed create steps from a stored failed result, keyed by action index."""
    return {i: e for i, e in prior_steps(result).items() if e["op"] == "create"}


def expected_old_values(evidence: Any, account_id: str) -> dict[str, Any]:
    """Field values the reviewer saw when approving. Preferred source: evidence.old_values
    ({account_id: {field: old value}}, written by the matcher for every updated account).
    Fallback (older proposals): evidence.crm (the account snapshot)
    and evidence.diffs (field -> {crm, website}; address maps to the CRM street field).
    Only evidence about `account_id` is used; empty when evidence carries no old values."""
    if not isinstance(evidence, dict):
        return {}
    ov = evidence.get("old_values")
    if isinstance(ov, dict):  # matcher's explicit {account_id: {field: old value}} wins
        mine = ov.get(str(account_id), ov.get(account_id))
        if isinstance(mine, dict):
            return dict(mine)
    snap = evidence.get("crm")
    if not isinstance(snap, dict) or str(snap.get("id")) != str(account_id):
        return {}
    old = dict(snap)
    try:
        from matcher import CRM_WRITE_FIELD
    except ImportError:  # pragma: no cover
        CRM_WRITE_FIELD = {}
    for k, d in (evidence.get("diffs") or {}).items():
        if isinstance(d, dict) and "crm" in d:
            old.setdefault(CRM_WRITE_FIELD.get(k, k), d["crm"])
    return old


def check_not_stale(current: dict, fields: dict, expected: dict) -> None:
    """Abort if a field about to change no longer holds the value recorded at proposal time
    (someone edited the CRM after the proposal). Volatile fields (note) and fields already at
    the target value are ignored."""
    for f, new in fields.items():
        if f in store.VOLATILE_FIELDS or f not in expected:
            continue
        cur = current.get(f)
        if cur != new and cur != expected[f]:
            raise ExecutionAborted(f"stale proposal - account {current.get('id')} field {f!r} is now {cur!r}, "
                                   f"was {expected[f]!r} when proposed; re-run pipeline")


def run_actions(client: Any, actions: list[dict], refs: dict | None = None, log: list | None = None,
                resume: dict[int, dict] | None = None, evidence: Any = None) -> dict:
    """Run actions in order. refs/log are mutated in place so a caller still has the
    completed steps (incl. created account ids) if a later step raises.
    `resume` maps action index -> prior log entry (see prior_steps); those steps are not re-sent.
    Every update re-reads the account first: CHOW guard on parent changes, plus the
    stale-approval guard when `evidence` carries the old values."""
    refs = {} if refs is None else refs
    log_ = [] if log is None else log
    resume = resume or {}
    for i, a in enumerate(actions):
        op = a.get("op")
        if op == "create" and i in resume:
            prev = resume[i]
            if a.get("ref"):
                refs[a["ref"]] = prev["id"]
            log_.append({"i": i, "op": "create", "ref": a.get("ref"), "id": prev["id"], "reused": True})
            _LOG.info("reusing previously created account", extra={"i": i, "id": prev["id"]})
            continue
        if op == "update" and i in resume:
            log_.append(dict(resume[i], reused=True))
            continue
        fields = _resolve(a.get("fields") or {}, refs)
        if op == "create":
            res = client.create_account(fields)
            if a.get("ref"):
                refs[a["ref"]] = res["id"]
            log_.append({"i": i, "op": "create", "ref": a.get("ref"), "id": res["id"]})
        elif op == "update":
            aid = _resolve(a["account_id"], refs)
            cur = client.get_account(aid)
            check_not_stale(cur, fields, expected_old_values(evidence, aid))
            if "parent_id" in fields:
                if cur.get("parent_id") != fields["parent_id"] and chow_blocks_reparent(cur):
                    raise ExecutionAborted(
                        f"CHOW guard: account {aid} has lifetime_revenue={cur.get('lifetime_revenue')} "
                        f"and outstanding_ar={cur.get('outstanding_ar')}; re-parent refused")
            client.update_account(aid, fields)
            log_.append({"i": i, "op": "update", "id": aid, "fields": fields})
        else:
            raise ExecutionAborted(f"unknown op {op!r} at action {i}")
    return {"refs": refs, "log": log_}


def apply_proposal(client: Any, proposal: dict, conn: sqlite3.Connection | None = None) -> dict:
    """Execute proposal['payload'] (list of actions, or {'actions': [...]}) in order.
    Creates recorded in a prior failed result are reused (see module doc).
    If conn given, marks proposal applied/failed with result. Returns result dict."""
    payload = proposal["payload"]
    actions = payload.get("actions", []) if isinstance(payload, dict) else payload
    resume = prior_steps(proposal.get("result"))
    refs: dict[str, str] = {}
    steps: list[dict] = []
    try:
        run_actions(client, actions, refs, steps, resume=resume, evidence=proposal.get("evidence"))
        result, status = {"ok": True, "refs": refs, "log": steps}, "applied"
        log.info("proposal applied", extra={"proposal_id": proposal.get("id"), "steps": len(steps)})
    except Exception as e:  # noqa: BLE001 - record any failure, keep completed steps for audit/repair
        result, status = {"ok": False, "error": f"{type(e).__name__}: {e}",
                          "partial": bool(steps), "refs": refs, "log": steps}, "failed"
        log.warning("proposal failed", extra={"proposal_id": proposal.get("id"), "error": result["error"]})
    if resume:
        result["resumed"] = True
    if conn is not None:
        store.set_status(conn, proposal["id"], status, result=result)
    return result
