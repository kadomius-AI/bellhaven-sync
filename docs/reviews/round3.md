# Round 3 – staff-engineer review (hiring-panel lens)

Line numbers are as of the time of review. Other files were changing while I reviewed, so they may drift by a few lines.

Overall: the core of the brief is implemented. The CHOW branch is correct and the rules are enforced twice: the matcher builds the proposal and the executor checks again before writing. Duplicates are marked Inactive with a pointer to the account they duplicate. Approval is claimed with an atomic step. SQL is parameterised and CSRF is checked. The real risks are in how the tool recovers from failures and how it behaves against the live API, not in the main logic.

## P0 – fix before submitting

1. **A CHOW that fails part-way and is then retried creates a duplicate account.** The CHOW payload creates the new account first and only then sets `chow_current_account` on the old one (`matcher.py:~545-549`). If the second step fails, `executor.apply_proposal` marks the proposal `failed`. `store.REOPENABLE` contains `failed` (`store.py:12-13`), so the next pipeline run sets it back to `pending` with the same id. When someone approves it again, the whole payload runs from the start (`executor.py run_actions`) and a second new account is created. The next run then sees two accounts under the parent with the same address and proposes a `duplicate`. The README admits that "partial failures have no automatic resume", but the automatic re-open turns that gap into actual data corruption.
   *Fix:* if `result.partial` is true, do not re-open the proposal. Move it to a new status, `needs_repair`, that is never re-proposed. Better still, make `run_actions` resume from `result.log`: skip steps that already succeeded and seed `refs` from the logged new account ids. Add a test: the second step raises, the proposal is re-approved, and the result must be exactly one create.

2. **POST /accounts is retried after a 5xx error or a timeout** (`crm_client.py _req`, line ~67, and the `ConnectionError/Timeout` branch). A create whose response timed out may already have been committed on the server, so a retry can create a second account. *Fix:* only retry when the method is idempotent, i.e. `method in ("GET","PATCH")`. For POST, raise right away and let a human reconcile. If the API supports idempotency keys, send one.

## P1

3. **Every write payload includes a `note` field** (`matcher.py:369,441,508,521,554,566,591`). Nothing confirms that `note` exists on accounts; README admits field names are undeclared. If the live API rejects unknown fields with a 422, every approval fails, and the team finds out during the demo. `--check` only verifies the read fields. *Fix:* add `NOTE_FIELD` (defaulting to None/omitted) to the config next to `CRM_WRITE_FIELD`, and drop the key when it is unset. Have `--check` print the keys that payloads write that do not appear in the account record.

4. **A proposal can be stuck in `approved` forever.** `claim_for_apply` sets the status to `approved` before the CRM call. If the process is killed during `apply`, the row stays `approved`. That status is in `DECIDED` (`store.py:12`), so the item is never re-proposed and never applied, and nothing reports it. *Fix:* call the status `applying` and record a timestamp. On startup or in the queue, show `applying` rows older than N minutes as "stuck – verify in CRM". Do not count `applying` as a final decision.

5. **The pipeline has no guard against a partial account list.** `_paged` (`crm_client.py:~114`) stops when a page returns nothing new. If the server ignores `page` (which is possible, since the pagination shape is unverified), the client returns only page 1 without any error. The matcher would then propose a `new_account` for every location whose account was on a later page, and some of those would be approved. The scraper has a ratio guard, but the CRM fetch does not. *Fix:* use the same rule as `check_scrape` for the account count compared with the last successful run (store `accounts` in the run stats; it is already in `counts`). Also raise an error if `total` is present and `len(out) < total`.

6. **The same proposal can be re-proposed when its key changes.** The "already decided" check uses `(kind, location_key, account_id)`. For `duplicate`, `account_id` is the survivor, and the survivor can change when revenue changes (`surv_key`). For `new_account`/`needs_review`, the key is the location key, so a website address edit produces a new key. In both cases a rejected item comes back under a new key. The brief says decided items must never be re-proposed. *Fix:* for `duplicate`, use the sorted set of member ids as the target. Document the location-key behaviour explicitly in WRITEUP as intended ("a changed website record is a new fact").

7. **A proposal can be approved against data that has changed.** The executor only re-reads the account for `parent_id` updates. A `field_fix` or `stale` proposal approved days later overwrites whatever is in the CRM now. Similarly, the CHOW `chow_current_account` update does not re-check that the account is still unset or still meets the CHOW rule. *Fix:* in `run_actions`, GET each account before you PATCH it. If any field in the payload no longer has the `crm` value it had at proposal time (the value is in `evidence.diffs`), abort with "stale proposal – re-run pipeline".

8. **No authentication on the review app.** Reviewer identity is a free-text field. The app binds to 127.0.0.1 (good), but the README `make review` instructions and a reviewer reading the audit trail would assume `decided_by` is trustworthy. *Fix:* use basic auth or an `BH_REVIEWERS` allow-list. At minimum, state the limitation in WRITEUP.

## P2

9. If `BH_SECRET` is unset, `app/server.py:394` generates a random key at startup, so every restart invalidates the open forms (the CSRF check returns 400). Require it, or persist it under `data/`.
10. `flash(...|safe)` (`server.py:237,510,529`) is safe today because every value is passed through `escape()`. That safety is fragile: one future `flash(str(e))` creates an XSS. Pass `Markup` explicitly and drop `|safe` from the template.
11. `server.py` defines its own `DECIDED` (line 89, which includes `failed`), and that tuple differs from `store.DECIDED`. Two definitions of the same concept will confuse a reader. Rename the server one to `HISTORY_STATUSES`.
12. `stale` uses the status `Needs Review` when the account has revenue or AR (`matcher.py:~583`). That status is valid, but WRITEUP should say why it does not use `Inactive`: retiring a billed account is a human decision.
13. `matcher.py` is about 600 lines, and `build_proposals` is a 170-line function. Split it into `_assign`, `_propose_unmatched`, `_propose_matched` and `_propose_stale`. Panels read this file first.
14. The snapshot in `data/snapshots/` contains revenue and AR for every account. It is git-ignored, but a copy is present in the working tree. Make sure it is not in the submission zip.
15. CI/daily: `deploy/crontab.txt` reads `.token` from disk. Add `chmod 600` to the instructions.

## Test gaps
- Retrying a CHOW after a partial failure must not create a second account (P0-1).
- A POST that times out must not be retried (P0-2).
- A server that ignores `page` (always returns the same page) must make the pipeline abort, not continue with partial data (P1-5).
- A proposal left in `approved` after a crash must be visible and recoverable (P1-4).
- Rejecting a duplicate and then changing the survivor's revenue must not re-propose it (P1-6).
- Field drift between proposal and approval must abort the apply (P1-7).
