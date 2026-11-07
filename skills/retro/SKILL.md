---
name: retro
description: Turn collected review findings (human comments and saved agent review rounds) into proposed rule changes for the agent playbook. Use when the user asks for a retro ("ретро", "проведи ретро") or the project overview says findings wait for one. Proposes changes; the owner approves each.
---

# Retro

The playbook is the repository two levels above this file (resolve the real path first if this folder is a
link). Run every command from its root.

1. Read `README.md` ("Anchor", "How the rules change"), `retro/README.md`, `ledger/taxonomy.md` and
   `core/knowledge-kinds.md`.
2. Follow `retro/README.md` step by step. Its first step runs `scripts/collect.py` (network, `gh`) and
   `scripts/collect.py --status`.
3. Assessment and classification run on Sonnet subagents in batches when there are more than a few dozen
   records; check a sample of their verdicts yourself. Never a stronger model unless the user asks.
4. Write the report to `retro/<date>.md` in the data repository (README, "Review data") and put the proposals to the user one at a time through the question tool, each
   with the situation it comes from, its basis and a recommendation. Apply only approved changes; commit
   the playbook and the data repository only on the user's command.
