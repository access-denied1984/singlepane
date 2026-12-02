# Retro

Turns review findings into proposed rule changes. Findings, the ledger and reports live in the `retro_store`
(read and written through the `singlepane retro` commands and the store port, never through a path); this folder holds only the procedure. Runs on request (the `retro` skill); the owner approves every change.

## Steps

1. Run `singlepane retro collect` to fetch new human comments, then
   `singlepane retro status` for what is unassessed. Read the rows with `singlepane retro read pr_comment --unassessed`
   (also `owner_correction`, `role_report`, `review_round`; `--project P` narrows) and keep the ledger with
   `singlepane retro ledger get|put|add findings` (a JSON list on stdin). Sources: every project of the machine
   file with a GitHub repository is one already; `singlepane retro ledger put sources` adds a stack to it or a
   `sessions` source (format: `singlepane/retro/workflow.py`). A finding names what it assesses by `url`
   (a comment) or `run` (a review round, `board:<task>`). Record each unassessed human comment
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
8. Write the report with `singlepane retro report retro/<date>.md` (the text on stdin) into the `retro_store`: counts, proposals as diffs, replay results, and what was
   left and why. Apply only the changes the owner approves.

## Budget

Rules are read by agents with limited attention. A proposal that adds text names what it replaces or
why the added length is worth it; a guide that grows past its budget gets a removal proposal first.

## Projects reviewed in sessions

A project without pull requests (`sessions` in the `sources` ledger) has two raw sources instead: the owner's
messages to agents (`owner_correction` events, each with the end of the agent message before it) and the
reports of reviewer roles (`role_report` events). The steps above apply with these changes:

- Triage first: most owner messages are assignments, answers, approvals or automation prompts
  (`entrypoint` `sdk-cli` is usually a pipeline). Only a message that corrects what the agent did or said
  (a wrong result, a skipped step, a guess, an unwanted action, a rule broken) becomes a human finding,
  `reviewer` `owner`, `pr` null, `body` its text without identifiers; the rest are recorded as "Not a
  defect" so they stop counting as unassessed. Triage runs on Sonnet subagents in batches of about 100.
- Many corrections are about how the agent works, not about code. Record them in the closest category with
  `proposed_category` naming the missing one; the retro proposes the new category with its count.
- Count distinct tasks (an ID in the session) or, without one, distinct sessions where the steps say PRs.
- Role reports show what the project's own reviewers catch: compare their findings with the owner's
  corrections in the same sessions; a kind the owner keeps catching after a role said GO is a gap in that
  role's brief.
- Raw messages may hold paths, addresses or credentials: the report, the ledger `summary` and proposed
  rules carry only generalized wording.
