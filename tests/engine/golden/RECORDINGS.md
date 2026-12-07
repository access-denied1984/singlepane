# What the fakes of the scenarios answer, and where it was seen

One line per fake method the scenarios call: the method, and the real call that showed its answer (an adapter test fixture or a read-only sandbox
command) or the existing fake it is taken from. The classes are those of `world.py`, which subclass the world of `tests/engine/test_run.py`.

## Agent
- `Agent.start` — existing fake of tests/engine/test_run.py (a verdict per run; a worker leaves a commit behind)
- `Agent.poll` — existing fake of tests/engine/test_run.py
- `Agent.result` — existing fake of tests/engine/test_run.py

## Git
- `Git.base_ahead` — existing fake of tests/engine/test_stack.py (commits of the base the branch lacks, a number)
- `Git.branch` — existing fake of tests/engine/test_run.py
- `Git.branch_head` — the real answer is asserted in tests/engine/test_epic_branch.py (a real git repository: the commit of a branch, None when there is none)
- `Git.cleanup` — existing fake of tests/engine/test_run.py
- `Git.commit` — existing fake of tests/engine/test_run.py
- `Git.conflict` — existing fake of tests/engine/test_run.py
- `Git.contains` — existing fake of tests/engine/test_run.py
- `Git.ensure_branch` — the real answer is asserted in tests/engine/test_epic_branch.py (a real git repository: the branch is made at the start when missing)
- `Git.folder` — existing fake of tests/engine/test_run.py
- `Git.integration_lock` — the real answer is asserted in tests/engine/test_local_merge.py (a real file lock; the fake holds none, a scenario has one engine)
- `Git.merge_base` — existing fake of tests/engine/test_run.py (`merged` or `conflict`)
- `Git.prepare` — existing fake of tests/engine/test_run.py
- `Git.push` — existing fake of tests/engine/test_run.py (`RemoteMoved` over a remote that moved)

## Host
- `Host.branch_head` — existing fake of tests/engine/test_run.py
- `Host.checks` — existing fake of tests/engine/test_run.py
- `Host.default_branch` — existing fake of tests/engine/test_run.py
- `Host.edit_pr` — existing fake of tests/engine/test_run.py
- `Host.first_parents` — existing fake of tests/engine/test_run.py
- `Host.me` — existing fake of tests/engine/test_run.py
- `Host.merge` — existing fake of tests/engine/test_run.py (`StaleHead` over a moved head)
- `Host.open_pr` — existing fake of tests/engine/test_run.py
- `Host.pr` — existing fake of tests/engine/test_run.py
- `Host.pr_for_branch` — existing fake of tests/engine/test_run.py; the blocker's PR is the one of tests/engine/test_stack.py
- `Host.retarget` — existing fake of tests/engine/test_stack.py (the PR's base becomes the one asked)
- `Host.threads` — existing fake of tests/engine/test_run.py; a thread is a `Thread` of tests/engine/test_pr_comments.py

## Tracker
- `Tracker.blockers` — existing fake of tests/engine/test_stack.py (the open blockers)
- `Tracker.close` — existing fake of tests/engine/test_run.py
- `Tracker.closing_reference` — existing fake of tests/engine/test_run.py
- `Tracker.epic` — existing fake of tests/engine/numbered.py
- `Tracker.epic_of` — existing fake of tests/engine/test_stack.py
- `Tracker.epic_tasks` — existing fake of tests/engine/test_stack.py
- `Tracker.queue` — existing fake of tests/engine/numbered.py
- `Tracker.queue_candidates` — existing fake of tests/engine/test_stack.py
- `Tracker.set_status` — existing fake of tests/engine/test_run.py
- `Tracker.split` — existing fake of tests/engine/test_stack.py (the numbers of the sub-tasks made)
- `Tracker.task` — existing fake of tests/engine/test_run.py
