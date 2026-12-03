# Lint & secret-scan review

## Secret scan (repo is going public)

Searched all files (text and binary, `grep -ra`) for the known token prefix (and variants), `Bearer <literal>`,
`TOKEN/SECRET/KEY/PASSWORD = "<literal>"`, credentialed URLs (`://user:pass@`) and long
(32+ char) opaque strings.

**Result: no hardcoded secrets found.** No occurrence of the token anywhere.

Notes (not secrets, no action required):
- `deploy/crontab.txt:4` reads the token from `/opt/bellhaven/.token` at runtime - fine; `.token` is gitignored.
- `.github/workflows/daily.yml` uses `${{ secrets.BH_TOKEN }}` - fine.
- `tests/test_review_findings.py:150`, `tests/test_app.py:55`, `docs/reviews/correctness.md:163` use dummy `"t"` values.
- `app/server.py:189` falls back to a random `secrets.token_hex(16)` when `BH_SECRET` is unset.
- No git history exists in this directory; if the repo is later initialised from an older copy, scan
  history too (`git log -p | grep bh_py`) - a token removed from HEAD is still public in history.
- Re-run before publishing: `grep -rna "bh_py" . ; ls data/` (data/ outputs are gitignored but check nothing is force-added).

## Ruff

CI runs `ruff check .` with the baseline in `pyproject.toml` (`E`, `F`, `W`; ignoring
E501/E741/E401/E402/E701/E702 as house style). The current code passes.

### Real issues suppressed via per-file-ignores (fix, then delete the ignore)
- `matcher.py:164` F841 - `ld`, `ad` (normalized domains) computed but never used; the domain signal is dead code or a bug.
- `tests/test_app.py:1` F401 - unused `tempfile` import.

### Findings under a stricter set (`B,I,UP,BLE,RUF`) - not enforced
- `matcher.py:311` B023 - closure doesn't bind loop variable `i` (potential late-binding bug; check).
- `matcher.py:261` B007 - loop variable `sc` unused.
- `bellhaven/scraper.py:177` B905 - `zip()` without `strict=`.
- BLE001 blind `except Exception`: `app/server.py:28,264`, `bellhaven/scraper.py:169`, `matcher.py:19`.
- RUF100 stale `# noqa: E402`: `bellhaven/scraper.py:30-31`, `pipeline.py:23,24,46`, `tests/test_review_findings.py:8-12`.
- UP045/UP035/UP017/UP031/UP024 modernisations: `bellhaven/scraper.py`, `store.py:17,89,154`, `app/server.py:213`, `tests/test_scraper.py:25`.
- I001 unsorted imports: `app/server.py`, tests.
- RUF015/RUF012 in tests (`[...][0]` -> `next(...)`, mutable class default `tests/test_core.py:90`).
- E741 ambiguous `l`: `bellhaven/scraper.py:95,98,124,135`, `tests/test_scraper.py:57-62`.


## Status at hand-off
`ruff check .` passes; `pytest` passes (305 tests). A transient F821 (undefined `BASE/QUEUE/DETAIL` in `app/server.py`) seen mid-edit was resolved by the concurrent helper. Line numbers above may drift as code is edited.
