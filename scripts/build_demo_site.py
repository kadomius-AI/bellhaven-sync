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
BANNER = ('<div style="background:#fff4c4;border-bottom:1px solid #e0c060;padding:10px 24px;font-size:14px">'
          '<b>Read-only demo on fake data &mdash; approvals are disabled.</b> '
          'Generated from the bundled practice dataset (devserver seed), not the live CRM. '
          '<a href="../index.html">&larr; Back to the project page</a></div>')
DISABLED = ('<div class="card" style="border-left:4px solid #e0a000"><b>Read-only demo on fake data &mdash; '
            'approvals are disabled.</b> In the real app, Approve &amp; apply and Reject (reason required) '
            'forms appear here.</div>')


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


def staticize(html, page_name=None):
    # links
    html = re.sub(r'href="/proposal/([^"/?#]+)"', r'href="proposal-\1.html"', html)
    html = html.replace('href="/history"', 'href="history.html"').replace('href="/"', 'href="index.html"')
    # query-string filter links have no static equivalent: keep the text, drop the link
    html = re.sub(r'<a ([^>]*?)href="\?[^"]*"([^>]*)>', r'<a \1\2>', html)
    # CRM browser deep links point at the fake devserver: drop them
    html = re.sub(r'<a [^>]*href="' + re.escape(FAKE_BASE) + r'[^"]*"[^>]*>(.*?)</a>', r'<span>\1</span>', html)
    # approve/reject forms -> notice; the filter form on the queue -> removed
    html = re.sub(r'<div class=cols>\s*<form method=post.*?</form>\s*</div>', DISABLED, html, flags=re.S)
    html = re.sub(r'<form\b.*?</form>', '', html, flags=re.S)
    html = re.sub(r'<input type=hidden name=csrf[^>]*>', '', html)
    # keyboard: keep j/k navigation only
    html = re.sub(r'<script>.*?</script>', '<script>document.addEventListener("keydown",function(e){'
                  'if(e.ctrlKey||e.metaKey||e.altKey)return;var g=function(i){var el=document.getElementById(i);'
                  'if(el)location.href=el.href;};if(e.key==="j")g("next");else if(e.key==="k")g("prev");});</script>',
                  html, flags=re.S)
    html = html.replace("&nbsp;|&nbsp; <kbd>a</kbd> approve &nbsp;<kbd>r</kbd> reject", "")
    html = html.replace("<title>Bellhaven review</title>", "<title>Bellhaven review (read-only demo)</title>")
    html = html.replace("<body>", "<body>" + BANNER, 1)
    return html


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
        for name, path in pages.items():
            r = tc.get(path)
            assert r.status_code == 200, (path, r.status_code)
            (OUT / name).write_text(staticize(r.get_data(as_text=True)), encoding="utf-8")
        conn.close()
    print(f"wrote {len(pages)} pages to {OUT}")


if __name__ == "__main__":
    main()
