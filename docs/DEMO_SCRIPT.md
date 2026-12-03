# Demo script (~2:00)

**0:00 Frame (10s).** "The website is the truth and the CRM has drifted. This pipeline proposes fixes; a human approves; only approved changes are written."

**0:10 Run (20s).** `python pipeline.py`. "It scraped [N] locations and read [M] accounts. Here are the proposals by kind. CRM writes: zero. The pipeline is read-only."

**0:30 Evidence (40s).** Open http://localhost:5050.
- A **field_fix**: side-by-side diff with address, ZIP and name scores.
- A **CHOW** reparent: "Revenue and AR are both positive, so the old account stays as is except `chow_current_account`. A new account is created under Bellhaven."
- A **duplicate**: survivor vs loser; the loser gets `duplicate_of_account` and Inactive, nothing deleted.
- A **stale** item: Needs Review with a note when it has revenue or AR (otherwise Inactive), parent unchanged.

**1:10 Decide (20s).** Approve the field_fix, and the result JSON shows it applied. Reject a low-confidence needs_review with a reason: "different community, same street."

**1:30 Proof in CRM (15s).** Click "Open in CRM" and show the updated record in the CRM browser.

**1:45 Idempotency (15s).** `python pipeline.py` again. "New: 0. Decided items aren't re-proposed, and the fixed item is gone. It runs daily from cron on the same state DB."
