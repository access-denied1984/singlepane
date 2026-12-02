---
name: retro
description: Turn collected review findings (human comments and saved agent review rounds) into proposed rule changes for the agent playbook. Use when the user asks for a retro ("ретро", "проведи ретро") or the project overview says findings wait for one. Proposes changes; the owner approves each.
---

# Retro

Where things are: the procedure and the categories are in `$(singlepane path defaults)/retro/` (`procedure.md`,
`taxonomy.md`); the rules are in the `config_repo` (`core/`, `stacks/`, `projects/`); the data (collected comments,
the ledger, reports) is in the `retro_store`, reached only through the `singlepane retro` commands (`collect`, `status`, `read`, `ledger`, `report`). Run commands from
any directory.

1. Read `$(singlepane path defaults)/retro/taxonomy.md` and the `config_repo`'s `core/knowledge-kinds.md`.
2. Follow `$(singlepane path defaults)/retro/procedure.md` step by step. Its first step runs `singlepane retro collect`
   (network, `gh`) and `singlepane retro status`.
3. Assessment and classification run on Sonnet subagents in batches when there are more than a few dozen
   records; check a sample of their verdicts yourself. Never a stronger model unless the user asks.
4. Write the report to the `retro_store` and put the proposals to the user one at a time through the question tool, each
   with the situation it comes from, its basis and a recommendation. Apply only approved changes; commit
   the `config_repo` only on the user's command.
