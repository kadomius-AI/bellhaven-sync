"""Build the read-only static demo of the review app into site/demo/.

Runs the pipeline in-process against the fake devserver (no network, temp DB), applies
some proposals and rejects one, then renders the review app pages with Flask's test
client and rewrites them into static, form-free HTML.

Usage: python scripts/build_demo_site.py
"""
import html as _html
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
FAKE_BASE = "http://devserver.test"
os.environ["BH_BASE_URL"] = FAKE_BASE          # app.server reads this at import time
os.environ.pop("BH_TOKEN", None)
os.environ.pop("BH_CRM_ACCOUNT_URL", None)

import executor  # noqa: E402
import pipeline  # noqa: E402
import store  # noqa: E402
from app.server import DefaultBackend, create_app  # noqa: E402
from bellhaven.scraper import scrape_locations  # noqa: E402
from crm_client import CRMClient  # noqa: E402
from devserver.app import create_app as create_devserver  # noqa: E402

TOKEN = "demo-token"
OUT = ROOT / "site" / "demo"
APPLY_KINDS = ("field_fix", "reparent", "duplicate")
DEMO_CSS = """<style id=demo-css>
.demo-banner{position:sticky;top:0;z-index:100;display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;
 justify-content:space-between;background:#1f2937;color:#f9fafb;padding:9px 24px;font:14px/1.4 system-ui,-apple-system,Segoe UI,sans-serif;
 box-shadow:0 1px 4px rgba(0,0,0,.25)}
.demo-banner b{color:#fde68a}.demo-banner a{color:#93c5fd;text-decoration:none;font-weight:600}.demo-banner a:hover{text-decoration:underline}
.demo-banner .dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#f59e0b;margin-right:8px;vertical-align:middle}
.demo-tour{margin:16px 0;padding:14px 18px;border:1px solid #c7d2fe;background:linear-gradient(180deg,#eef2ff,#f8faff);border-radius:10px}
.demo-tour h3{margin:0 0 8px;font-size:15px}.demo-tour ol{margin:0;padding-left:20px}.demo-tour li{margin:5px 0}
.demo-tour .hint{color:#5b6475;font-size:13px;margin:8px 0 0}
.demo-disabled{margin:16px 0;padding:14px 18px;border:2px dashed #d1d5db;border-radius:10px;background:#f9fafb;color:#4b5563}
.demo-disabled h3{margin:0 0 6px;font-size:15px;color:#374151}.demo-disabled .btns{margin-top:10px;display:flex;gap:8px;flex-wrap:wrap}
.demo-disabled .btn{display:inline-block;padding:7px 14px;border-radius:6px;border:1px solid #d1d5db;background:#e5e7eb;color:#9ca3af;
 font-weight:600;cursor:not-allowed;user-select:none}
.demo-nolink{color:inherit}
.tbl-wrap,.kv-wrap{overflow-x:auto;max-width:100%}
.kv td.mono,.diff-tbl td{overflow-wrap:anywhere;word-break:break-word}
@media not (prefers-color-scheme:dark){.badge.kind.k-new{color:color-mix(in srgb,var(--kc) 85%,#000)}}
</style>"""
BANNER = ('<div class=demo-banner role=note><span><span class=dot></span><b>Read-only demo</b> &middot; fake practice data '
          '&middot; approvals disabled</span><a href="../index.html">&larr; Back to the project page</a></div>')
DISABLED = ('<div class=demo-disabled><h3>Reviewer decision (disabled in this demo)</h3>'
            '<div>In the live app the reviewer enters their name and an optional note, then either '
            '<b>approves</b> (the steps above run against the CRM and the result is logged) or <b>rejects</b> '
            '(a reason is required and nothing changes in the CRM).</div>'
            '<div class=btns><span class=btn aria-disabled=true>Approve and apply</span>'
            '<span class=btn aria-disabled=true>Approve &amp; next &rarr;</span>'
            '<span class=btn aria-disabled=true>Reject</span></div></div>')
JK = ('<script>document.addEventListener("keydown",function(e){'
      'if(e.ctrlKey||e.metaKey||e.altKey||/INPUT|TEXTAREA|SELECT/.test((e.target||{}).tagName||""))return;'
      'var g=function(i){var el=document.getElementById(i);if(el&&el.href)location.href=el.href;};'
      'if(e.key==="j")g("next");else if(e.key==="k")g("prev");});</script>')

# ---------------------------------------------------------------- explanatory layer (demo only)
EXPLAIN_CSS = """<style id=demo-explain-css>
.demo-explain{margin:16px 0;border:1px solid #c7d2fe;border-radius:12px;background:#f8faff;color:#1f2937;
 font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;box-shadow:0 4px 18px rgba(30,41,59,.08)}
.demo-explain>details>summary{cursor:pointer;padding:12px 16px;font-weight:700;list-style:none;display:flex;justify-content:space-between;gap:8px}
.demo-explain>details>summary::-webkit-details-marker{display:none}
.demo-explain>details>summary::after{content:"\\25BE";transition:transform .2s}.demo-explain>details:not([open])>summary::after{transform:rotate(-90deg)}
.demo-explain .ex-body{padding:0 16px 14px}.demo-explain h4{margin:12px 0 4px;font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:#4f46e5}
.demo-explain p{margin:4px 0}.demo-explain ol,.demo-explain ul{margin:4px 0;padding-left:20px}.demo-explain li{margin:3px 0}
.demo-explain .safe{border-left:3px solid #16a34a;background:#f0fdf4;padding:6px 10px;border-radius:0 6px 6px 0}
.demo-explain code{font-size:12px;background:#eef2ff;padding:1px 4px;border-radius:4px}
@media (min-width:1180px){body.has-explain main{margin-right:372px!important}
 .demo-explain{position:fixed;right:18px;top:110px;width:340px;max-height:calc(100vh - 128px);overflow:auto;margin:0;z-index:50}}
@media (prefers-color-scheme:dark){.demo-explain{background:#111827;color:#e5e7eb;border-color:#374151}
 .demo-explain .safe{background:#052e16}.demo-explain code{background:#1e1b4b}.demo-explain h4{color:#a5b4fc}}
.demo-steps{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:10px 0;font:14px system-ui,sans-serif}
.demo-steps a,.demo-steps .off{padding:5px 12px;border:1px solid #c7d2fe;border-radius:999px;text-decoration:none;font-weight:600}
.demo-steps .off{opacity:.4}.demo-steps .pos{font-weight:700}
.demo-steps .track{flex:1;min-width:80px;max-width:220px;height:6px;background:#e5e7eb;border-radius:3px;overflow:hidden}
.demo-steps .track span{display:block;height:100%;background:#6366f1;border-radius:3px}
[data-tip]{position:relative;cursor:help}
[data-tip]:hover::after,[data-tip]:focus-visible::after{content:attr(data-tip);position:absolute;left:0;top:calc(100% + 6px);z-index:200;
 width:max-content;max-width:280px;white-space:normal;padding:8px 10px;border-radius:8px;background:#111827;color:#f9fafb;
 font:500 12.5px/1.45 system-ui,sans-serif;text-transform:none;letter-spacing:0;box-shadow:0 6px 20px rgba(0,0,0,.25)}
.demo-in{animation:demoIn .45s ease-out both}
@keyframes demoIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
@media (prefers-reduced-motion:reduce){.demo-in{animation:none}.demo-explain summary::after{transition:none}}
</style>"""
KIND_TIPS = {
    "k-new": "New account: a location on the website that no CRM account matches at score 0.72 or higher. Approving creates one account under the Bellhaven parent.",
    "k-dup": "Duplicate: two or more CRM accounts match one website location. Extras are marked Inactive and linked to the survivor; nothing is deleted.",
    "k-chow": "Re-parent / CHOW: the account sits under the wrong parent. With revenue or open AR it is a change of ownership (new account created, old kept); otherwise it is simply moved.",
    "k-fix": "Field fix: the account matches (score 0.72 or higher) but the website has newer details; only the changed fields are written.",
}
KIND_TIPS_BY_TEXT = {"needs review": "Needs review: the best candidate scored 0.50 to 0.72, plausible but unproven. It is flagged for a human, never merged automatically.",
                     "stale": "Stale: a CRM account under the Bellhaven parent that no website location matches. Marked Inactive only if it has no revenue or AR; the parent is never touched.",
                     "parent conflict": "Parent conflict: more than one account looks like the Bellhaven parent. The primary is kept; the other is flagged Needs Review."}
STATUS_TIPS = {"pending": "Pending: waiting for a reviewer. Nothing has changed in the CRM yet.",
               "applied": "Applied: approved and every step ran successfully against the CRM; the result is in the audit log.",
               "rejected": "Rejected: a reviewer declined it with a reason. Nothing changed in the CRM.",
               "failed": "Failed: approved, but a CRM call errored. Logged with the error so it can be retried.",
               "applying": "Applying: approved and currently running against the CRM.",
               "approved": "Approved: about to run against the CRM.",
               "superseded": "Superseded: a newer pipeline run replaced this proposal."}
METER_TIP = ("Matcher confidence. 0.72 or higher = same community (match); 0.50 to 0.72 = plausible but unproven, routed to "
             "human review; below 0.50 = no match. Bar colours: green 85%+, amber 60-85%, red under 60%.")
DEMO_JS = """<script id=demo-js>(function(){
var KT=%s,KX=%s,ST=%s,MT=%s;
function tip(el,t){if(!t)return;el.setAttribute("data-tip",t);el.removeAttribute("title");el.tabIndex=0;el.setAttribute("aria-label",(el.textContent||"").trim()+". "+t);}
document.querySelectorAll(".badge.kind").forEach(function(b){var t="";for(var k in KT)if(b.classList.contains(k))t=KT[k];
 var x=(b.textContent||"").trim().toLowerCase();if(KX[x])t=KX[x];tip(b,t||b.title);});
document.querySelectorAll(".badge[class*=st-]").forEach(function(b){var m=b.className.match(/st-(\\w+)/);if(m)tip(b,ST[m[1]]);});
document.querySelectorAll(".meter").forEach(function(m){tip(m,(m.title?m.title+". ":"")+MT);});
var ex=document.querySelector(".demo-explain details");
if(ex&&window.matchMedia&&window.matchMedia("(max-width:1179px)").matches)ex.removeAttribute("open");
if(ex)document.body.classList.add("has-explain");
if(!(window.matchMedia&&window.matchMedia("(prefers-reduced-motion: reduce)").matches)){
 var els=document.querySelectorAll("main .card, main tr.row, .demo-tour, .demo-explain, .demo-steps");
 Array.prototype.forEach.call(els,function(el,i){el.style.animationDelay=Math.min(i,14)*45+"ms";el.classList.add("demo-in");});}
})();</script>""" % (json.dumps(KIND_TIPS), json.dumps(KIND_TIPS_BY_TEXT), json.dumps(STATUS_TIPS), json.dumps(METER_TIP))


def _e(x):
    return _html.escape(str(x), quote=True)


def _money(v):
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return "-"


def _acts(p):
    a = p.get("payload")
    if isinstance(a, (str, bytes)):
        try:
            a = json.loads(a)
        except ValueError:
            a = []
    return [x for x in (a or []) if isinstance(x, dict)]


def _ev(p):
    e = p.get("evidence")
    if isinstance(e, (str, bytes)):
        try:
            e = json.loads(e)
        except ValueError:
            e = {}
    return e if isinstance(e, dict) else {}


def explain(p):
    """Plain-English explanation panel for one proposal (built only from its stored payload/evidence)."""
    kind, ev, acts = p.get("kind"), _ev(p), _acts(p)
    crm = ev.get("crm")
    crms = crm if isinstance(crm, list) else ([crm] if isinstance(crm, dict) else [])
    c0 = crms[0] if crms else {}
    web = ev.get("website") or {}
    reasons = [r for r in (ev.get("reasons") or []) if r] or [
        r.strip() for r in re.split(r";\s*", ev.get("reasoning") or "") if r.strip()]
    conf = p.get("confidence")
    cs = f"{conf:.2f}" if isinstance(conf, (int, float)) else "n/a"
    nm = web.get("name") or c0.get("name") or p.get("location_key") or "this location"
    acc = p.get("account_id") or c0.get("id") or "-"
    rev, ar = c0.get("lifetime_revenue"), c0.get("outstanding_ar")
    chow = _is_chow(p)
    found, safe = "", []
    if kind == "new_account":
        found = (f"The website lists <b>{_e(nm)}</b>, but no CRM account matched it at the 0.72 threshold, "
                 f"so a new account is proposed under parent <code>{_e(ev.get('parent_account_id') or '-')}</code>.")
        bc = ev.get("best_candidates") or []
        if bc:
            found += f" The closest existing account, <code>{_e(bc[0].get('id'))}</code>, scored only {bc[0].get('score', 0):.2f}."
        safe = ["Nothing existing is modified: this only adds one account.",
                "Near-misses (0.50-0.72) get a separate Needs Review proposal instead of being merged, so a person decides."]
    elif kind == "duplicate":
        surv = p.get("account_id")
        found = (f"{len(crms)} CRM accounts all describe <b>{_e(nm)}</b>. Survivor <code>{_e(surv)}</code> was chosen "
                 f"by revenue, active status and correct parent.")
        safe = ["Duplicates are <b>never deleted</b>: the extra account is set Inactive and points to the survivor via "
                "<code>duplicate_of_account</code>, so history, revenue and AR stay intact.",
                "Old values are recorded in the audit log and can be restored."]
    elif kind == "reparent" and chow:
        found = (f"<b>{_e(nm)}</b> (<code>{_e(acc)}</code>) sits under a different operator's parent but now appears on the "
                 f"Bellhaven website: a <b>change of ownership (CHOW)</b>.")
        safe = [f"CHOW branch: the old account has lifetime revenue <b>{_money(rev)}</b> and open AR <b>{_money(ar)}</b>. "
                "Because money is still owed under the previous operator, the old account is left exactly as it is "
                "(parent, status, balances) except for a <code>chow_current_account</code> link to the new account.",
                "The new account is created under the Bellhaven parent, so new business is tracked separately from old receivables."]
    elif kind == "reparent":
        found = f"<b>{_e(nm)}</b> (<code>{_e(acc)}</code>) matches a Bellhaven location but sits under the wrong parent."
        safe = [f"CHOW check: revenue {_money(rev)}, AR {_money(ar)}. The CHOW rule needs both revenue and open AR above "
                "zero, so this is a simple move: no old operator's receivables get mixed into the Bellhaven account history.",
                "Only <code>parent_id</code> (and a note) change; the previous value is kept in the audit log."]
    elif kind == "field_fix":
        diffs = ev.get("diffs") or {}
        found = (f"<code>{_e(acc)}</code> matches <b>{_e(nm)}</b> (score {cs}), but "
                 f"{len(diffs) or 'some'} field(s) differ from the website: " + ", ".join(_e(k) for k in diffs) + ".")
        safe = ["Only the changed fields are written; every other field is untouched.",
                "The old values are stored with the proposal, so the change is reversible."]
    elif kind == "needs_review":
        found = (f"<code>{_e(acc)}</code> might be <b>{_e(nm)}</b>, but its score ({cs}) is in the 0.50-0.72 "
                 "review band: plausible, not proven.")
        safe = ["Nothing is merged or moved automatically: the account is only flagged <b>Needs Review</b> with a note.",
                "A human confirms or rejects the link."]
    elif kind == "stale":
        found = (f"<code>{_e(acc)}</code> ({_e(c0.get('name') or '')}) is under the Bellhaven parent, but no website "
                 "location matches it at 0.72 or higher.")
        safe = [f"It has revenue {_money(rev)} and AR {_money(ar)}; only accounts with no money attached are marked "
                "Inactive, otherwise they are just flagged.",
                "The <b>parent is left untouched</b> and nothing is deleted, so a sale or rebrand can be handled later."]
    elif kind == "parent_conflict":
        found = (f"More than one account looks like the Bellhaven parent ({_e(', '.join(ev.get('candidates') or []))}). "
                 "The primary was chosen by child count, active status and revenue.")
        safe = ["The decoy parent is only flagged Needs Review with a note; no children are moved and nothing is deleted."]
    else:
        found = _e(ev.get("summary") or "See the evidence below.")
    changes = []
    for a in acts:
        f = a.get("fields") or {}
        keys = ", ".join(_e(k) for k in f if k != "note") or "note"
        if a.get("op") == "create":
            changes.append(f"Create a new account <b>{_e(f.get('name', ''))}</b> under parent <code>{_e(f.get('parent_id', '-'))}</code>.")
        elif a.get("op") == "update":
            changes.append(f"Update <code>{_e(a.get('account_id'))}</code>: {keys} (plus an explanatory note).")
        else:
            changes.append(f"{_e(a.get('op'))} on <code>{_e(a.get('account_id', '-'))}</code>.")
    status = p.get("status")
    when = {"applied": "These steps have already run (approved in this demo).",
            "rejected": "A reviewer rejected this, so none of these steps ran.",
            "pending": "Nothing has run yet: these steps wait for a reviewer's approval."}.get(status, "")
    li = lambda xs: "".join(f"<li>{x}</li>" for x in xs)
    return ('<aside class=demo-explain aria-label="Explain this proposal"><details open><summary>Explain this proposal</summary>'
            '<div class=ex-body>'
            f'<h4>What was found</h4><p>{found}</p>'
            f'<h4>Why the matcher thinks so</h4><ol>{li([_e(r) for r in reasons[:3]]) or "<li>No reasons recorded.</li>"}</ol>'
            f'<p class=muted>Confidence {cs} (match at 0.72, review band 0.50-0.72).</p>'
            f'<h4>What will change in the CRM</h4><ul>{li(changes) or "<li>No CRM changes.</li>"}</ul><p class=muted>{when}</p>'
            f'<h4>Why it is safe</h4><div class=safe><ul>{li(safe) or "<li>Every step is logged with the old values.</li>"}</ul></div>'
            '</div></details></aside>')


def step_nav(ids, pid):
    i, n = ids.index(pid), len(ids)
    link = lambda j, txt, rel: (f'<a href="proposal-{ids[j]}.html" rel={rel}>{txt}</a>' if 0 <= j < n
                                else f'<span class=off aria-disabled=true>{txt}</span>')
    return (f'<nav class=demo-steps aria-label="Proposal navigation">{link(i - 1, "&larr; Prev", "prev")}'
            f'<span class=pos>Proposal {i + 1} of {n}</span><span class=track aria-hidden=true>'
            f'<span style="width:{(i + 1) * 100 / n:.0f}%"></span></span>{link(i + 1, "Next &rarr;", "next")}</nav>')


def enhance(html, extra_top=""):
    html = re.sub(r"</head\s*>", lambda m: EXPLAIN_CSS + "</head>", html, count=1, flags=re.I)
    if extra_top:
        new, n = re.subn(r"(<div class=title-row>)", lambda m: extra_top + m.group(1), html, count=1)
        html = new if n else re.sub(r"(<main\b[^>]*>)", lambda m: m.group(1) + extra_top, html, count=1)
    return re.sub(r"</body\s*>", lambda m: DEMO_JS + "</body>", html, count=1, flags=re.I)



class _Resp:
    def __init__(self, r):
        self.status_code, self.headers, self.content = r.status_code, r.headers, r.data
        self.text = r.get_data(as_text=True)
        self._r = r

    def json(self):
        return self._r.get_json()


class _Session:
    def __init__(self, client):
        self.c, self.headers = client, {}

    def request(self, method, url, params=None, json=None, timeout=None):
        return _Resp(self.c.open(urlsplit(url).path, method=method, query_string=params,
                                 json=json, headers=dict(self.headers)))


def populate(db):
    tc = create_devserver(token=TOKEN).test_client()
    crm = CRMClient(FAKE_BASE, TOKEN, session=_Session(tc), max_retries=0)

    def fetch(url):
        parts = urlsplit(url)
        return tc.get(parts.path, query_string=parts.query).get_data(as_text=True)

    locs = scrape_locations(FAKE_BASE, fetch=fetch)
    pipeline.run(db_path=db, crm=crm, locations=locs, out=io.StringIO())
    conn = store.connect(db)
    rejected = False
    for p in store.list_proposals(conn, "pending"):
        if p["kind"] in APPLY_KINDS:
            assert store.claim_for_apply(conn, p["id"], decided_by="demo-reviewer")
            res = executor.apply_proposal(crm, store.get_proposal(conn, p["id"]), conn)
            assert res["ok"], res
        elif p["kind"] == "stale" and not rejected:
            store.set_status(conn, p["id"], "rejected", decided_by="demo-reviewer",
                             result={"reject_reason": "Demo: still listed under a new brand; check before closing."})
            rejected = True
    return conn


def _local_href(url):
    """Map an app URL to its static page, or None if there is no static equivalent."""
    if url.startswith(("#", "../", "mailto:")) or re.match(r"[\w-]+\.html", url):
        return url
    if not url.startswith("/") or url.startswith("//"):
        return None
    path = urlsplit(url).path.rstrip("/") or "/"
    if urlsplit(url).query:
        return None
    if path == "/":
        return "index.html"
    if path == "/history":
        return "history.html"
    m = re.fullmatch(r"/proposal/([^/]+)", path)
    return f"proposal-{m.group(1)}.html" if m else None


def _rewrite_anchor(m):
    attrs, inner = m.group(1), m.group(2)
    hm = re.search(r'\bhref\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', attrs)
    if not hm:
        return m.group(0)
    new = _local_href(next((g for g in hm.groups() if g is not None), ""))
    if new is None:  # filters, CRM deep links, API paths: keep the text, drop the link
        return f"<span class=demo-nolink>{inner}</span>"
    attrs = attrs[:hm.start()] + f'href="{new}"' + attrs[hm.end():]
    attrs = re.sub(r'\s(?:target|rel)\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', "", attrs)
    return f"<a{attrs}>{inner}</a>"


def staticize(html, tour=""):
    # every form goes: write forms (POST) become one disabled placeholder per page, GET filter forms vanish
    placed = []

    def form(m):
        if re.search(r'method\s*=\s*["\']?post', m.group(1), re.I) and not placed:
            placed.append(1)
            return "\x00DISABLED\x00"
        return ""
    html = re.sub(r"<form\b([^>]*)>.*?</form\s*>", form, html, flags=re.S | re.I)
    html = re.sub(r"</?form\b[^>]*>", "", html, flags=re.I)  # stray/unbalanced tags
    # a wrapper left holding only the placeholder (e.g. <div class=cols>) collapses into it
    html = re.sub(r"<div\b[^>]*>\s*\x00DISABLED\x00\s*</div>", DISABLED, html)
    html = html.replace("\x00DISABLED\x00", DISABLED)
    # loose controls / secrets outside forms
    html = re.sub(r"<input\b[^>]*name\s*=\s*[\"']?csrf[^>]*>", "", html, flags=re.I)
    html = re.sub(r"<(button|select|textarea)\b.*?</\1\s*>", "", html, flags=re.S | re.I)
    html = re.sub(r"<input\b[^>]*>", "", html, flags=re.I)
    html = re.sub(r'\s(?:on\w+)\s*=\s*(?:"[^"]*"|\'[^\']*\')', "", html, flags=re.I)
    # links
    html = re.sub(r"<a\b([^>]*)>(.*?)</a\s*>", _rewrite_anchor, html, flags=re.S | re.I)
    html = re.sub(r'\b(src|action)\s*=\s*"/(?!/)[^"]*"', "", html)
    # keyboard: only j/k navigation survives; drop approve/reject shortcut hints
    html = re.sub(r"<script\b.*?</script\s*>", "", html, flags=re.S | re.I)
    html = re.sub(r"(?:&nbsp;|\s)*\|?(?:&nbsp;|\s)*<kbd>a</kbd>[^<]*approve[^<]*(?:<kbd>r</kbd>[^<]*reject)?", "", html)
    html = re.sub(r"<title>(.*?)</title>", r"<title>\1 (read-only demo)</title>", html, count=1, flags=re.S)
    html = re.sub(r"</head\s*>", DEMO_CSS + "</head>", html, count=1, flags=re.I)
    html = re.sub(r"(<body\b[^>]*>)", lambda m: m.group(1) + BANNER, html, count=1, flags=re.I)
    if tour:  # after the first heading inside main, else at the top of main/body
        for pat in (r"(<main\b[^>]*>.*?</h[12]>)", r"(<main\b[^>]*>)", r"(<div class=demo-banner.*?</div>)"):
            new, n = re.subn(pat, lambda m: m.group(1) + tour, html, count=1, flags=re.S | re.I)
            if n:
                html = new
                break
    html = re.sub(r"</body\s*>", JK + "</body>", html, count=1, flags=re.I)
    return html


def _is_chow(p):
    import json
    acts = p.get("payload_json", p.get("payload")) or []
    if isinstance(acts, (str, bytes)):
        try:
            acts = json.loads(acts)
        except ValueError:
            return False
    acts = [a for a in acts if isinstance(a, dict)] if isinstance(acts, list) else []
    return any(a.get("op") == "create" for a in acts) and any(
        "chow_current_account" in (a.get("fields") or {}) for a in acts)


def build_tour(props):
    def pick(pred):
        for want in ("pending", None):
            for p in props:
                if pred(p) and (want is None or p["status"] == want):
                    return p
        return None
    stops = [
        (pick(_is_chow), "Change of ownership (CHOW)",
         "a location changed hands, so the old account is preserved and a new account is created and linked."),
        (pick(lambda p: p["kind"] == "duplicate"), "Duplicate",
         "several CRM accounts describe one location; the extras are merged into the survivor."),
        (pick(lambda p: p["kind"] == "field_fix"), "Field fix",
         "the website lists newer details (phone, address...) than the CRM; only the changed fields are updated."),
    ]
    items = "".join(f'<li><a href="proposal-{p["id"]}.html"><b>{label}</b> &middot; #{p["id"]}</a> &mdash; {why}</li>'
                    for p, label, why in stops if p)
    if not items:
        return ""
    return ('<div class=demo-tour><h3>Guided tour: three proposals worth opening</h3><ol>' + items +
            '</ol><p class=hint>Each page shows the evidence, a before/after diff and the exact CRM steps that would run. '
            'On a proposal page press <kbd>j</kbd> / <kbd>k</kbd> for next / previous.</p></div>')


# light-mode palette fixes (WCAG AA 4.5:1 for badge text and muted text); dark mode is untouched
LIGHT_TOKENS = {
    "--text-3:#64748b;": "--text-3:#5b6577;",
    "--k-fix:#2563eb;": "--k-fix:#1d4ed8;", "--k-chow:#d97706;": "--k-chow:#92400e;",
    "--k-dup:#7c3aed;": "--k-dup:#6d28d9;", "--k-new:#059669;": "--k-new:#047857;",
    "--k-stale:#64748b;": "--k-stale:#475569;", "--k-rev:#ea580c;": "--k-rev:#9a3412;",
    "--k-par:#dc2626;": "--k-par:#b91c1c;", "--k-unknown:#64748b}": "--k-unknown:#475569}",
}
PUBLIC_BASE = "https://bellhaven.example"


def polish(html):
    """Post-process a finished demo page: a11y palette, heading levels, phone overflow, fixture host."""
    for old, new in LIGHT_TOKENS.items():
        html = html.replace(old, new, 1)
    # pages go h1 -> h3/h4; shift h3->h2 and h4->h3 in tags and CSS selectors alike (pages have no h2)
    assert "<h2" not in html
    html = re.sub(r"\bh([34])\b", lambda m: f"h{int(m.group(1)) - 1}", html)
    # every diff table scrolls inside its own wrapper on narrow screens
    html = re.sub(r'(?<!<div class=tbl-wrap style="box-shadow:none">)(<table class=diff-tbl>.*?</table>)',
                  r"<div class=tbl-wrap>\1</div>", html, flags=re.S)
    return html.replace(FAKE_BASE, PUBLIC_BASE)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "state.db")
        conn = populate(db)
        app = create_app(backend=DefaultBackend(db), secret_key="demo-static")
        tc = app.test_client()
        OUT.mkdir(parents=True, exist_ok=True)
        for f in OUT.glob("*.html"):
            f.unlink()
        pages = {"index.html": "/", "history.html": "/history"}
        for p in store.list_proposals(conn, None):
            pages[f"proposal-{p['id']}.html"] = f"/proposal/{p['id']}"
        tour = build_tour([dict(p) for p in store.list_proposals(conn, None)])
        ids = [p["id"] for p in store.list_proposals(conn, None)]
        for name, path in pages.items():
            r = tc.get(path)
            assert r.status_code == 200, (path, r.status_code)
            html = staticize(r.get_data(as_text=True), tour=tour if name == "index.html" else "")
            top = ""
            if name.startswith("proposal-"):
                pid = name[len("proposal-"):-len(".html")]
                top = step_nav(ids, pid) + explain(dict(store.get_proposal(conn, pid)))
            html = enhance(html, top)
            html = polish(html)
            (OUT / name).write_text(html, encoding="utf-8")
        conn.close()
    print(f"wrote {len(pages)} pages to {OUT}")


if __name__ == "__main__":
    main()
