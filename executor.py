"""Apply approved proposals' payload actions against the CRM."""
import store
from matcher import money as _num  # single money parser: handles "$1,200.00"

REF = "$ref:"


class ExecutionAborted(Exception):
    pass


def chow_blocks_reparent(account):
    """CHOW SOP: an account with revenue>0 AND outstanding AR>0 must not be re-parented."""
    return _num(account.get("lifetime_revenue")) > 0 and _num(account.get("outstanding_ar")) > 0


def _resolve(v, refs):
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


def run_actions(client, actions, refs=None, log=None):
    """Run actions in order. refs/log are mutated in place so a caller still has the
    completed steps (incl. created account ids) if a later step raises."""
    refs = {} if refs is None else refs
    log = [] if log is None else log
    for i, a in enumerate(actions):
        op = a.get("op")
        fields = _resolve(a.get("fields") or {}, refs)
        if op == "create":
            res = client.create_account(fields)
            if a.get("ref"):
                refs[a["ref"]] = res["id"]
            log.append({"i": i, "op": "create", "ref": a.get("ref"), "id": res["id"]})
        elif op == "update":
            aid = _resolve(a["account_id"], refs)
            if "parent_id" in fields:
                cur = client.get_account(aid)
                if cur.get("parent_id") != fields["parent_id"] and chow_blocks_reparent(cur):
                    raise ExecutionAborted(
                        f"CHOW guard: account {aid} has lifetime_revenue={cur.get('lifetime_revenue')} "
                        f"and outstanding_ar={cur.get('outstanding_ar')}; re-parent refused")
            client.update_account(aid, fields)
            log.append({"i": i, "op": "update", "id": aid, "fields": fields})
        else:
            raise ExecutionAborted(f"unknown op {op!r} at action {i}")
    return {"refs": refs, "log": log}


def apply_proposal(client, proposal, conn=None):
    """Execute proposal['payload'] (list of actions, or {'actions': [...]}) in order.
    If conn given, marks proposal applied/failed with result. Returns result dict."""
    payload = proposal["payload"]
    actions = payload.get("actions", []) if isinstance(payload, dict) else payload
    refs, log = {}, []
    try:
        run_actions(client, actions, refs, log)
        result, status = {"ok": True, "refs": refs, "log": log}, "applied"
    except Exception as e:  # noqa: BLE001 - record any failure, keep completed steps for audit/repair
        result, status = {"ok": False, "error": f"{type(e).__name__}: {e}",
                          "partial": bool(log), "refs": refs, "log": log}, "failed"
    if conn is not None:
        store.set_status(conn, proposal["id"], status, result=result)
    return result
