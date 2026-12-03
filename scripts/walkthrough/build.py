"""Render site/walkthrough/index.html from template.html + data.json (written by capture.py).
Run: python scripts/walkthrough/build.py"""
import html, json
from pathlib import Path
HERE = Path(__file__).resolve().parent
SITE = HERE.parents[1] / "site" / "walkthrough"
d = json.loads((HERE / "data.json").read_text()); B = d["boxes"]
steps = [
 ("queue", "Open the queue", "Every proposed CRM change waits here. Nothing has touched the CRM yet.",
  [("crm", "Filter by kind, here ownership changes"), ("site", "One row per proposed change, with a confidence score")]),
 ("chow", "Check a change of ownership", "This community changed hands. It still has revenue and an open balance, so billing needs the old account kept as it is. The app shows the numbers and the rule it applied: create a new account and link the old one to it.",
  [("hold", "The billing check, with the rule that decided it"), ("crm", "Revenue and open balance, read from the CRM")]),
 ("duplicate", "Spot a duplicate", "Two CRM accounts describe one community. The app keeps the one with revenue and marks the other inactive, pointing at the survivor. Nothing is deleted.",
  [("site", "The plain-English summary"), ("crm", "Exactly which fields change on the retired account")]),
 ("fieldfix", "Read a before and after", "The website shows a newer name than the CRM. Only the changed field is updated, and the reason is written into the account's note.",
  [("crm", "CRM now, next to what it becomes"), ("site", "Why the app thinks it is the same place")]),
 ("approved", "Approve it", "One click, with the reviewer's name attached. The change is applied to the CRM and the result is saved on the proposal.",
  [("ok", "Confirmation"), ("ok", "Who approved it, when, and what ran")]),
 ("history", "Everything is on the record", "The audit history lists each decision: who made it, when, and whether it applied.",
  [("ok", "The most recent decision")]),
 ("rerun", "Run it again: nothing new", "After the approvals, the pipeline runs again against the same website and CRM. It finds zero new proposals, so a reviewer never sees the same change twice.", []),
]
items, stages = [], []
for i, (k, t, cap, hl) in enumerate(steps):
    items.append(f'<li><button type=button class=step data-i={i} aria-controls=stage><span class=n>{i+1}</span><span class=t>{t}</span></button></li>')
    boxes = "".join(f'<div class="hl {tone}" style="left:{b[0]}%;top:{b[1]}%;width:{b[2]}%;height:{b[3]}%;--d:{j*0.35+0.25}s"><span>{html.escape(lbl)}</span></div>'
                    for j, ((tone, lbl), b) in enumerate(zip(hl, B.get(k, []))))
    if k == "rerun":
        lines = [f'<span>{html.escape(ln).replace("new: 0", "<mark>new: 0</mark>").replace("CRM writes: 0", "<b>CRM writes: 0</b>")}</span>'
                 for ln in d["rerun"].rstrip().split("\n")]
        media = ('<div class=term role=img aria-label="Terminal: the second pipeline run reports new: 0"><div class=tbar><i></i><i></i><i></i><span>second run, same data</span></div>'
                 '<pre><span class=cmd>$ python pipeline.py</span>' + "".join(lines) + '</pre></div>')
    else:
        media = f'<div class=shot><img src="img/{k}.webp" width=1280 height=800 alt="Review app: {html.escape(t.lower())}"{"" if i == 0 else " loading=lazy"}>{boxes}</div>'
    legend = "".join(f'<li class={tone}>{html.escape(l)}</li>' for tone, l in hl)
    stages.append(f'<section class=panel id=step-{i+1} data-i={i} aria-labelledby=h{i}{"" if i == 0 else " hidden"}><div class=frame>{media}</div>'
                  f'<div class=cap><p class=count>Step {i+1} of {len(steps)}</p><h2 id=h{i}>{t}</h2><p>{cap}</p>'
                  + (f'<ul class=legend>{legend}</ul>' if legend else "") + '</div></section>')
page = (HERE / "template.html").read_text().replace("{{ITEMS}}", "".join(items)).replace("{{STAGES}}", "".join(stages)).replace("{{N}}", str(len(steps)))
(SITE / "index.html").write_text(page)
print("wrote", SITE / "index.html")
