# Retro

Turns the ledger into proposed rule changes. Runs monthly or on request; the owner approves every change.

## Steps

1. Take the records added since the previous retro, plus all records still unresolved.
2. Show the low-confidence records to the owner first; reclassify on their answer.
3. For each category, count records and distinct PRs, per project and per stack.
4. Decide per category, using these thresholds:
   - seen in at least three distinct PRs and no rule covers it: propose a rule or a self-audit item,
     with a real finding as its example;
   - a rule exists and is still broken: propose an automatic check (lint rule, hook, script) rather than
     more text;
   - agent findings of one review round mostly `rejected`: propose rewriting that round's brief;
     `suppressed` findings: propose letting that round report them;
   - human findings in a category that a review round is meant to cover: a gap in that round's brief;
   - a rule never hit in three months: propose removing it;
   - a finding from one reviewer's taste only (`O`) becomes a rule only after the owner confirms it.
5. Place each proposal at the right level: seen in several projects → `core/`; in several projects on
   one stack → `stacks/<stack>/`; in one project only → that project's own guides.
6. Where possible, check a proposal by replay: an independent reviewer with the old and with the new
   rules on three to five commits whose human findings are in the ledger; report what each caught.
7. Write the report to `retro/<date>.md`: counts, proposals as diffs, replay results, and what was
   left and why. Apply only the changes the owner approves.

## Budget

Rules are read by agents with limited attention. A proposal that adds text names what it replaces or
why the added length is worth it; a guide that grows past its budget gets a removal proposal first.
