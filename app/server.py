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
STATUSES = ["pending", "approved", "applied", "failed", "rejected", "superseded"]
DECIDED = ("applied", "failed", "rejected", "approved")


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


BASE = """<!doctype html><html><head><meta charset=utf-8><title>Bellhaven review</title><style>
*{box-sizing:border-box}body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;margin:0;background:#f4f5f8;color:#1d2330}
header{background:#1d2330;color:#fff;padding:12px 24px;display:flex;gap:24px;align-items:center}
header a{color:#cfd6e4;text-decoration:none;font-weight:600}header a.brand{color:#fff;font-size:17px}header a:hover{color:#fff}
main{padding:20px 24px;max-width:1300px;margin:0 auto}table{border-collapse:collapse;width:100%;background:#fff}
td,th{border-bottom:1px solid #e3e6ea;padding:7px 9px;text-align:left;vertical-align:top;font-size:14px}
th{background:#eef0f3;font-weight:600}th a{color:inherit}tr.row:hover{background:#f7f9ff}
.badge{padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600;display:inline-block;white-space:nowrap}
.hi{background:#d4f5dd;color:#11602b}.mid{background:#fff0c2;color:#7a5a00}.lo{background:#fbd5d5;color:#8a1c1c}
.st-pending{background:#e3e8ff;color:#2a3a8c}.st-applied{background:#d4f5dd;color:#11602b}.st-failed{background:#fbd5d5;color:#8a1c1c}
.st-rejected,.st-superseded{background:#e6e6e6;color:#555}.st-approved{background:#fff0c2;color:#7a5a00}
.k-fix{background:#dbeafe;color:#1e40af}.k-chow{background:#fde68a;color:#78350f}.k-dup{background:#ede9fe;color:#5b21b6}
.k-new{background:#d1fae5;color:#065f46}.k-stale{background:#e5e7eb;color:#374151}.k-rev{background:#ffedd5;color:#9a3412}
.k-par{background:#fee2e2;color:#991b1b}.k-ok{background:#f0fdf4;color:#166534}.k-unknown{background:#eee;color:#333}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:16px}.card{background:#fff;border:1px solid #e3e6ea;border-radius:8px;padding:14px;margin-bottom:16px}
.card h3{margin:0 0 10px;font-size:15px}.diff{background:#fff4c4}.same{color:#888}.old{color:#8a1c1c;text-decoration:line-through}.new{color:#11602b;font-weight:600}
pre{background:#f0f2f5;padding:8px;overflow:auto;font-size:12px;border-radius:4px}
.sop{background:#fff7e6;border-left:4px solid #e0a000;padding:8px 12px}.err{background:#fde2e2;border-left:4px solid #c22}
.ok{border-left:4px solid #1a7f37}.flash{background:#e3f2ff;padding:10px 14px;margin-bottom:12px;border-radius:6px}
button{padding:7px 14px;cursor:pointer;border-radius:5px;border:1px solid #c8ccd4;background:#fff;font-weight:600}
.approve{background:#1a7f37;color:#fff;border:0}.reject{background:#b42318;color:#fff;border:0}
.tiles{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:14px}.tile{background:#fff;border:1px solid #e3e6ea;border-radius:8px;padding:10px 16px;min-width:110px}
.tile .n{font-size:24px;font-weight:700}.tile .l{font-size:12px;color:#5b6475;text-transform:uppercase;letter-spacing:.04em}
.chips a{display:inline-block;margin:0 6px 6px 0;text-decoration:none;color:inherit}.chips a.sel .badge{outline:2px solid #1d2330}
.muted{color:#5b6475;font-size:13px}kbd{background:#eef0f3;border:1px solid #c8ccd4;border-radius:3px;padding:0 5px;font-size:12px}
.check{font-weight:700}.yes{color:#11602b}.no{color:#8a1c1c}.branch{font-size:16px;font-weight:700;margin:6px 0}
ol.steps li{margin-bottom:8px}input,textarea{font:inherit;padding:5px;border:1px solid #c8ccd4;border-radius:4px;width:100%;margin:4px 0}
.nav{display:flex;justify-content:space-between;align-items:center}</style></head><body>
<header><a class=brand href="/">Bellhaven CRM reconciliation</a><a href="/">Queue</a><a href="/history">Audit history</a></header><main>
{% for m in get_flashed_messages() %}<div class=flash>{{m|safe}}</div>{% endfor %}{{ body|safe }}</main></body></html>"""

MACROS = """
{% macro conf(c) %}{% if c is none %}<span class="badge mid">n/a</span>{% else %}<span class="badge {{ 'hi' if c>=0.85 else ('mid' if c>=0.6 else 'lo') }}">{{ '%.0f'|format(c*100) }}%</span>{% endif %}{% endmacro %}
{% macro kb(k) %}{% set i = kinds_info.get(k) %}<span class="badge {{ i[1] if i else 'k-unknown' }}" title="{{ i[2] if i else '' }}">{{ i[0] if i else k }}</span>{% endmacro %}
"""

QUEUE = MACROS + """
<div class=tiles>
<div class=tile><div class=n>{{ total }}</div><div class=l>proposals</div></div>
{% for s in statuses %}{% if by_status.get(s) %}<a href="?status={{s}}" style="text-decoration:none;color:inherit"><div class=tile><div class=n>{{ by_status[s] }}</div><div class=l><span class="badge st-{{s}}">{{s}}</span></div></div></a>{% endif %}{% endfor %}
<div class=tile><div class=l>last pipeline run</div>{% if last_run %}<div><b>{{ last_run.finished_at or last_run.started_at }}</b></div><div class=muted>status {{ last_run.status }}{% if last_run.error %}: {{ last_run.error|truncate(60) }}{% endif %}</div>{% else %}<div class=muted>no runs logged</div>{% endif %}</div>
</div>
<div class="chips">Kind:
<a href="?status={{status}}&sort={{sort}}" class="{{'sel' if not kind}}"><span class="badge k-unknown">all</span></a>
{% for k,n in counts %}<a class="chip {{'sel' if k==kind}}" href="?status={{status}}&kind={{k}}&sort={{sort}}">{{ kb(k) }} {{k}}: <b>{{n}}</b></a>{% endfor %}</div>
<form method=get class=muted>Status <select name=status><option value="">all</option>{% for s in statuses %}<option {{'selected' if s==status}}>{{s}}</option>{% endfor %}</select>
<input type=hidden name=kind value="{{kind}}">Sort <select name=sort>{% for v,l in sorts %}<option value="{{v}}" {{'selected' if v==sort}}>{{l}}</option>{% endfor %}</select> <button>Apply</button></form>
<table><tr><th>ID</th><th><a href="?status={{status}}&kind={{kind}}&sort=kind">Kind</a></th><th>Location</th><th>Account</th><th>Summary</th><th><a href="?status={{status}}&kind={{kind}}&sort={{'conf_desc' if sort=='conf_asc' else 'conf_asc'}}">Confidence</a></th><th>Status</th><th>Created</th></tr>
{% for p in rows %}<tr class=row><td><a href="/proposal/{{p.id}}">#{{p.id}}</a></td><td>{{ kb(p.kind) }}</td><td>{{p.location_key or ''}}</td><td>{{p.account_id or ''}}</td>
<td>{{p.summary|string|truncate(120)}}</td><td>{{conf(p.confidence)}}</td><td><span class="badge st-{{p.status}}">{{p.status}}</span></td><td class=muted>{{p.created_at or ''}}</td></tr>
{% else %}<tr><td colspan=8>No proposals.</td></tr>{% endfor %}</table>"""

DETAIL = MACROS + """
<div class=nav><p><a href="/">&larr; queue</a></p><p class=muted>
{% if prev_id %}<a href="/proposal/{{prev_id}}" id=prev>&larr; prev pending</a> <kbd>k</kbd>{% endif %}
{% if next_id %} &nbsp; <kbd>j</kbd> <a href="/proposal/{{next_id}}" id=next>next pending &rarr;</a>{% endif %}
{% if p.status=='pending' %} &nbsp;|&nbsp; <kbd>a</kbd> approve &nbsp;<kbd>r</kbd> reject{% endif %}</p></div>
<h2>#{{p.id}} {{ kb(p.kind) }} <span class="badge st-{{p.status}}">{{p.status}}</span>
{% if p.confidence is not none %}<span class="badge {{ 'hi' if p.confidence>=0.85 else ('mid' if p.confidence>=0.6 else 'lo') }}">confidence {{ '%.0f'|format(p.confidence*100) }}%</span>{% endif %}</h2>
<p>Location <b>{{p.location_key or '-'}}</b> &middot; Account <b>{{p.account_id or '-'}}</b>
{% if p.crm_url %} &middot; <a href="{{p.crm_url}}" target=_blank rel=noopener>Open in CRM browser</a>{% endif %}</p>
{% if p.summary %}<div class=card><b>Summary:</b> {{p.summary}}</div>{% endif %}

{% if res %}<div class="card {{'err' if p.status=='failed' else 'ok'}}"><h3>Result: <span class="badge st-{{p.status}}">{{p.status}}</span></h3>
<p><b>{{res.line}}</b></p>{% if res.note %}<p>Reviewer note: {{res.note}}</p>{% endif %}
<p>Decided by <b>{{p.decided_by or '-'}}</b> at {{p.decided_at or '-'}}</p>
{% if res.links and p.status in ('applied','failed') %}<p>Open in CRM browser: {% for label,url in res.links %}<a href="{{url}}" target=_blank rel=noopener>{{label}}</a>{{ ', ' if not loop.last }}{% endfor %}</p>{% endif %}
<details><summary>Raw result JSON</summary><pre>{{p.result|tojson(indent=2)}}</pre></details></div>{% endif %}

<div class=card><h3>What will change{% if p.status != 'pending' %} (as proposed){% endif %}</h3>
{% for t in changes %}<p><b>{{t.title}}</b>{% if t.url %} <a class=muted href="{{t.url}}" target=_blank rel=noopener>open in CRM</a>{% endif %}</p>
<table><tr><th>Field</th><th>Before (CRM now)</th><th>After</th></tr>
{% for r in t.rows %}<tr class="{{'diff' if r.changed}}"><td>{{r.field}}</td><td class="{{'old' if r.changed and r.before is not none}}">{{ '—' if r.before is none else r.before }}</td><td class="{{'new' if r.changed else 'same'}}">{{r.after}}</td></tr>{% endfor %}</table>
{% else %}<p class=muted>No CRM changes (informational proposal).</p>{% endfor %}</div>

{% if chow %}<div class="card sop"><h3>Change of ownership (CHOW) check</h3>
<table style="width:auto"><tr><td>Lifetime revenue</td><td><b>{{chow.rev}}</b></td><td class="check {{'yes' if chow.rev_ok else 'no'}}">{{ '> 0 ✓' if chow.rev_ok else 'not > 0 ✗' }}</td></tr>
<tr><td>Outstanding AR</td><td><b>{{chow.ar}}</b></td><td class="check {{'yes' if chow.ar_ok else 'no'}}">{{ '> 0 ✓' if chow.ar_ok else 'not > 0 ✗' }}</td></tr>
<tr><td>Current parent → correct parent</td><td colspan=2>{{chow.from_parent}} → {{chow.to_parent or '?'}}</td></tr></table>
<div class=branch>{{chow.branch}}</div><p>{{chow.why}}</p>
{% if not chow.consistent %}<p class=err style="padding:8px">Warning: the proposed actions do not match this branch. Reject and investigate.</p>{% endif %}
<details><summary>SOP text</summary><p>{{sop}}</p></details></div>{% endif %}
{% if p.is_chow and not chow %}<p class=sop>{{sop}}</p>{% endif %}

<div class=cols><div class=card><h3>Evidence and reasoning</h3>
<ul>{% for r in reasons %}<li>{{r}}</li>{% else %}<li class=muted>No reasoning recorded.</li>{% endfor %}</ul>
{% if p.scores %}<b>Match scores</b><table>{% for k,v in p.scores.items() %}<tr><td>{{k}}</td><td>{{ v|tojson if v is mapping else v }}</td></tr>{% endfor %}</table>{% endif %}
<b>Field diffs (website vs CRM)</b><table><tr><th>Field</th><th>Website</th><th>CRM</th></tr>
{% for d in p.diffs %}<tr class=diff><td>{{d.field}}</td><td>{{d.website}}</td><td>{{d.crm}}</td></tr>{% else %}<tr><td colspan=3 class=muted>No diffs listed.</td></tr>{% endfor %}</table></div>
<div class=card><h3>Revenue / AR</h3>{% if p.money %}<table>{% for k,v in p.money.items() %}<tr><td>{{k}}</td><td>{{fmt(v)}}</td></tr>{% endfor %}</table>{% else %}<p class=muted>n/a</p>{% endif %}</div></div>

<div class=cols>{% for title,rec in [('Website record',p.website),('CRM record',p.crm)] %}<div class=card><h3>{{title}}</h3>
{% if rec is mapping %}<table>{% for k,v in rec.items() %}<tr class="{{'diff' if k in p.diff_fields}}"><td>{{k}}</td><td>{{v}}</td></tr>{% else %}<tr><td class=muted>none</td></tr>{% endfor %}</table>
{% else %}<pre>{{rec|tojson(indent=2)}}</pre>{% endif %}</div>{% endfor %}</div>

<div class=card><h3>Steps that run on approve ({{p.actions|length}})</h3>
<ol class=steps>{% for a in p.actions %}<li>{{describe(a)}}{% set b = body(a) %}{% if b %}<details><summary class=muted>JSON body</summary><pre>{{b}}</pre></details>{% endif %}</li>{% else %}<li class=muted>No actions.</li>{% endfor %}</ol></div>

{% if p.status == 'pending' %}<div class=cols>
<form method=post action="/proposal/{{p.id}}/approve" class=card id=approve-form><input type=hidden name=csrf value="{{csrf}}">
<h3>Approve &amp; apply to CRM</h3><input name=reviewer placeholder="your name" required value="{{reviewer}}"><textarea name=note rows=2 placeholder="optional reviewer note"></textarea>
<button class=approve name=next value="" onclick="return confirm('Apply these actions to the CRM now?')">Approve and apply</button>
<button class=approve name=next value="1" id=approve-next onclick="return confirm('Apply these actions to the CRM now?')">Approve &amp; next &rarr;</button></form>
<form method=post action="/proposal/{{p.id}}/reject" class=card id=reject-form><input type=hidden name=csrf value="{{csrf}}">
<h3>Reject</h3><input name=reviewer placeholder="your name" required value="{{reviewer}}"><textarea name=reason id=reason rows=2 placeholder="reason (required)" required></textarea>
<button class=reject>Reject</button> <button class=reject name=next value="1">Reject &amp; next &rarr;</button></form></div>{% endif %}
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
<h2>Audit history</h2><p class=muted>Every decided proposal: who decided, when, their note, and what happened in the CRM. Newest first.</p>
<table><tr><th>When</th><th>ID</th><th>Kind</th><th>Account</th><th>Decision</th><th>Reviewer</th><th>Note / reason</th><th>Result</th></tr>
{% for p, r in rows %}<tr class=row><td class=muted>{{p.decided_at or ''}}</td><td><a href="/proposal/{{p.id}}">#{{p.id}}</a></td><td>{{ kb(p.kind) }}</td>
<td>{% if p.crm_url %}<a href="{{p.crm_url}}" target=_blank rel=noopener>{{p.account_id}}</a>{% endif %}</td>
<td><span class="badge st-{{p.status}}">{{p.status}}</span></td><td>{{p.decided_by or '-'}}</td><td>{{r.note}}</td><td>{{r.line|truncate(120)}}</td></tr>
{% else %}<tr><td colspan=8>Nothing decided yet.</td></tr>{% endfor %}</table>"""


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
        """Atomic pending -> approved. True only for the single winning request."""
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


def create_app(backend=None, secret_key=None):
    app = Flask(__name__)
    app.secret_key = secret_key or os.environ.get("BH_SECRET") or secrets.token_hex(16)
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
        return render_template_string(BASE, body=render_template_string(tpl, kinds_info=KIND_INFO, **ctx))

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
        last_run = None
        if hasattr(be(), "runs"):
            try:
                runs = be().runs(5)
                last_run = runs[0] if runs else None
            except Exception:  # missing runs table etc. must not break the queue
                last_run = None
        return page(QUEUE, rows=sort_rows(rows, sort), counts=sorted(counts.items()), kind=kind, status=status,
                    statuses=STATUSES, by_status=by_status, total=len(allrows), last_run=last_run,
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
        with apply_lock:  # claim: only one request may move pending -> approved
            raw = load(pid)
            if normalize(raw)["status"] != "pending" or pid in in_flight:
                flash(f"Proposal #{escape(pid)} is not pending; nothing applied.")
                return redirect(url_for("detail", pid=pid))
            if hasattr(be(), "claim"):
                if not be().claim(pid, reviewer):  # atomic DB-level guard (multi-process safe)
                    flash(f"Proposal #{escape(pid)} is not pending; nothing applied.")
                    return redirect(url_for("detail", pid=pid))
            else:
                be().set_status(pid, "approved", decided_by=reviewer, decided_at=now(),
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
        rows = [r for r in rows if r["status"] in DECIDED]
        rows.sort(key=lambda r: str(r.get("decided_at") or ""), reverse=True)
        return page(HISTORY, rows=[(r, result_info(r)) for r in rows])

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", 5050)), debug=False)
