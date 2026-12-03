# Demo script (~2:00)

Practise with `make demo` (offline). A static walkthrough is at https://kadomius-ai.github.io/bellhaven-sync/demo/.

**0:00 Frame (10s).** "The website is the truth and the CRM has drifted. This pipeline proposes fixes; a human approves; only approved changes are written."

**0:10 Run (20s).** `python pipeline.py`. "It scraped [N] locations and read [M] accounts. Here are proposals by kind. CRM writes: zero; the pipeline is read-only."

**0:30 Evidence (40s).** Open http://localhost:5050.
- **field_fix**: side-by-side diff with address, ZIP and name scores.
- **CHOW reparent**: "Revenue and AR are both positive, so the old account only gets `chow_current_account`; a new account is created under Bellhaven."
- **duplicate**: survivor vs loser; loser gets `duplicate_of_account` + Inactive, nothing deleted.
- **stale**: Needs Review when it has revenue or AR (otherwise Inactive), parent unchanged.

**1:10 Decide (20s).** Approve the field_fix; the result JSON shows it applied. Reject a low-confidence needs_review with a reason: "different community, same street."

**1:30 Proof in CRM (15s).** "Open in CRM" -> the updated record.

**1:45 Idempotency (15s).** `python pipeline.py` again. "New: 0. Decided items aren't re-proposed and the fixed item is gone. Cron runs this daily on the same state DB."
