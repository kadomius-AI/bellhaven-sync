#!/usr/bin/env python3
"""Static + browser QA for the GitHub Pages site under site/.

Usage:
    python scripts/check_site.py [site_dir] [--browser] [--json OUT]

Static checks (always):
  * relative links / asset refs (href, src, srcset, url(...) in CSS) resolve
  * external hosts outside the allowlist are flagged
  * secrets-ish strings ("bh_py", "Bearer ", "api_key"), <form, csrf
  * page weight per HTML page (page + local assets it references) and total
Browser checks (--browser, needs playwright + chromium):
  * load each page at 1366 and 390 widths; console errors / page errors / failed requests
  * horizontal overflow
  * prefers-reduced-motion: running animations/transitions still active
  * a11y: html[lang], img alt, heading order, axe-core (color-contrast etc.) from cdn.jsdelivr.net

Exit code 1 if any ERROR finding exists.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

ALLOWED_HOSTS = {
    "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "fonts.googleapis.com",
    "fonts.gstatic.com", "github.com", "kadomius-ai.github.io", "img.shields.io",
}
SECRET_PATTERNS = [
    ("ERROR", "possible secret", re.compile(r"bh_py")),
    ("ERROR", "possible secret", re.compile(r"Bearer [A-Za-z0-9._\-]{8,}")),
    ("WARN", "'Bearer ' text", re.compile(r"Bearer ")),
    ("WARN", "api_key mention", re.compile(r"api_key", re.I)),
    ("WARN", "<form element (static site should not post anywhere)", re.compile(r"<form\b", re.I)),
    ("WARN", "csrf mention", re.compile(r"csrf", re.I)),
]
TEXT_EXT = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".svg", ".md", ".txt", ".xml"}
AXE_URL = "https://cdn.jsdelivr.net/npm/axe-core@4.10.2/axe.min.js"

findings: list[dict] = []


def add(sev, check, file, msg, fix=""):
    findings.append({"severity": sev, "check": check, "file": str(file), "msg": msg, "fix": fix})


class RefParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, str, int]] = []  # (attr, value, line)
        self.ids: set[str] = set()
        self.inline_css: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        line = self.getpos()[0]
        d = dict(attrs)
        if d.get("id"):
            self.ids.add(d["id"])
        if tag == "a" and d.get("name"):
            self.ids.add(d["name"])
        for a in ("href", "src", "poster", "data", "action"):
            if d.get(a):
                if tag == "meta":
                    continue
                self.refs.append((f"{tag}[{a}]", d[a].strip(), line))
        if d.get("srcset"):
            for part in d["srcset"].split(","):
                u = part.strip().split(" ")[0]
                if u:
                    self.refs.append((f"{tag}[srcset]", u, line))
        if d.get("style"):
            self.inline_css.append(d["style"])
        if tag == "meta" and (d.get("property") or d.get("name", "")).lower() in ("og:image", "twitter:image"):
            self.refs.append(("meta[og:image]", (d.get("content") or "").strip(), line))
        self._in_style = tag == "style"

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self.inline_css.append(data)


CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)")
CSS_IMPORT = re.compile(r"@import\s+['\"]([^'\"]+)['\"]")
JS_URL = re.compile(r"""(?:fetch|import)\s*\(\s*['"]([^'"]+)['"]""")
ABS_URL = re.compile(r"https?://[A-Za-z0-9.\-]+(?::\d+)?[^\s'\"<>)]*")


def resolve_local(site: Path, page: Path, url: str) -> Path | None:
    p = urlparse(url)
    path = unquote(p.path)
    if not path:
        return page
    base = site if path.startswith("/") else page.parent
    target = (base / path.lstrip("/")).resolve()
    if target.is_dir() or path.endswith("/"):
        target = target / "index.html"
    return target


def static_checks(site: Path) -> dict[Path, int]:
    site = site.resolve()
    files = [f for f in site.rglob("*") if f.is_file()]
    pages = sorted(f for f in files if f.suffix.lower() in (".html", ".htm"))
    id_cache: dict[Path, set[str]] = {}
    weights: dict[Path, int] = {}

    def ids_of(p: Path) -> set[str]:
        if p not in id_cache:
            rp = RefParser()
            try:
                rp.feed(p.read_text(errors="replace"))
            except Exception:
                pass
            id_cache[p] = rp.ids
        return id_cache[p]

    # external hosts + secrets across all text files
    for f in files:
        if f.suffix.lower() not in TEXT_EXT:
            continue
        text = f.read_text(errors="replace")
        rel = f.relative_to(site.parent)
        for m in ABS_URL.finditer(text):
            host = urlparse(m.group(0)).hostname or ""
            if host in ALLOWED_HOSTS or host.endswith((".w3.org", ".example")) or host in ("www.w3.org",):
                continue
            ln = text.count("\n", 0, m.start()) + 1
            sev = "ERROR" if host in ("localhost", "127.0.0.1", "0.0.0.0") else "WARN"
            add(sev, "external-host", f"{rel}:{ln}", f"non-allowlisted host {host!r} ({m.group(0)[:80]})",
                "Remove, vendor locally, or switch to an allowlisted CDN; for plain citations, confirm and allowlist.")
        for sev, label, pat in SECRET_PATTERNS:
            for m in pat.finditer(text):
                ln = text.count("\n", 0, m.start()) + 1
                snippet = text[max(0, m.start() - 20): m.end() + 20].replace("\n", " ")
                add(sev, "secrets/forms", f"{rel}:{ln}", f"{label}: ...{snippet}...",
                    "Remove the token / redact (e.g. 'bh_py_****'); drop <form> or make it a no-op client-side widget.")

    for f in files:
        if f.suffix.lower() in (".py", ".sh", ".env", ".pyc", ".ipynb") or f.name in (".env", "Makefile"):
            add("WARN", "deploy-hygiene", f.relative_to(site.parent), "build/dev file inside site/ will be published to Pages",
                "Move it to scripts/ (or exclude it in the Pages upload step).")
    for f in files:
        if f.name.startswith("template") and f.suffix == ".html":
            add("WARN", "deploy-hygiene", f.relative_to(site.parent), "unrendered template inside site/ will be published",
                "Move templates out of site/ (e.g. scripts/walkthrough/).")

    # links + assets
    for page in pages:
        text = page.read_text(errors="replace")
        rp = RefParser()
        rp.feed(text)
        rel = page.relative_to(site.parent)
        refs = list(rp.refs)
        for css in rp.inline_css:
            refs += [("css url()", u, 0) for u in CSS_URL.findall(css)]
        refs += [("js fetch/import", u, 0) for u in JS_URL.findall(text)]
        local_assets: set[Path] = set()
        for kind, url, line in refs:
            if not url or url.startswith(("mailto:", "tel:", "javascript:", "data:", "blob:", "#!")) or "${" in url or "{{" in url:
                if url.startswith("javascript:") and kind.startswith("a["):
                    add("WARN", "links", f"{rel}:{line}", f"javascript: href {url[:40]}", "Use a <button>.")
                continue
            p = urlparse(url)
            if p.scheme in ("http", "https") or url.startswith("//"):
                continue
            if url.startswith("#"):
                frag = unquote(url[1:])
                if frag and frag not in ids_of(page):
                    add("ERROR", "links", f"{rel}:{line}", f"in-page anchor {url} has no matching id",
                        f"Add id=\"{frag}\" to the target section or fix the href.")
                continue
            target = resolve_local(site, page, url)
            if url.startswith("/"):
                add("WARN", "links", f"{rel}:{line}", f"root-absolute path {url} breaks under GitHub Pages project subpath",
                    "Use a relative path.")
            if not target.exists():
                add("ERROR", "links", f"{rel}:{line}", f"{kind} -> {url} does not resolve ({target.relative_to(site.parent) if target.is_relative_to(site.parent) else target})",
                    "Create the file or fix the path (paths are relative to the page's folder).")
                continue
            if not target.is_relative_to(site):
                add("ERROR", "links", f"{rel}:{line}", f"{url} escapes site/ (won't be deployed)",
                    "Copy the asset into site/ and reference it relatively.")
            if p.fragment and target.suffix in (".html", ".htm") and unquote(p.fragment) not in ids_of(target):
                add("WARN", "links", f"{rel}:{line}", f"{url}: fragment not found in target", "Fix anchor id.")
            if target != page and target.suffix not in (".html", ".htm"):
                local_assets.add(target)
        # CSS files' own url() refs
        for a in list(local_assets):
            if a.suffix == ".css":
                for u in CSS_URL.findall(a.read_text(errors="replace")) + CSS_IMPORT.findall(a.read_text(errors="replace")):
                    if u.startswith(("data:", "http", "//", "#")):
                        continue
                    t = resolve_local(site, a, u)
                    if t.exists():
                        local_assets.add(t)
                    else:
                        add("ERROR", "links", str(a.relative_to(site.parent)), f"css url({u}) does not resolve", "Fix path.")
        weights[page] = page.stat().st_size + sum(a.stat().st_size for a in local_assets if a.exists())

    total = sum(f.stat().st_size for f in files)
    for page, w in weights.items():
        rel = page.relative_to(site.parent)
        if w > 2_000_000:
            add("ERROR", "weight", rel, f"page weight {w/1024:.0f} KiB > 2 MiB", "Compress/resize images (WebP, <=1600px), lazy-load.")
        elif w > 750_000:
            add("WARN", "weight", rel, f"page weight {w/1024:.0f} KiB > 750 KiB", "Compress images / split heavy inline data.")
    weights[Path("__total__")] = total
    return weights


def load_axe() -> str:
    """Fetch axe-core via urllib (respects HTTPS_PROXY / SSL_CERT_FILE); cache in /tmp."""
    import os
    import ssl
    import urllib.request
    import os as _os
    cache = Path(_os.environ.get("AXE_JS", "/tmp/axe-core-4.10.2.min.js"))
    if cache.exists() and cache.stat().st_size > 10000:
        return cache.read_text()
    ctx = None
    for ca in (os.environ.get("SSL_CERT_FILE"), str(Path.home() / ".ccr/ca-bundle.crt")):
        if ca and Path(ca).exists():
            ctx = ssl.create_default_context(cafile=ca)
            break
    try:
        src = urllib.request.urlopen(AXE_URL, timeout=30, context=ctx).read().decode()
        cache.write_text(src)
        return src
    except Exception as e:
        print(f"axe-core fetch failed: {e}", file=sys.stderr)
        return ""


def browser_checks(site: Path, widths=(1366, 390)):
    import http.server
    import socketserver
    import threading
    from functools import partial

    from playwright.sync_api import sync_playwright

    site = site.resolve()
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a, **k):
            pass
    handler = partial(Quiet, directory=str(site))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}/"
    pages = sorted(p for p in site.rglob("*.html"))
    axe_src = None

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception:
            browser = pw.chromium.launch(executable_path="/usr/bin/google-chrome")
        for page_path in pages:
            relp = page_path.relative_to(site)
            rel = page_path.relative_to(site.parent)
            url = base + str(relp)
            for w in widths:
                for reduced in (False, True):
                    if reduced and w != widths[0]:
                        continue
                    ctx = browser.new_context(viewport={"width": w, "height": 900},
                                              reduced_motion="reduce" if reduced else "no-preference")
                    pg = ctx.new_page()
                    errs: list[str] = []
                    pg.on("console", lambda m, errs=errs: errs.append(m.text) if m.type == "error" else None)
                    pg.on("pageerror", lambda e, errs=errs: errs.append(f"pageerror: {e}"))
                    pg.on("requestfailed", lambda r, errs=errs: errs.append(f"requestfailed: {r.url} {r.failure}"))
                    try:
                        pg.goto(url, wait_until="networkidle", timeout=30000)
                    except Exception as e:
                        add("ERROR", "browser-load", rel, f"@{w}px load failed: {e}", "Fix page load.")
                        ctx.close()
                        continue
                    pg.wait_for_timeout(600)
                    if reduced:
                        n = pg.evaluate("""() => document.getAnimations().filter(a => {
                            const t = a.effect && a.effect.getTiming ? a.effect.getTiming() : {};
                            return a.playState === 'running' && (t.iterations === Infinity || (t.duration||0) > 300);
                        }).length""")
                        if n:
                            add("WARN", "reduced-motion", rel, f"{n} long/infinite animations still running with prefers-reduced-motion: reduce",
                                "Add @media (prefers-reduced-motion: reduce){*{animation:none!important;transition:none!important;scroll-behavior:auto!important}} and gate JS animations on matchMedia.")
                        ctx.close()
                        continue
                    for e in dict.fromkeys(errs):
                        if e.startswith("requestfailed:") and (urlparse(e.split()[1]).hostname or "") in ALLOWED_HOSTS:
                            add("INFO", "console", rel, f"@{w}px {e[:160]} (allowlisted CDN unreachable from this runner)", "")
                            continue
                        add("ERROR", "console", rel, f"@{w}px {e[:200]}", "Fix the script error / missing resource.")
                    ov = pg.evaluate("""() => {
                        const dw = document.documentElement.clientWidth;
                        const sw = document.documentElement.scrollWidth;
                        const off = [];
                        if (sw > dw + 1) for (const el of document.querySelectorAll('body *')) {
                            const r = el.getBoundingClientRect();
                            if (r.right > dw + 1 && r.width > 0 && getComputedStyle(el).position !== 'fixed') {
                                off.push((el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\\s+/).slice(0,2).join('.') : '')) + ' r=' + Math.round(r.right));
                                if (off.length > 4) break;
                            }
                        }
                        return {dw, sw, off};
                    }""")
                    if ov["sw"] > ov["dw"] + 1:
                        add("ERROR" if w <= 400 else "WARN", "overflow", rel,
                            f"@{w}px horizontal overflow scrollWidth={ov['sw']} > {ov['dw']}; offenders: {', '.join(ov['off'])}",
                            "Constrain the offender: max-width:100%; overflow-x:auto on pre/table/code wrappers; min-width:0 on flex/grid children.")
                    if w == widths[0]:
                        a = pg.evaluate("""() => {
                            const lang = document.documentElement.getAttribute('lang');
                            const noalt = [...document.querySelectorAll('img:not([alt])')].map(i => i.getAttribute('src')).slice(0,5);
                            const hs = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6')].map(h => +h.tagName[1]);
                            const skips = []; let prev = 0;
                            hs.forEach((l,i) => { if (prev && l > prev + 1) skips.push(`h${prev}->h${l}`); prev = l; });
                            return {lang, noalt, h1: hs.filter(l=>l===1).length, first: hs[0]||0, skips: skips.slice(0,5),
                                    title: document.title};
                        }""")
                        if not a["lang"]:
                            add("ERROR", "a11y", rel, "<html> missing lang", 'Add <html lang="en">.')
                        if a["noalt"]:
                            add("ERROR", "a11y", rel, f"img without alt: {a['noalt']}", 'Add descriptive alt (or alt="" if decorative).')
                        if a["h1"] != 1:
                            add("WARN", "a11y", rel, f"{a['h1']} <h1> elements (expected 1)", "Use exactly one h1 per page.")
                        if a["skips"]:
                            add("WARN", "a11y", rel, f"heading level skips: {a['skips']}", "Don't skip heading levels; restyle with CSS instead.")
                        if not a["title"]:
                            add("WARN", "a11y", rel, "empty <title>", "Add a <title>.")
                        try:
                            if axe_src is None:
                                axe_src = load_axe()
                            if axe_src:
                                pg.add_script_tag(content=axe_src)
                                res = pg.evaluate("""async () => (await axe.run(document, {runOnly: {type:'tag', values:['wcag2a','wcag2aa']}})).violations
                                    .map(v => ({id: v.id, impact: v.impact, n: v.nodes.length, help: v.help,
                                                t: v.nodes.slice(0,3).map(n => n.target.join(' '))}))""")
                                for v in res:
                                    sev = "ERROR" if v["impact"] in ("critical", "serious") else "WARN"
                                    add(sev, f"axe:{v['id']}", rel, f"{v['help']} ({v['n']} nodes, {v['impact']}): {v['t']}",
                                        "See https://dequeuniversity.com/rules/axe/4.10/" + v["id"])
                            else:
                                add("INFO", "axe", rel, "axe-core could not be fetched; contrast not checked", "")
                        except Exception as e:
                            add("INFO", "axe", rel, f"axe run failed: {str(e).splitlines()[0][:150]}", "")
                    ctx.close()
        browser.close()
    httpd.shutdown()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("site", nargs="?", default="site")
    ap.add_argument("--browser", action="store_true")
    ap.add_argument("--json", help="write findings JSON here")
    args = ap.parse_args()
    site = Path(args.site)
    if not site.is_dir():
        print(f"no such dir {site}", file=sys.stderr)
        return 2
    weights = static_checks(site)
    if args.browser:
        try:
            browser_checks(site)
        except ImportError:
            add("ERROR", "browser", site, "playwright not installed", "pip install playwright && playwright install chromium")
    print("Page weight (page + local assets):")
    for p, w in sorted(weights.items(), key=lambda kv: -kv[1]):
        print(f"  {w/1024:9.1f} KiB  {p if p.name != '__total__' else 'TOTAL site/'}")
    order = {"ERROR": 0, "WARN": 1, "INFO": 2}
    findings.sort(key=lambda f: (order[f["severity"]], f["check"], f["file"]))
    for f in findings:
        print(f"[{f['severity']}] {f['check']} {f['file']}: {f['msg']}" + (f"\n        fix: {f['fix']}" if f["fix"] else ""))
    n_err = sum(f["severity"] == "ERROR" for f in findings)
    print(f"\n{n_err} errors, {sum(f['severity']=='WARN' for f in findings)} warnings")
    if args.json:
        Path(args.json).write_text(json.dumps({"weights": {str(k): v for k, v in weights.items()}, "findings": findings}, indent=2))
    return 1 if n_err else 0


if __name__ == "__main__":
    sys.exit(main())
