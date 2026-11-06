# Retro

Turns review findings into proposed rule changes. Findings, the ledger and reports live in the data
repository (README, "Review data"); this folder holds only the procedure. Runs on request (the `retro` skill); the owner approves every change.

## Steps

1. Run `python3 -I scripts/collect.py` to fetch new human comments, then
   `python3 -I scripts/collect.py --status` for what is unassessed. Record each unassessed human comment
   (with its thread replies as context, not as records) and each unassessed agent round in the ledger,
   then take those records plus all records still unresolved.
2. Assess every record without a verdict on the merits against the anchor (README, "Anchor"): is the
   defect real, and is the requested fix right. Only `accepted` records count below; `disputed` ones are
   reported as possible gaps in reviewers' or the team's understanding.
3. Show the low-confidence records to the owner first; reclassify on their answer.
4. For each category, count records and distinct PRs, per project and per stack.
5. Decide per category, using these thresholds:
   - seen in at least three distinct PRs and no rule covers it: propose a rule or a self-audit item,
     with a real finding as its example and its basis (a standard's section, a reference, or a human
     decision with its reason); without a basis it goes to the owner as a question, not as a rule;
   - a rule exists and is still broken: propose an automatic check (lint rule, hook, script) rather than
     more text;
   - agent findings of one review round mostly `rejected`: propose rewriting that round's brief;
     `suppressed` findings: propose letting that round report them;
   - human findings in a category that a review round is meant to cover: a gap in that round's brief;
   - a rule never hit in three months: propose removing it;
   - a finding from one reviewer's taste only (`O`) becomes a rule only after the owner confirms it.
6. Place each proposal at the right level: seen in several projects → `core/`; in several projects on
   one stack → `stacks/<stack>/`; in one project only → that project's own guides.
7. Where possible, check a proposal by replay: an independent reviewer with the old and with the new
   rules on three to five commits whose human findings are in the ledger; report what each caught.
8. Write the report to `retro/<date>.md` in the data repository: counts, proposals as diffs, replay results, and what was
   left and why. Apply only the changes the owner approves.

## Budget

Rules are read by agents with limited attention. A proposal that adds text names what it replaces or
why the added length is worth it; a guide that grows past its budget gets a removal proposal first.
