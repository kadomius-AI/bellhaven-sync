# Submission form answers

**Repo link:** https://github.com/kadomius-AI/bellhaven-sync

**Demo video link:** [DEMO LINK]

**Actual time spent:** [TIME SPENT]  <!-- workspace created 12:46 PM EST, Dec 3; fill in the honest total -->

**Writeup:**

A daily pipeline scrapes Bellhaven's site, reads the CRM, and saves proposals with evidence. I approve or reject each one in a small review app; only approved items are written, and the executor re-checks the CHOW rule against live data before any re-parent.

Matching: normalized address (abbreviations and suites removed), ZIP, brand-stripped name, phone and URL, weighted into one score. 0.72 or above is a match (same name, city and ZIP with only a new street number also counts, as an address fix); 0.50–0.72 creates a new account plus a Needs Review flag on the candidate. Assignment is one-to-one, best score first. Extra strong accounts for a location become duplicates (`duplicate_of_account` + Inactive, never deleted). A decoy parent is flagged Needs Review. Stale accounts with revenue/AR go to Needs Review, otherwise Inactive, and their parent is left alone. CHOW: if revenue and AR are both positive, the old account gets only `chow_current_account` and a new account is created under Bellhaven; otherwise it is re-parented. Proposal ids are stable, and already-settled or already-flagged accounts are skipped, so decided items are never proposed again and a re-run after applying shows 0 new. If no parent is found or the scrape shrinks, the run aborts.

AI use: I set the scope and module contracts and directed Claude Code: 5 parallel builder agents, then 2 reviewer agents (efficiency; correctness vs the brief). They caught real bugs: "$"-formatted AR getting past the CHOW guard, an empty scrape marking every account Inactive, one account matched to two locations. I triaged, had an agent fix them with tests, ran 5 improvement passes, verified, and made every CRM approval myself.

Next: resumable CHOW, confidence learned from my review decisions, contact/corporate-office linking, alerting, multi-operator config, Postgres + a hosted app with auth.
