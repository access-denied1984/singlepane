# Glossary

The words vataga's documents, settings and messages use. A word that is not here is not used; a new word is
added here first.

| Word | Meaning | Example |
|---|---|---|
| **task** | one item of work in a tracker | task #127 |
| **epic** | a task that groups other tasks: on GitHub a task of type Epic with sub-issues; in a tracker with its own epics, that epic | epic #126 |
| **tracker** | where the tasks live | GitHub Issues, Forgejo, a tracker plugin |
| **workflow** | the settings for one kind of work: what starts it, its steps, where each step result leads | the workflow "task → merged PR" |
| **step** | one action inside a workflow | review, open the PR, merge |
| **role** | who does a step. Everything about a role is settings: its instructions, the models it may use in order, effort, how many rounds it gets | reviewer: `roles/reviewer.md`, models `claude-personal:sonnet`, `codex:terra`, effort medium |
| **provider** | where a model comes from: a subscription (Claude, Codex), an API key billed per token, a local model; each has its own limits, set in settings | `claude-personal` (subscription), `openrouter` (API key), `local-qwen` (local) |
| **model** | a model at a provider, written `provider:model` | `codex:terra`, `local-qwen:qwen` |
| **provider group** | a named set of providers in settings (`provider_groups.<name>`); conditions read its usage as `used_min`, `used_avg`, `used_max` over the members that have a recorded reading | `team = ["claude-personal", "codex"]` |
| **model rule** | a setting (`model_rules.<name>`) that edits the list of models of some roles when its condition holds: `replace`, `prepend`, `append` or `remove`; it never opens a model a provider's verdict closes | `when = "used_max('team', 'week') > 80"`, `action = "remove"`, `models = ["codex:terra"]` |
| **verdict** | the result of a role | reviewer: `go` (good), `no_go` (not good) |
| **target** | the branch a task's work is delivered into, set by the repository's `base`: a branch name, or a glob (`release-*`) resolved once by `base_order` and `base_date_pattern`; the step `branch` records it in the journal, so a newer release branch never moves a task under way | `release-05-12` |
| **local merge** | the step `merge locally`: the checked head becomes a merge commit (`merge_message`) on the target, made by the engine in the local repository with no PR; the target ref moves only if it is still the head the commit was built on (a compare-and-swap, under the integration lock), and the main checkout's files follow; a checkout that is not on the target or has changes makes the step wait, with one inbox notice that clears itself | `Merge #12: calc: add power` |
| **task local** | the shipped workflow `task` without a PR and a code host (`base_from = "local"`, `fetch = false`, `checks_from = "command"`): the work is checked by the repository's `check` command on the committed files (uncommitted or edited files make the result `changed`, never `passed`), the owner's yes approves the local head, `merge locally` delivers it and no code host is asked. It shares the empty prefix with `task`, only one of the two is enabled and a journal of one is continued by the other; a begun journal of a workflow that is not enabled is not stepped and shows in the inbox as `workflow <name> is not enabled` | `workflows = ["task local", ...]` |
| **epic branch** | with `epic_branch` on, the branch the tasks of an epic that is in the queue are delivered into instead of the target (its name is `epic_branch_name`, made from the target by the first member's step `branch` or the epic's own step, and journalled once in the epic's journal with the target); a member starts from it, its PR targets it (with no closing reference) or `merge locally` merges into its worktree (`epic_folder`), its statuses and closing wait for the epic, and members are delivered in the epic's order, one at a time; the epic itself is delivered into the target; a task whose epic is delivered goes to the target | `epic/10-payments` |
| **push target** | an optional step after a local merge: the local target is published to the remote as the exact commit the owner's yes (`owner yes on push target`) approved, over the remote head just read with a lease, never forced; another local merge since the yes asks again, a remote that has commits the local target lacks is a question | `git push --force-with-lease=refs/heads/master:<remote head> origin <approved sha>:refs/heads/master` |
| **head** | the latest commit of a PR; a review or a check counts only for the head it was made on | |
| **inbox** | everything waiting for the owner: questions, yes/no requests, "gave up" reports; each inbox entry has action buttons | |
| **port / adapter** | a port is what vataga can do with one kind of system (tracker, git, agent); an adapter does it for one system (GitHub, Forgejo, Hermes) | |
| **daemon** | the background program of vataga: notices changes, keeps the queue, starts workflows | |
| **journal** | the ordered record of everything that happened to one reference | |
| **reference** | what a journal, an inbox entry or an event is about: `<repository>#<prefix><id>`, the prefix and the id pattern being settings of the workflow (`prefix`, `id_pattern`); journal `0` of a repository holds its notices and is no reference | `acme/app#12` (a task), `acme/app#pr-5` (a PR) |
| **settings** | all behaviour that changes without code; three layers: shipped < settings repository < the machine's file | |
| **spec / plan** | a spec says what is built and how it works; a plan is the tasks that build it and their order | |
| **part** | a stage of building vataga that ends with a working result | |
| **repository handover** | a repository stops being served by the old vataga code and starts being served by the new one | one repository at a time |
| **comment thread** | the comments of a PR that belong together: a review thread on a line of the diff, or `conversation`, the PR's general comments; oldest comment first; it needs work when someone else's comment in it is new or edited since the engine last handled it | `PRRT_kwDO…` with two comments |
| **mention** | a comment on an issue, a PR or a PR diff that names `@<me>` as a whole name (not `@me-too`), written by someone else than me and not by a bot; its id is `issue-<comment id>` or `review-<comment id>`; the `mention` workflow makes one inbox entry of it (author, text, url) that ends when the owner answers `seen`, when the comment is deleted, and is not made again when the comment is edited | `issue-7439819334` |
| **round** | one run of a workflow over a reference, from its first step until it ends (`{ended, again}` in the journal); a workflow with `again_when` starts another when the fact it names is not the value the last round worked on and `starts_when` holds | a `pr comments` round fixes the comments that were new when it began |
| **works_on** | what a workflow works on: a registry entry (`works_on` in its settings) that says how the facts of its references are read, what a role is told it works on, which branch it uses and what the daemon watches; the workflow finds its references through a source (`starts_from`) that yields that entry. Two references may share a branch: one runs on it at a time and the worktree stays until the last of them ends | `task`: a tracker task with its branch and PR; `starts_from = "tracker queue"` |
| **condition** | an expression in a restricted language over facts that a node or an edge reads; pure, total, terminating | `result == 'no_go' && repeats('critic', 'topic')` |
| **scheme** | the graph part of a workflow: start, nodes, edges, interrupts | the scheme of `task`: `start = "work"` |
| **node** | one place in a scheme; its id is the step name of today | `review` |
| **edge** | from → to with an optional condition | `review` → `merge` when `result == 'go'` |
| **gateway** | a node that only routes: `xor`, `fork`, `join` | a `fork` that sends one task to two reviewers |
| **fact** | a typed value a condition may read: live (read through a port) or journal (derived from the journal alone) | `base_ahead`, `visits('worker')` |
| **registry** | the code list of facts and actions a scheme may name; a new need adds an entry, never syntax | `FACTS` in `fact_registry.py` |
| **visit** | one result entry of a node; a node visited again cuts the path back to it | `worker`, `reviewer: no_go`, `worker` again: the path is `worker` |
| **interrupt** | a scheme-level rule: when its condition holds at the frontier, go to that node first | a closed task, a base conflict |
| **token** | a position of a run in a scheme, one per active branch; never stored, derived from the journal | the two reviewers of a fork: `fork/a` and `fork/b`, each with its own decision |
| **pin** | the copy of a scheme's structure a round keeps in its journal; later edits of the settings do not change a round already begun | a task that keeps its edge while the owner edits it for new tasks |
| **names test** | the run of `tests/engine/test_renamed_schemes.py`: every workflow, node, edge, interrupt and role name of the shipped schemes is replaced by a generated one and a flow of each scheme must still end with the same journal shape, so no engine code depends on a shipped name | a literal of a node id in `decide` makes the renamed run fail |
