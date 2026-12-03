"""Bellhaven CRM reconciliation review app.  Run: python -m app.server  (port 5050)

Nothing writes to the CRM except POST /proposal/<id>/approve (CSRF-checked,
single-apply guarded)."""
import hmac, json, os, secrets, sys, threading, traceback
from datetime import datetime, timezone
from flask import Flask, request, redirect, url_for, abort, render_template_string, session, flash
from markupsafe import escape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from crm_client import site_base  # BH_BASE_URL = site root (client appends /api/v1)
CRM_BASE = site_base()
# Account deep-link pattern for the CRM browser; override if the real one differs.
CRM_ACCOUNT_URL = os.environ.get("BH_CRM_ACCOUNT_URL", CRM_BASE + "/accounts/{account_id}")

CHOW_SOP = ("If the account has revenue history (lifetime_revenue > 0) AND outstanding AR > 0, billing needs "
            "the old account preserved: do NOT change its parent. Leave it exactly as is, create a new account for "
            "the facility under the correct parent, and set chow_current_account on the OLD account to the new "
            "account's id. Otherwise re-parent the existing account directly.")


def _loads(v):
    if v is None or v == "":
        return {}
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return {"raw": v}


MONEY_KEYS = ("lifetime_revenue", "outstanding_ar")


def is_chow(actions):
    """CHOW = a create plus an update that sets chow_current_account (matcher's CHOW payload)."""
    acts = [a for a in actions if isinstance(a, dict)]
    return (any(a.get("op") == "create" for a in acts) and
            any("chow_current_account" in (a.get("fields") or {}) for a in acts))


def normalize(p):
    """Proposal row -> template dict. Evidence contract (matcher.py): website, crm (dict, or list
    for duplicate), scores, diffs {field: {crm, website}}, reasoning; payload is a list of actions."""
    d = dict(p)
    d["payload"] = _loads(d.pop("payload_json", d.get("payload")))
    d["evidence"] = _loads(d.pop("evidence_json", d.get("evidence")))
    d["result"] = _loads(d.pop("result_json", d.get("result")))
    ev = d["evidence"] if isinstance(d["evidence"], dict) else {}
    d["summary"] = d.get("summary") or ev.get("summary") or ""
    d["website"] = ev.get("website") or {}
    d["crm"] = ev.get("crm") or {}
    diffs = ev.get("diffs") or {}
    d["diffs"] = [{"field": k, **v} for k, v in diffs.items()] if isinstance(diffs, dict) else []
    d["diff_fields"] = set(diffs) if isinstance(diffs, dict) else set()
    d["scores"] = ev.get("scores") or {}
    d["reasoning"] = ev.get("reasoning") or ""
    d["actions"] = d["payload"] if isinstance(d["payload"], list) else []
    try:
        d["confidence"] = float(d["confidence"]) if d.get("confidence") is not None else None
    except (TypeError, ValueError):
        d["confidence"] = None
    d["status"] = d.get("status") or "pending"
    d["kind"] = d.get("kind") or "unknown"
    d["is_chow"] = is_chow(d["actions"])
    crms = d["crm"] if isinstance(d["crm"], list) else [d["crm"]]
    d["money"] = {}
    for c in crms:
        if isinstance(c, dict):
            pre = f"crm[{c.get('id')}]." if len(crms) > 1 else "crm."
            for k in MONEY_KEYS:
                d["money"][pre + k] = c.get(k)
    d["crm_url"] = CRM_ACCOUNT_URL.format(account_id=d["account_id"]) if d.get("account_id") else None
    return d


KIND_INFO = {  # kind -> (label, colour class, one-line meaning)
    "field_fix": ("Field fix", "k-fix", "CRM fields are out of date vs. the website"),
    "reparent": ("Re-parent / CHOW", "k-chow", "Account sits under the wrong parent"),
    "duplicate": ("Duplicate", "k-dup", "Several CRM accounts for one location"),
    "new_account": ("New account", "k-new", "Website location missing from the CRM"),
    "stale": ("Stale", "k-stale", "CRM account no longer on the website"),
    "needs_review": ("Needs review", "k-rev", "Low-confidence match, flag for a human"),
    "parent_conflict": ("Parent conflict", "k-par", "More than one Bellhaven parent candidate"),
    "confident_match": ("Match", "k-ok", "Exact match, nothing to change"),
}
from store import DECIDED  # noqa: E402  single source of truth: statuses that block re-proposal
STATUSES = ["pending", "applying", "approved", "applied", "failed", "rejected", "superseded"]
# History lists every decided row plus failed applies (failed is retryable, so not in DECIDED).
HISTORY_STATUSES = tuple(DECIDED) + ("failed",)


def money(v):
    try:
        return float(str(v or 0).replace("$", "").replace(",", ""))
    except ValueError:
        return 0.0


def fmt_money(v):
    return "-" if v is None or v == "" else f"${money(v):,.2f}"


def _crm_by_id(p):
    crms = p["crm"] if isinstance(p["crm"], list) else [p["crm"]]
    return {str(c.get("id")): c for c in crms if isinstance(c, dict) and c.get("id") is not None}


def change_tables(p):
    """Per-account before/after rows for every action ('what will change')."""
    by_id, out = _crm_by_id(p), []
    for a in p["actions"]:
        if not isinstance(a, dict):
            continue
        fields = a.get("fields") or {}
        if a.get("op") == "create":
            out.append({"title": "New account" + (f" (ref {a['ref']})" if a.get("ref") else ""), "account_id": None,
                        "rows": [{"field": k, "before": None, "after": v, "changed": True} for k, v in fields.items()]})
        else:
            aid = str(a.get("account_id"))
            cur = by_id.get(aid, {})
            rows = []
            for k, v in fields.items():
                before = cur.get(k) if cur else None
                rows.append({"field": k, "before": before, "after": v, "changed": str(before) != str(v)})
            out.append({"title": f"Account {aid}" + (f" — {cur.get('name')}" if cur.get("name") else ""),
                        "account_id": aid, "url": CRM_ACCOUNT_URL.format(account_id=aid), "rows": rows})
    return out


def chow_panel(p):
    """For re-parent proposals: revenue, AR and which SOP branch applies, with the reason."""
    if p["kind"] != "reparent" and not p["is_chow"]:
        return None
    crm = p["crm"] if isinstance(p["crm"], dict) else {}
    rev, ar = money(crm.get("lifetime_revenue")), money(crm.get("outstanding_ar"))
    preserve = rev > 0 and ar > 0
    return {"rev": fmt_money(crm.get("lifetime_revenue")), "ar": fmt_money(crm.get("outstanding_ar")),
            "rev_ok": rev > 0, "ar_ok": ar > 0, "preserve": preserve,
            "from_parent": crm.get("parent_id"), "to_parent": p["evidence"].get("parent_account_id") if isinstance(p["evidence"], dict) else None,
            "branch": ("Branch A: preserve old account (CHOW)" if preserve else "Branch B: re-parent in place"),
            "why": (f"Revenue {fmt_money(rev)} > 0 AND open AR {fmt_money(ar)} > 0, so billing needs the old account kept: "
                    "its parent is NOT changed; a new account is created under the correct parent and the old one gets "
                    "chow_current_account -> new id." if preserve else
                    "Revenue and AR are not both > 0, so nothing ties billing to the old record: the existing account is "
                    "moved to the correct parent directly."),
            "consistent": preserve == p["is_chow"]}


def reasoning_list(p):
    r = p["reasoning"]
    if isinstance(r, list):
        return [str(x) for x in r]
    parts = [s.strip() for s in str(r or "").replace("; ", "\n").replace(". ", ".\n").split("\n")]
    return [s for s in parts if s]


def describe_action(a):
    """Readable one-line step; keeps the HTTP verb for reviewers who know the API."""
    if not isinstance(a, dict):
        return str(a)
    f = a.get("fields") or {}
    if a.get("op") == "create":
        s = f"Create account '{f.get('name', '?')}'"
        if f.get("parent_id"):
            s += f" under parent {f['parent_id']}"
        return s + " — [create] POST /accounts" + (f" (ref {a['ref']})" if a.get("ref") else "")
    if a.get("op") == "update":
        bits = []
        for k, v in f.items():
            if k == "note":
                continue
            if isinstance(v, str) and v.startswith("$ref:"):
                v = f"id of new account ({v[5:]})"
            bits.append(f"{k} → {v}")
        s = f"Update account {a.get('account_id')}: " + (", ".join(bits) if bits else "add note")
        return s + f" — [update] PATCH /accounts/{a.get('account_id')}"
    return str(a.get("op") or "action")


def action_body(a):
    if not isinstance(a, dict) or not a.get("fields"):
        return None
    return json.dumps(a["fields"], indent=2, default=str)


def result_info(p):
    """Short human result line + CRM links to touched / created accounts."""
    r = p["result"] if isinstance(p["result"], dict) else {}
    links = []
    if p.get("account_id"):
        links.append((str(p["account_id"]), CRM_ACCOUNT_URL.format(account_id=p["account_id"])))
    for ref, nid in (r.get("refs") or {}).items() if isinstance(r.get("refs"), dict) else []:
        links.append((f"{nid} (new, {ref})", CRM_ACCOUNT_URL.format(account_id=nid)))
    for a in p["actions"]:
        if isinstance(a, dict) and a.get("account_id") and str(a["account_id"]) not in {l[0] for l in links}:
            links.append((str(a["account_id"]), CRM_ACCOUNT_URL.format(account_id=a["account_id"])))
    if p["status"] == "rejected":
        line = "Rejected: " + str(r.get("reject_reason", ""))
    elif r.get("error"):
        line = "Error: " + str(r["error"])
    elif p["status"] == "applied":
        line = f"Applied {len(r.get('log') or []) or len(p['actions'])} step(s) to the CRM"
    else:
        line = p["status"]
    return {"line": line, "note": r.get("reviewer_note") or r.get("reject_reason") or "", "links": links}


CSS = r"""
:root{--bg:#f6f7fb;--surface:#fff;--surface-2:#f9fafc;--border:#e6e8ef;--border-strong:#d5d9e3;--text:#0f172a;--text-2:#475569;--text-3:#64748b;
--accent:#4f46e5;--accent-2:#4338ca;--accent-soft:#eef2ff;--ok:#15803d;--ok-soft:#dcfce7;--bad:#b91c1c;--bad-soft:#fee2e2;--warn:#a16207;--warn-soft:#fef3c7;
--radius:14px;--radius-sm:8px;--shadow:0 1px 2px rgba(15,23,42,.04),0 4px 16px rgba(15,23,42,.06);--shadow-lg:0 10px 30px rgba(15,23,42,.10);
--font:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
--mono:ui-monospace,SFMono-Regular,"JetBrains Mono",Menlo,Consolas,monospace;
--k-fix:#2563eb;--k-chow:#d97706;--k-dup:#7c3aed;--k-new:#059669;--k-stale:#64748b;--k-rev:#ea580c;--k-par:#dc2626;--k-ok:#16a34a;--k-unknown:#64748b}
@media (prefers-color-scheme:dark){:root{--bg:#0b1020;--surface:#121829;--surface-2:#0f1424;--border:#232b42;--border-strong:#2f3852;--text:#e6e9f2;--text-2:#b4bccf;--text-3:#8b94a9;
--accent:#818cf8;--accent-2:#a5b4fc;--accent-soft:#1e2346;--ok:#4ade80;--ok-soft:#10301f;--bad:#f87171;--bad-soft:#3a1517;--warn:#fbbf24;--warn-soft:#3a2a0b;
--shadow:0 1px 2px rgba(0,0,0,.3),0 4px 16px rgba(0,0,0,.25);--shadow-lg:0 10px 30px rgba(0,0,0,.4);
--k-fix:#60a5fa;--k-chow:#fbbf24;--k-dup:#a78bfa;--k-new:#34d399;--k-stale:#94a3b8;--k-rev:#fb923c;--k-par:#f87171;--k-ok:#4ade80;--k-unknown:#94a3b8}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{font-family:var(--font);margin:0;background:var(--bg);color:var(--text);font-size:14px;line-height:1.55;-webkit-font-smoothing:antialiased;font-feature-settings:"cv11","ss01"}
a{color:var(--accent);text-decoration:none}a:hover{color:var(--accent-2);text-decoration:underline}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:6px}
header.top{position:sticky;top:0;z-index:20;backdrop-filter:saturate(180%) blur(12px);-webkit-backdrop-filter:saturate(180%) blur(12px);
background:color-mix(in srgb,var(--surface) 82%,transparent);border-bottom:1px solid var(--border)}
.top-in{max-width:1280px;margin:0 auto;padding:12px 28px;display:flex;align-items:center;gap:28px}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px;color:var(--text);letter-spacing:-.01em}.brand:hover{color:var(--text);text-decoration:none}
.logo{width:28px;height:28px;border-radius:8px;background:linear-gradient(135deg,#6366f1,#8b5cf6 55%,#ec4899);display:grid;place-items:center;color:#fff;font-size:14px;font-weight:800;box-shadow:0 2px 8px rgba(99,102,241,.35)}
nav.links{display:flex;gap:4px}nav.links a{color:var(--text-2);font-weight:500;padding:6px 12px;border-radius:8px}nav.links a:hover{background:var(--accent-soft);color:var(--accent);text-decoration:none}
.runstat{margin-left:auto;display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--text-3);border:1px solid var(--border);border-radius:999px;padding:5px 12px;background:var(--surface)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--text-3);flex:none}.dot.ok{background:#22c55e;box-shadow:0 0 0 3px rgba(34,197,94,.18)}.dot.bad{background:#ef4444;box-shadow:0 0 0 3px rgba(239,68,68,.18)}.dot.run{background:#f59e0b;box-shadow:0 0 0 3px rgba(245,158,11,.18)}
main{padding:28px;max-width:1280px;margin:0 auto}
h1,h2,h3{letter-spacing:-.015em;margin:0}h1{font-size:26px;font-weight:700}h2{font-size:22px;font-weight:700}h3{font-size:15px;font-weight:650}
.pagehead{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:20px;flex-wrap:wrap}.sub{color:var(--text-3);margin:4px 0 0}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:20px 22px;margin-bottom:18px;box-shadow:var(--shadow)}
.card>h3{margin-bottom:14px;display:flex;align-items:center;gap:8px}.card h3 .count{color:var(--text-3);font-weight:500}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:18px}.cols>.card{margin-bottom:18px}
.tbl-wrap{border:1px solid var(--border);border-radius:var(--radius);overflow:auto;background:var(--surface);box-shadow:var(--shadow)}
table{border-collapse:separate;border-spacing:0;width:100%}
td,th{padding:11px 14px;text-align:left;vertical-align:top;border-bottom:1px solid var(--border)}tr:last-child>td{border-bottom:0}
th{background:var(--surface-2);font-weight:600;font-size:11.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--text-3);position:sticky;top:0}
th a{color:inherit}tr.row{transition:background .12s}tr.row:hover{background:var(--accent-soft)}
.card table td,.card table th{padding:8px 10px}.kv td:first-child{color:var(--text-3);width:40%}
.mono,code,pre,.id{font-family:var(--mono);font-size:12.5px}.id{font-weight:600}
pre{background:var(--surface-2);border:1px solid var(--border);padding:12px;overflow:auto;border-radius:var(--radius-sm);margin:8px 0 0;line-height:1.5}
.badge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap;line-height:1.5;border:1px solid transparent}
.badge.kind{color:var(--kc);background:color-mix(in srgb,var(--kc) 12%,transparent);border-color:color-mix(in srgb,var(--kc) 25%,transparent)}
.badge.kind::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--kc)}
.k-fix{--kc:var(--k-fix)}.k-chow{--kc:var(--k-chow)}.k-dup{--kc:var(--k-dup)}.k-new{--kc:var(--k-new)}.k-stale{--kc:var(--k-stale)}.k-rev{--kc:var(--k-rev)}.k-par{--kc:var(--k-par)}.k-ok{--kc:var(--k-ok)}.k-unknown{--kc:var(--k-unknown)}
.st-applying{background:var(--warn-soft);color:var(--warn)}.st-pending{background:var(--accent-soft);color:var(--accent)}.st-applied{background:var(--ok-soft);color:var(--ok)}.st-failed{background:var(--bad-soft);color:var(--bad)}
.st-rejected,.st-superseded{background:var(--surface-2);color:var(--text-3);border-color:var(--border)}.st-approved{background:var(--warn-soft);color:var(--warn)}
.meter{display:inline-flex;align-items:center;gap:8px;font-family:var(--mono);font-size:12px;font-weight:600;color:var(--text-2)}
.meter .bar{width:64px;height:6px;border-radius:999px;background:var(--border);overflow:hidden}.meter .fill{display:block;height:100%;border-radius:999px}
.meter.hi .fill{background:#22c55e}.meter.mid .fill{background:#f59e0b}.meter.lo .fill{background:#ef4444}.meter.na{color:var(--text-3)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;margin-bottom:22px}
.tile{display:block;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px 18px;box-shadow:var(--shadow);color:inherit;transition:transform .12s,box-shadow .12s}
a.tile:hover{transform:translateY(-1px);box-shadow:var(--shadow-lg);text-decoration:none;color:inherit}
.tile .n{font-size:28px;font-weight:700;letter-spacing:-.02em;line-height:1.1;margin-top:6px}.tile .l{font-size:11.5px;color:var(--text-3);text-transform:uppercase;letter-spacing:.06em;font-weight:600}
.tile.wide{grid-column:span 2}
.toolbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px}
.chips{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.chips .lbl{font-size:12px;color:var(--text-3);font-weight:600;text-transform:uppercase;letter-spacing:.06em;margin-right:4px}
.chips a{display:inline-flex;align-items:center;gap:6px;padding:4px 6px 4px 4px;border-radius:999px;border:1px solid var(--border);background:var(--surface);color:var(--text-2);font-size:12.5px}
.chips a:hover{border-color:var(--border-strong);text-decoration:none}.chips a.sel{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}.chips b{color:var(--text);padding-right:4px}
.filters{display:flex;align-items:center;gap:8px;color:var(--text-3);font-size:13px}
select,input,textarea{font:inherit;color:var(--text);background:var(--surface);border:1px solid var(--border-strong);border-radius:var(--radius-sm);padding:7px 10px}
input,textarea{width:100%;margin:4px 0 10px}select:focus,input:focus,textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
button{font:inherit;font-weight:600;padding:8px 16px;cursor:pointer;border-radius:var(--radius-sm);border:1px solid var(--border-strong);background:var(--surface);color:var(--text);transition:filter .12s,transform .05s}
button:hover{filter:brightness(.97)}button:active{transform:translateY(1px)}
.approve{background:#16a34a;color:#fff;border-color:#15803d}.reject{background:#dc2626;color:#fff;border-color:#b91c1c}.approve:hover,.reject:hover{filter:brightness(1.07)}
.btns{display:flex;gap:8px;flex-wrap:wrap}
.flash{background:var(--accent-soft);border:1px solid color-mix(in srgb,var(--accent) 30%,transparent);color:var(--text);padding:12px 16px;margin-bottom:18px;border-radius:var(--radius-sm)}
.muted{color:var(--text-3);font-size:13px}kbd{font-family:var(--mono);background:var(--surface);border:1px solid var(--border-strong);border-bottom-width:2px;border-radius:5px;padding:0 6px;font-size:11.5px;color:var(--text-2)}
.empty{text-align:center;padding:48px 20px;color:var(--text-3)}.empty .ic{font-size:30px;display:block;margin-bottom:8px;opacity:.7}.empty b{display:block;color:var(--text);font-size:15px;margin-bottom:2px}
.diff-tbl td{font-family:var(--mono);font-size:12.5px}.diff-tbl td.f{font-family:var(--font);font-weight:600;color:var(--text-2)}
tr.diff>td{background:color-mix(in srgb,var(--warn-soft) 55%,transparent)}
.old{color:var(--bad);text-decoration:line-through;text-decoration-thickness:1.5px;background:var(--bad-soft);padding:1px 5px;border-radius:4px}
.new{color:var(--ok);font-weight:600;background:var(--ok-soft);padding:1px 5px;border-radius:4px}.same{color:var(--text-3)}
.acct{display:flex;align-items:center;justify-content:space-between;margin:16px 0 8px}.acct:first-of-type{margin-top:0}
.sop{background:linear-gradient(180deg,color-mix(in srgb,var(--warn-soft) 70%,var(--surface)),var(--surface));border:1px solid color-mix(in srgb,var(--k-chow) 35%,transparent);border-left:4px solid var(--k-chow)}
p.sop{padding:12px 16px;border-radius:var(--radius-sm)}
.err{background:var(--bad-soft);border-left:4px solid var(--bad)}.ok{border-left:4px solid var(--ok)}
.chow-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:14px}
.metric{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px 14px}.metric .l{font-size:11.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--text-3);font-weight:600}
.metric .v{font-size:18px;font-weight:700;margin-top:2px;font-family:var(--mono)}
.check{font-weight:600;font-size:12.5px}.yes{color:var(--ok)}.no{color:var(--bad)}
.branch{display:inline-flex;align-items:center;gap:8px;font-size:15px;font-weight:700;margin:4px 0 6px;padding:6px 12px;border-radius:999px;background:var(--surface);border:1px solid var(--border)}
ul.checks{list-style:none;padding:0;margin:0 0 14px}ul.checks li{display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-bottom:1px dashed var(--border)}ul.checks li:last-child{border-bottom:0}
.ci{flex:none;width:20px;height:20px;border-radius:50%;display:grid;place-items:center;background:var(--ok-soft);color:var(--ok);margin-top:1px}
ol.steps{list-style:none;counter-reset:s;padding:0;margin:0}ol.steps li{counter-increment:s;position:relative;padding:10px 0 10px 40px;border-bottom:1px solid var(--border)}ol.steps li:last-child{border-bottom:0}
ol.steps li::before{content:counter(s);position:absolute;left:0;top:9px;width:26px;height:26px;border-radius:50%;background:var(--accent-soft);color:var(--accent);font-weight:700;font-size:12.5px;display:grid;place-items:center}
ol.steps li.muted::before{display:none}
details summary{cursor:pointer;color:var(--text-3);font-size:12.5px;margin-top:6px}details summary:hover{color:var(--accent)}
.nav{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:6px}.nav p{margin:0}
.title-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:10px 0 6px}
.meta{display:flex;flex-wrap:wrap;gap:6px 18px;color:var(--text-2);margin:0 0 18px}.meta b{font-family:var(--mono);font-weight:600;color:var(--text)}
.summary{font-size:15px;color:var(--text)}
.stack{min-width:0}
@media (max-width:860px){.cols{grid-template-columns:1fr}.chow-grid{grid-template-columns:1fr}.top-in{padding:10px 16px;gap:14px;flex-wrap:wrap}main{padding:18px 14px}.runstat{margin-left:0}.tile.wide{grid-column:auto}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
"""

BASE = """<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><meta name=color-scheme content="light dark"><title>Bellhaven review</title><style>""" + CSS + """</style></head><body>
<header class=top><div class=top-in><a class=brand href="/"><span class=logo aria-hidden=true>B</span>Bellhaven Sync</a>
<nav class=links aria-label=Primary><a href="/">Queue</a><a href="/history">Audit history</a></nav>
<div class=runstat title="Last pipeline run">{% if last_run %}<span class="dot {{ 'ok' if last_run.status in ('ok','success','done','completed','finished') else ('bad' if last_run.status in ('error','failed') else 'run') }}"></span>Last run <b class=mono>{{ last_run.finished_at or last_run.started_at }}</b> &middot; {{ last_run.status }}{% else %}<span class=dot></span>No pipeline runs yet{% endif %}</div>
</div></header><main>
{% for m in get_flashed_messages() %}<div class=flash role=status>{{m|safe}}</div>{% endfor %}{{ body|safe }}</main></body></html>"""

MACROS = """
{% macro conf(c) %}{% if c is none %}<span class="meter na">n/a</span>{% else %}{% set lv = 'hi' if c>=0.85 else ('mid' if c>=0.6 else 'lo') %}<span class="meter {{lv}}" title="confidence {{ '%.0f'|format(c*100) }}%"><span class=bar role=meter aria-valuemin=0 aria-valuemax=100 aria-valuenow="{{ '%.0f'|format(c*100) }}" aria-label=confidence><span class=fill style="width:{{ '%.0f'|format([[c,0]|max,1]|min*100) }}%"></span></span>{{ '%.0f'|format(c*100) }}%</span>{% endif %}{% endmacro %}
{% macro kb(k) %}{% set i = kinds_info.get(k) %}<span class="badge kind {{ i[1] if i else 'k-unknown' }}" title="{{ i[2] if i else '' }}">{{ i[0] if i else k }}</span>{% endmacro %}
{% macro st(s) %}<span class="badge st-{{s}}">{{s}}</span>{% endmacro %}
{% macro empty(icon, title, text) %}<div class=empty><span class=ic aria-hidden=true>{{icon}}</span><b>{{title}}</b>{{text}}</div>{% endmacro %}
"""

QUEUE = MACROS + """
<div class=pagehead><div><h1>Review queue</h1><p class=sub>Proposed CRM changes from the website reconciliation. Nothing is written until you approve.</p></div></div>
<div class=tiles>
<div class=tile><div class=l>Proposals</div><div class=n>{{ total }}</div></div>
{% for s in statuses %}{% if by_status.get(s) %}<a class=tile href="?status={{s}}"><div class=l>{{ st(s) }}</div><div class=n>{{ by_status[s] }}</div></a>{% endif %}{% endfor %}
<div class="tile wide"><div class=l>Last pipeline run</div>{% if last_run %}<div class=mono style="margin-top:8px;font-weight:600">{{ last_run.finished_at or last_run.started_at }}</div><div class=muted>status {{ last_run.status }}{% if last_run.error %}: {{ last_run.error|truncate(60) }}{% endif %}</div>{% else %}<div class=muted style="margin-top:8px">no runs logged</div>{% endif %}</div>
</div>
<div class=toolbar><div class="chips"><span class=lbl>Kind</span>
<a href="?status={{status}}&sort={{sort}}" class="{{'sel' if not kind}}"><span class="badge kind k-unknown">All</span></a>
{% for k,n in counts %}<a class="chip {{'sel' if k==kind}}" href="?status={{status}}&kind={{k}}&sort={{sort}}">{{ kb(k) }}<b>{{n}}</b></a>{% endfor %}</div>
<form method=get class=filters><label>Status <select name=status><option value="">all</option>{% for s in statuses %}<option {{'selected' if s==status}}>{{s}}</option>{% endfor %}</select></label>
<input type=hidden name=kind value="{{kind}}"><label>Sort <select name=sort>{% for v,l in sorts %}<option value="{{v}}" {{'selected' if v==sort}}>{{l}}</option>{% endfor %}</select></label> <button>Apply</button></form></div>
<div class=tbl-wrap><table><thead><tr><th>ID</th><th><a href="?status={{status}}&kind={{kind}}&sort=kind">Kind</a></th><th>Location</th><th>Account</th><th>Summary</th><th><a href="?status={{status}}&kind={{kind}}&sort={{'conf_desc' if sort=='conf_asc' else 'conf_asc'}}">Confidence</a></th><th>Status</th><th>Created</th></tr></thead><tbody>
{% for p in rows %}<tr class=row><td><a class=id href="/proposal/{{p.id}}">#{{p.id}}</a></td><td>{{ kb(p.kind) }}</td><td class=mono>{{p.location_key or ''}}</td><td class=mono>{{p.account_id or ''}}</td>
<td>{{p.summary|string|truncate(120)}}</td><td>{{conf(p.confidence)}}</td><td>{{ st(p.status) }}</td><td class="muted mono">{{p.created_at or ''}}</td></tr>
{% else %}<tr><td colspan=8>{{ empty('✓', 'No proposals', 'Nothing matches these filters. Run the pipeline or clear the filters.') }}</td></tr>{% endfor %}</tbody></table></div>"""

DETAIL = MACROS + """
<div class=nav><p><a href="/">&larr; Back to queue</a></p><p class=muted>
{% if prev_id %}<a href="/proposal/{{prev_id}}" id=prev>&larr; prev pending</a> <kbd>k</kbd>{% endif %}
{% if next_id %} &nbsp; <kbd>j</kbd> <a href="/proposal/{{next_id}}" id=next>next pending &rarr;</a>{% endif %}
{% if p.status=='pending' %} &nbsp;|&nbsp; <kbd>a</kbd> approve &nbsp;<kbd>r</kbd> reject{% endif %}</p></div>
<div class=title-row><h1><span class=mono>#{{p.id}}</span></h1>{{ kb(p.kind) }} {{ st(p.status) }}
{% if p.confidence is not none %}<span class=muted>confidence</span> {{ conf(p.confidence) }}{% endif %}</div>
<p class=meta><span>Location <b>{{p.location_key or '-'}}</b></span><span>Account <b>{{p.account_id or '-'}}</b></span>
{% if p.crm_url %}<a href="{{p.crm_url}}" target=_blank rel=noopener>Open in CRM browser &#8599;</a>{% endif %}</p>
{% if p.summary %}<div class=card><div class=summary>{{p.summary}}</div></div>{% endif %}

{% if res %}<div class="card {{'err' if p.status=='failed' else 'ok'}}"><h3>Result {{ st(p.status) }}</h3>
<p><b>{{res.line}}</b></p>{% if res.note %}<p>Reviewer note: {{res.note}}</p>{% endif %}
<p class=muted>Decided by <b>{{p.decided_by or '-'}}</b> at <span class=mono>{{p.decided_at or '-'}}</span></p>
{% if res.links and p.status in ('applied','failed') %}<p>Open in CRM browser: {% for label,url in res.links %}<a class=mono href="{{url}}" target=_blank rel=noopener>{{label}}</a>{{ ', ' if not loop.last }}{% endfor %}</p>{% endif %}
<details><summary>Raw result JSON</summary><pre>{{p.result|tojson(indent=2)}}</pre></details></div>{% endif %}

<div class=card><h3>What will change{% if p.status != 'pending' %} <span class=count>(as proposed)</span>{% endif %}</h3>
{% for t in changes %}<div class=acct><b>{{t.title}}</b>{% if t.url %}<a class=muted href="{{t.url}}" target=_blank rel=noopener>open in CRM &#8599;</a>{% endif %}</div>
<div class=tbl-wrap style="box-shadow:none"><table class=diff-tbl><thead><tr><th>Field</th><th>Before (CRM now)</th><th>After</th></tr></thead><tbody>
{% for r in t.rows %}<tr class="{{'diff' if r.changed}}"><td class=f>{{r.field}}</td><td>{% if r.before is none %}<span class=same>—</span>{% elif r.changed %}<span class="old">{{r.before}}</span>{% else %}<span class=same>{{r.before}}</span>{% endif %}</td><td>{% if r.changed %}<span class="new">{{r.after}}</span>{% else %}<span class=same>{{r.after}}</span>{% endif %}</td></tr>{% endfor %}</tbody></table></div>
{% else %}{{ empty('○', 'No CRM changes', 'This is an informational proposal.') }}{% endfor %}</div>

{% if chow %}<div class="card sop"><h3><span aria-hidden=true>&#9888;</span> Change of ownership (CHOW) check</h3>
<div class=chow-grid>
<div class=metric><div class=l>Lifetime revenue</div><div class=v>{{chow.rev}}</div><div class="check {{'yes' if chow.rev_ok else 'no'}}">{{ '✓ > 0' if chow.rev_ok else '✗ not > 0' }}</div></div>
<div class=metric><div class=l>Outstanding AR</div><div class=v>{{chow.ar}}</div><div class="check {{'yes' if chow.ar_ok else 'no'}}">{{ '✓ > 0' if chow.ar_ok else '✗ not > 0' }}</div></div>
<div class=metric><div class=l>Parent</div><div class=v style="font-size:14px">{{chow.from_parent}} → {{chow.to_parent or '?'}}</div><div class=muted>current → correct</div></div></div>
<div class=branch>{{ '🛡' if chow.preserve else '↪' }} {{chow.branch}}</div><p>{{chow.why}}</p>
{% if not chow.consistent %}<p class=err style="padding:10px 14px;border-radius:8px">Warning: the proposed actions do not match this branch. Reject and investigate.</p>{% endif %}
<details><summary>SOP text</summary><p>{{sop}}</p></details></div>{% endif %}
{% if p.is_chow and not chow %}<p class=sop>{{sop}}</p>{% endif %}

<div class=cols><div class="card stack"><h3>Evidence and reasoning</h3>
<ul class=checks>{% for r in reasons %}<li><span class=ci aria-hidden=true><svg width=12 height=12 viewBox="0 0 16 16" fill=none stroke=currentColor stroke-width=2.4 stroke-linecap=round stroke-linejoin=round><path d="M3 8.5l3.2 3L13 4.5"/></svg></span><span>{{r}}</span></li>{% else %}<li class=muted>No reasoning recorded.</li>{% endfor %}</ul>
{% if p.scores %}<h3 style="margin:6px 0 8px">Match scores</h3><table class=kv>{% for k,v in p.scores.items() %}<tr><td>{{k}}</td><td class=mono>{{ v|tojson if v is mapping else v }}</td></tr>{% endfor %}</table>{% endif %}
<h3 style="margin:14px 0 8px">Field diffs (website vs CRM)</h3><table class=diff-tbl><thead><tr><th>Field</th><th>Website</th><th>CRM</th></tr></thead><tbody>
{% for d in p.diffs %}<tr class=diff><td class=f>{{d.field}}</td><td><span class="new">{{d.website}}</span></td><td><span class="old">{{d.crm}}</span></td></tr>{% else %}<tr><td colspan=3 class=muted>No diffs listed.</td></tr>{% endfor %}</tbody></table></div>
<div class="card stack"><h3>Revenue / AR</h3>{% if p.money %}<table class=kv>{% for k,v in p.money.items() %}<tr><td class=mono>{{k}}</td><td class=mono><b>{{fmt(v)}}</b></td></tr>{% endfor %}</table>{% else %}<p class=muted>n/a</p>{% endif %}</div></div>

<div class=cols>{% for title,rec in [('Website record',p.website),('CRM record',p.crm)] %}<div class="card stack"><h3>{{title}}</h3>
{% if rec is mapping %}<table class=kv>{% for k,v in rec.items() %}<tr class="{{'diff' if k in p.diff_fields}}"><td>{{k}}</td><td class=mono>{{v}}</td></tr>{% else %}<tr><td class=muted>none</td></tr>{% endfor %}</table>
{% else %}<pre>{{rec|tojson(indent=2)}}</pre>{% endif %}</div>{% endfor %}</div>

<div class=card><h3>Steps that run on approve <span class=count>({{p.actions|length}})</span></h3>
<ol class=steps>{% for a in p.actions %}<li>{{describe(a)}}{% set b = body(a) %}{% if b %}<details><summary>JSON body</summary><pre>{{b}}</pre></details>{% endif %}</li>{% else %}<li class=muted>No actions.</li>{% endfor %}</ol></div>

{% if p.status == 'pending' %}<div class=cols>
<form method=post action="/proposal/{{p.id}}/approve" class=card id=approve-form><input type=hidden name=csrf value="{{csrf}}">
<h3>Approve &amp; apply to CRM</h3><label class=muted for=rv-a>Reviewer</label><input id=rv-a name=reviewer placeholder="your name" required value="{{reviewer}}"><textarea name=note rows=2 placeholder="optional reviewer note" aria-label="reviewer note"></textarea>
<div class=btns><button class=approve name=next value="" onclick="return confirm('Apply these actions to the CRM now?')">Approve and apply</button>
<button class=approve name=next value="1" id=approve-next onclick="return confirm('Apply these actions to the CRM now?')">Approve &amp; next &rarr;</button></div></form>
<form method=post action="/proposal/{{p.id}}/reject" class=card id=reject-form><input type=hidden name=csrf value="{{csrf}}">
<h3>Reject</h3><label class=muted for=rv-r>Reviewer</label><input id=rv-r name=reviewer placeholder="your name" required value="{{reviewer}}"><textarea name=reason id=reason rows=2 placeholder="reason (required)" required aria-label="reject reason"></textarea>
<div class=btns><button class=reject>Reject</button> <button class=reject name=next value="1">Reject &amp; next &rarr;</button></div></form></div>{% endif %}
<script>
document.addEventListener('keydown', function(e){
  var t = e.target.tagName; if (t==='INPUT'||t==='TEXTAREA'||t==='SELECT'||e.ctrlKey||e.metaKey||e.altKey) return;
  var go = function(id){ var el=document.getElementById(id); if(el) location.href=el.href; };
  if (e.key==='j') go('next'); else if (e.key==='k') go('prev');
  else if (e.key==='a'){ var b=document.getElementById('approve-next'); if(!b) return; e.preventDefault();
    var f=document.getElementById('approve-form'); if(!f.reviewer.value){ f.reviewer.focus(); return; }
    if (f.reportValidity()) b.click(); }
  else if (e.key==='r'){ var r=document.getElementById('reason'); if(r){ e.preventDefault(); r.focus(); } }
});
</script>"""

HISTORY = MACROS + """
<div class=pagehead><div><h1>Audit history</h1><p class=sub>Every decided proposal: who decided, when, their note, and what happened in the CRM. Newest first.</p></div></div>
<div class=tbl-wrap><table><thead><tr><th>When</th><th>ID</th><th>Kind</th><th>Account</th><th>Decision</th><th>Reviewer</th><th>Note / reason</th><th>Result</th></tr></thead><tbody>
{% for p, r in rows %}<tr class=row><td class="muted mono">{{p.decided_at or ''}}</td><td><a class=id href="/proposal/{{p.id}}">#{{p.id}}</a></td><td>{{ kb(p.kind) }}</td>
<td class=mono>{% if p.crm_url %}<a href="{{p.crm_url}}" target=_blank rel=noopener>{{p.account_id}}</a>{% endif %}</td>
<td>{{ st(p.status) }}</td><td>{{p.decided_by or '-'}}</td><td>{{r.note}}</td><td>{{r.line|truncate(120)}}</td></tr>
{% else %}<tr><td colspan=8>{{ empty('🗂', 'Nothing decided yet', 'Approved and rejected proposals will appear here.') }}</td></tr>{% endfor %}</tbody></table></div>"""


_MISSING = object()


class DefaultBackend:
    """Binds to the real store/executor/crm_client modules; one sqlite connection per call."""
    def __init__(self, db_path=None):
        import store
        self.store = store
        self.db_path = db_path

    def _conn(self):
        return self.store.connect(self.db_path)

    def list(self, status=None):
        with self._conn() as c:
            return self.store.list_proposals(c, status)

    def get(self, pid):
        with self._conn() as c:
            return self.store.get_proposal(c, str(pid))

    def runs(self, limit=5):
        with self._conn() as c:
            return self.store.list_runs(c, limit)

    def claim(self, pid, decided_by=None):
        """Atomic pending -> applying. True only for the single winning request."""
        with self._conn() as c:
            return self.store.claim_for_apply(c, str(pid), decided_by)

    def set_status(self, pid, status, decided_by=None, decided_at=None, result_json=None):
        # store stamps decided_at itself; it takes result as an object, not JSON text
        result = json.loads(result_json) if result_json else None
        with self._conn() as c:
            return self.store.set_status(c, str(pid), status, decided_by=decided_by, result=result)

    def apply(self, proposal):
        # No conn passed: the approve route records applied/failed exactly once.
        import executor, crm_client
        token = os.environ.get("BH_TOKEN")
        if not token:
            raise RuntimeError("BH_TOKEN env var not set")
        client = crm_client.CRMClient(site_base(), token)
        return executor.apply_proposal(client, proposal)


SORTS = [("created", "oldest first"), ("conf_asc", "confidence: low first"),
         ("conf_desc", "confidence: high first"), ("kind", "kind")]


def sort_rows(rows, sort):
    if sort in ("conf_asc", "conf_desc"):
        known = [r for r in rows if r["confidence"] is not None]
        unknown = [r for r in rows if r["confidence"] is None]
        return sorted(known, key=lambda r: r["confidence"], reverse=sort == "conf_desc") + unknown
    if sort == "kind":
        return sorted(rows, key=lambda r: (r["kind"], r["confidence"] if r["confidence"] is not None else 2))
    return rows


SECRET_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", ".secret")


def persistent_secret(path=None):
    """Stable session secret when BH_SECRET is unset: generated once, kept in data/.secret
    (gitignored, mode 0600) so restarts don't invalidate sessions/CSRF tokens in open forms."""
    path = path or SECRET_FILE
    try:
        with open(path) as f:
            v = f.read().strip()
        if v:
            return v
    except FileNotFoundError:
        pass
    v = secrets.token_hex(32)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(v)
    except FileExistsError:  # another process won the race; use its value
        with open(path) as f:
            return f.read().strip() or v
    except OSError:
        pass  # read-only checkout: fall back to a per-process secret
    return v


def create_app(backend=None, secret_key=None):
    app = Flask(__name__)
    app.secret_key = secret_key or os.environ.get("BH_SECRET") or persistent_secret()
    app.config["backend"] = backend
    apply_lock = threading.Lock()
    in_flight = set()

    def be():
        if app.config["backend"] is None:
            app.config["backend"] = DefaultBackend()
        return app.config["backend"]

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    def check_csrf():
        t = request.form.get("csrf", "")
        if not session.get("csrf") or not hmac.compare_digest(t, session["csrf"]):
            abort(400, "bad CSRF token")

    def page(tpl, **ctx):
        lr = ctx.get("last_run", _MISSING)
        if lr is _MISSING:
            lr = last_run()
        return render_template_string(BASE, last_run=lr,
                                      body=render_template_string(tpl, kinds_info=KIND_INFO, **ctx))

    def last_run():
        if not hasattr(be(), "runs"):
            return None
        try:
            runs = be().runs(5)
            return runs[0] if runs else None
        except Exception:  # missing runs table etc. must not break any page
            return None

    def now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def pending_ids():
        return [str(r["id"]) for r in be().list("pending")]

    def neighbours(pid):
        ids = pending_ids()
        pid = str(pid)
        if pid in ids:
            i = ids.index(pid)
            return (ids[i - 1] if i > 0 else None), (ids[i + 1] if i + 1 < len(ids) else None)
        return None, (ids[0] if ids else None)

    @app.route("/")
    def queue():
        status, kind = request.args.get("status", ""), request.args.get("kind", "")
        sort = request.args.get("sort", "created")
        allrows = [normalize(p) for p in be().list(None)]
        rows = [r for r in allrows if not status or r["status"] == status]
        counts = {}
        for r in rows:
            counts[r["kind"]] = counts.get(r["kind"], 0) + 1
        by_status = {}
        for r in allrows:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        return page(QUEUE, rows=sort_rows(rows, sort), counts=sorted(counts.items()), kind=kind, status=status,
                    statuses=STATUSES, by_status=by_status, total=len(allrows), last_run=last_run(),
                    sort=sort, sorts=SORTS)

    def load(pid):
        p = be().get(pid)
        if p is None:
            abort(404)
        return p

    @app.route("/proposal/<pid>")
    def detail(pid):
        p = normalize(load(pid))
        prev_id, next_id = neighbours(pid)
        return page(DETAIL, p=p, csrf=csrf_token(), sop=CHOW_SOP, describe=describe_action, body=action_body,
                    changes=change_tables(p), chow=chow_panel(p), reasons=reasoning_list(p), fmt=fmt_money,
                    res=result_info(p) if p["status"] != "pending" else None,
                    prev_id=prev_id, next_id=next_id, reviewer=session.get("reviewer", ""))

    def after_decision(pid):
        """'& next' -> next pending item (or queue when none left); otherwise stay on this item."""
        if request.form.get("next"):
            _, nxt = neighbours(pid)
            return redirect(url_for("detail", pid=nxt) if nxt else url_for("queue", status="pending"))
        return redirect(url_for("detail", pid=pid))

    @app.route("/proposal/<pid>/approve", methods=["POST"])
    def approve(pid):
        check_csrf()
        reviewer = (request.form.get("reviewer") or "reviewer").strip()[:100]
        session["reviewer"] = reviewer
        note = (request.form.get("note") or "").strip()[:2000]
        with apply_lock:  # claim: only one request may move pending -> applying
            raw = load(pid)
            st = normalize(raw)["status"]
            if st != "pending" or pid in in_flight:  # 'applying' = another request is mid-apply
                msg = "is being applied by another request" if st == "applying" or pid in in_flight else "is not pending"
                flash(f"Proposal #{escape(pid)} {msg}; nothing applied.")
                return redirect(url_for("detail", pid=pid))
            if hasattr(be(), "claim"):
                if not be().claim(pid, reviewer):  # atomic DB-level guard (multi-process safe)
                    flash(f"Proposal #{escape(pid)} is not pending; nothing applied.")
                    return redirect(url_for("detail", pid=pid))
            else:
                be().set_status(pid, "applying", decided_by=reviewer, decided_at=now(),
                                result_json=json.dumps({"note": note}) if note else None)
            in_flight.add(pid)
        try:
            try:
                result = be().apply(raw)
                if not isinstance(result, dict):
                    result = {"result": result}
                ok = result.get("ok", result.get("success", "error" not in result))
            except Exception as e:
                result, ok = {"error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()[-2000:]}, False
            if note:
                result["reviewer_note"] = note
            be().set_status(pid, "applied" if ok else "failed", decided_by=reviewer, decided_at=now(),
                            result_json=json.dumps(result, default=str))
            link = url_for("detail", pid=pid)
            flash(f'<a href="{escape(link)}">Proposal #{escape(pid)}</a> {"applied to the CRM" if ok else "FAILED — see result"}.')
        finally:
            in_flight.discard(pid)
        return after_decision(pid)

    @app.route("/proposal/<pid>/reject", methods=["POST"])
    def reject(pid):
        check_csrf()
        reason = (request.form.get("reason") or "").strip()
        if not reason:
            abort(400, "reason required")
        reviewer = (request.form.get("reviewer") or "reviewer").strip()[:100]
        session["reviewer"] = reviewer
        with apply_lock:
            if normalize(load(pid))["status"] != "pending" or pid in in_flight:
                flash(f"Proposal #{escape(pid)} is not pending.")
                return redirect(url_for("detail", pid=pid))
            be().set_status(pid, "rejected", decided_by=reviewer, decided_at=now(),
                            result_json=json.dumps({"reject_reason": reason[:2000]}))
        flash(f'<a href="{escape(url_for("detail", pid=pid))}">Proposal #{escape(pid)}</a> rejected.')
        return after_decision(pid)

    @app.route("/history")
    def history():
        rows = [normalize(p) for p in be().list(None)]
        rows = [r for r in rows if r["status"] in HISTORY_STATUSES]
        rows.sort(key=lambda r: str(r.get("decided_at") or ""), reverse=True)
        return page(HISTORY, rows=[(r, result_info(r)) for r in rows])

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", 5050)), debug=False)
