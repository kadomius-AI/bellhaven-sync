# Efficiency review — leaner/faster for the 2-hour take-home

Scope: ~34 site locations x ~120 CRM accounts. Tests: `python3 -m pytest -q` -> **32 passed in 0.37s**
(0.72s wall). Speed of the matcher is not the bottleneck; network (scrape + CRM paging) and
code volume/readability are. Ranked by payoff per minute of work.

## 1. app/server.py:41-82 — `normalize()` tolerates ~15 evidence key spellings (HIGH, simplicity)
matcher._p / build_proposals emit a fixed contract: evidence keys `website`, `crm`, `scores`,
`diffs` (dict field->{crm,website}), `reasoning`; payload is always a **list** of actions.
The `website_record|site_record|crm_record|crm_account|field_diffs|diff|match_scores|reason|
pl["actions"]|ev["actions"]` fallbacks, the `_row` getattr branch, and the money-key heuristic are dead.
```diff
-    d["website"] = ev.get("website_record") or ev.get("website") or ev.get("site_record") or {}
-    d["crm"] = ev.get("crm_record") or ev.get("crm") or ev.get("crm_account") or {}
-    diffs = ev.get("field_diffs") or ev.get("diffs") or ev.get("diff") or []
+    d["website"], d["crm"] = ev.get("website") or {}, ev.get("crm") or {}
+    d["diffs"] = [{"field": k, **v} for k, v in (ev.get("diffs") or {}).items()]
+    d["scores"], d["reasoning"] = ev.get("scores") or {}, ev.get("reasoning", "")
+    d["actions"] = d["payload"] or []
-    d["money"] = {}; for src_name, src in ...   # replace with explicit keys:
+    d["money"] = {k: d["crm"].get(k) for k in ("lifetime_revenue", "outstanding_ar") if isinstance(d["crm"], dict)}
```
Also `is_chow`: test `any(a.get("fields", {}).get("chow_current_account") for a in actions)` instead
of substring-searching a JSON blob ("create" in blob also matches any note text). Note `crm` is a
list for `duplicate` proposals — handle that one case explicitly. Payoff: ~40 lines removed, no
silent mis-rendering; document the contract in matcher.py's docstring (already half there).

## 2. executor.py:11-20 vs matcher.py:211 — two money parsers; executor's is wrong (HIGH, correctness)
`_num("$1,200.00")` -> 0.0, so the CHOW guard **passes** for formatted values that matcher.money
treats as >0. Duplicate logic diverged.
```diff
-def _num(v):
-    try: return float(v or 0)
-    except (TypeError, ValueError): return 0.0
+from matcher import money as _num
```
Payoff: 1-line fix, removes a safety hole in the one guard that matters most.

## 3. matcher.py:334 — O(n*m) scoring with heavy per-pair re-normalisation (MED)
`score_pair` re-runs norm_address/norm_name/norm_phone/regexes for every account on every location
(~4k pairs, each ~10 regex ops), and is called again at :367 and :381 for duplicates. Precompute once:
```diff
+def _feat(r):  # cached normalised fields
+    return {"addr": norm_address(get(r,"address")), "zip": norm_zip(get(r,"zip")),
+            "name": norm_name(r.get("name")), "phone": norm_phone(get(r,"phone")), "url": ...}
+feats = {a["id"]: _feat(a) for a in pool}
```
and have score_pair take feature dicts. Optional candidate prefilter: index pool by zip5, zip3,
phone and street number; score only the union (falls back to full pool if empty, so new_account
detection is unchanged). Payoff: ~5-10x matcher speedup (sub-100ms either way at this scale), so
do the precompute only; skip the index unless data grows — it adds recall risk for zip-typo cases.

## 4. matcher.py:362-385 — duplicate branch re-scores and has a redundant test (LOW-MED, clarity)
`len(strong) > 1 and strong[1][0][0] >= MATCH_T` — every `strong` item is already >= MATCH_T;
`group = [a for _, a in strong if _[0] >= MATCH_T]` is just `[a for _, a in strong]` (and shadows `_`).
Keep the score with the account: `group = sorted(strong, key=lambda sa: surv_key(sa[1]) + (sa[0][0],), reverse=True)`
then reuse `s` instead of calling score_pair 2 more times per member. Payoff: ~10 lines, clearer.

## 5. crm_client.py:20,68-80 — page_size 100 vs API default 50; paging guard overbuilt (MED, network)
docs/API_NOTES.md:22 lists `page_size` default 50; no max is documented. Probe once
(`page_size=500`) in `pipeline.py --check` and set the client default to the largest accepted value:
120 accounts become 1 request instead of 2-3. The `seen`/`new` dedupe + `total` check is fine as a
loop guard, but `_items` probing 4 container keys can shrink to the documented `items` once confirmed.
Payoff: 1-2 fewer round trips (~0.3-1s on Railway), fewer lines.

## 6. crm_client.py:86-104 — dead API surface: `search()` and `snapshot()` unused (LOW, lean)
Grep shows no callers outside tests; pipeline.py:510-513 writes its own snapshot. Delete both (or
make pipeline call `snapshot()` — pick one). Also `DEFAULT_BASE` is duplicated in crm_client.py:8 and
pipeline.py:465 (+ `/api/v1` prefix); keep it only in pipeline.make_client. Payoff: ~20 lines, one
source of truth for the URL.

## 7. bellhaven/scraper.py:158-180 — detail pages fetched serially (MED, wall-clock)
~34 sequential GETs with retries/backoff 1.5s. Use a small pool; parsing stays the same:
```diff
+from concurrent.futures import ThreadPoolExecutor
+def _detail(c):
+    try: return parse_detail(fetch(c["url"]), c["url"])
+    except Exception: return {}
+uniq = list({c["url"]: c for c in cards}.values())
+with ThreadPoolExecutor(8) as ex:
+    details = list(ex.map(_detail, uniq))
+for c, d in zip(uniq, details): ...
```
requests.Session is fine to share for GETs at this scale. Payoff: scrape ~34xRTT -> ~5xRTT
(typically 10-15s -> 2-3s). Keep listing pagination serial (next-link dependent).

## 8. bellhaven/scraper.py:40 vs matcher.py:161 — duplicate `norm_zip` (LOW)
Two implementations; scraper's output is re-normalised by matcher anyway. Have the scraper keep the
raw zip (or import matcher.norm_zip). Similarly `clean()` + matcher normalisers overlap. Payoff: one
definition of "zip", fewer surprises with ZIP+4.

## 9. matcher.py:128-136 — ALIASES table now that CRM field names are known (LOW-MED)
pipeline.check_fields already fails loudly on schema drift. Once the live record's keys are confirmed
(`--check`), collapse `get()` to the real key per field (`street`/`zip`/...) — scraper keys are fixed
by us. Removes a lookup loop executed ~50k times and the ambiguity of which alias won.
Payoff: simpler mental model; tiny perf win. Do it only after one live `--check`.

## 10. pipeline.py:484-494 — dumps a full raw account on every run (LOW)
`check_fields` prints the first record each run; useful once, noisy in a daily job. Move the print to
`--check` only; keep the missing-field assertion. Also `run()` imports matcher/store lazily inside the
function — no cycle exists, move to top-level. Payoff: cleaner logs, ~5 lines.

## Not worth it (time box)
- Async/aiohttp rewrite of the client: 1-3 requests total after #5.
- Replacing difflib fallback: rapidfuzz is optional; fine as is.
- store.py: upsert does 2 SELECTs per proposal; ~40 rows, irrelevant.

## Suggested order (~45 min total)
#2 (2 min) -> #1 (15) -> #7 (10) -> #5 (5) -> #6/#8 (5) -> #3/#4 (10). Re-run tests after each.
