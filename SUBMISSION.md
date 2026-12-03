# Submission form answers

**Repo link:** https://github.com/kadomius-AI/bellhaven-sync

**Demo video link:** [VIDEO LINK]  (interactive demo: https://kadomius-ai.github.io/bellhaven-sync/demo/)

**Actual time spent:** [TIME SPENT]

**Writeup:**

A daily pipeline scrapes Bellhaven's site, reads the CRM, and stores proposals with evidence. I approve or reject each in a small review app; only approved items are written, by one executor that re-checks the CHOW rule and stale values against live data; a partially failed CHOW resumes without duplicate creates. The pipeline itself never writes.

Matching combines normalized address, ZIP, brand-stripped name, phone and URL into one weighted score. 0.72+ is a match (same name, city and ZIP with a new street number counts, as an address fix); 0.50-0.72 creates a new account plus a Needs Review flag on the candidate; a campus guard keeps same-address sibling facilities from merging. Assignment is one-to-one, best score first. Extra accounts for a location become duplicates (`duplicate_of_account` + Inactive, never deleted). A decoy parent is flagged Needs Review. Stale accounts with revenue/AR go to Needs Review, otherwise Inactive, parent untouched. CHOW: if revenue and AR are both positive, the old account gets only `chow_current_account` and a new account is created under Bellhaven; otherwise it is re-parented. Stable proposal ids and skipping settled accounts mean a re-run shows 0 new. No parent or a shrunken scrape aborts the run.

AI use: I set scope and module contracts and directed Claude Code: five parallel builder agents, then two reviewers. They caught real bugs ("$"-formatted AR bypassing the CHOW guard, an empty scrape closing every account, double matches). I triaged, had fixes landed with tests, verified, and made every CRM approval myself.

Next: learned confidence, contact linking, alerting, Postgres and a hosted authenticated app.
