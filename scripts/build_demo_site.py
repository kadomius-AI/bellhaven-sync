"""Build the read-only static demo of the review app into site/demo/.

Runs the pipeline in-process against the fake devserver (no network, temp DB), applies
some proposals and rejects one, then renders the review app pages with Flask's test
client and rewrites them into static, form-free HTML.

Usage: python scripts/build_demo_site.py
"""
import io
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
        for name, path in pages.items():
            r = tc.get(path)
            assert r.status_code == 200, (path, r.status_code)
            html = staticize(r.get_data(as_text=True), tour=tour if name == "index.html" else "")
            (OUT / name).write_text(html, encoding="utf-8")
        conn.close()
    print(f"wrote {len(pages)} pages to {OUT}")


if __name__ == "__main__":
    main()
