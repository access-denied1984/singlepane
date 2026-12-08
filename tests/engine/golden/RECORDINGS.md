# What the fakes of the scenarios answer, and where it was seen

One line per fake method the scenarios call: the method, and the real call that showed its answer (an adapter test fixture or a read-only sandbox
command) or the existing fake it is taken from. The classes are those of `world.py`, which subclass the world of `tests/engine/test_run.py`.

## Agent
- `Agent.start` — existing fake of tests/engine/test_run.py (a verdict per run; a worker leaves a commit behind)
- `Agent.poll` — existing fake of tests/engine/test_run.py
- `Agent.result` — existing fake of tests/engine/test_run.py

## Git
- `Git.apply_merge` — the real answer is asserted in tests/engine/test_local_merge.py (`test_the_checked_head_becomes_a_merge_commit_with_the_message_and_the_main_checkout_follows`: `applied`, the target moves to the new commit)
- `Git.base_ahead` — existing fake of tests/engine/test_stack.py (commits of the base the branch lacks, a number)
- `Git.branch_head` — the real answer is asserted in tests/engine/test_epic_branch.py (a real git repository: the commit of a branch, None when there is none)
- `Git.branch` — existing fake of tests/engine/test_run.py
- `Git.checkout_commit` — the real answer is asserted in tests/engine/test_git_adapter.py (`test_checkout_commit_gives_a_detached_worktree_at_the_commit`: a detached folder at the commit, the same one when repeated); the fake makes an empty repository
- `Git.checkout_busy` — the real answer is asserted in tests/engine/test_local_merge.py (`test_a_main_checkout_with_local_changes_waits_with_one_notice_and_merges_when_clean`: busy while the checkout has changes; the world's `busy`)
- `Git.checkout_state` — the real answer is asserted in tests/engine/test_local_merge.py (None when the checkout is not on the target, else whether its files are the target's); the fake says its files follow
- `Git.cleanup` — existing fake of tests/engine/test_run.py
- `Git.commit` — existing fake of tests/engine/test_run.py
- `Git.conflict` — existing fake of tests/engine/test_run.py
- `Git.contains` — existing fake of tests/engine/test_run.py
- `Git.ensure_branch` — the real answer is asserted in tests/engine/test_epic_branch.py (a real git repository: the branch is made at the start when missing)
- `Git.fetch` — the adapter reads the remote (no test of the real answer exists yet); the fake reads nothing, the world holds the remote's head
- `Git.folder` — existing fake of tests/engine/test_run.py
- `Git.integration_lock` — the real answer is asserted in tests/engine/test_local_merge.py (a real file lock; the fake holds none, a scenario has one engine)
- `Git.main_checkout` — the real answer is asserted in tests/engine/test_local_merge.py (the repository's own checkout); the fake gives a folder of the scenario
- `Git.merge_base` — existing fake of tests/engine/test_run.py (`merged` or `conflict`)
- `Git.prepare` — existing fake of tests/engine/test_run.py
- `Git.prepare_merge` — the real answer is asserted in tests/engine/test_local_merge.py (`ready` with the merge commit, `behind` over a target that moved, `busy` over a busy checkout)
- `Git.status_outside` — the real answer is asserted in tests/engine/test_run.py (`test_untracked_file_is_changed`: the paths git lists outside `.singlepane/`); the scenario fakes list none
- `Git.push` — existing fake of tests/engine/test_run.py (`RemoteMoved` over a remote that moved)
- `Git.recover_merge` — the real answer is asserted in tests/engine/test_local_merge.py (a merge that began is settled: `applied` | `not applied`); no scenario kills the engine inside a merge, the fake says `applied`
- `Git.remove` — existing fake of tests/engine/test_pr_comments.py and tests/engine/test_mentions.py (the worktree of a branch or a review is removed; none for a mention)
- `Git.sync_branch` — `missing` | `diverged` | `current` | `synced` (no test of the real answer exists yet); the fake says `current`: the worktree is at the remote head
- `Git.worktree_of` — existing fake of tests/engine/test_epic_branch.py (the worktree of an epic's branch, None without one); the real answer is asserted in tests/engine/test_git_adapter.py
- `Git.worktree` — existing fake of tests/engine/test_pr_comments.py (a folder per branch; the real answer is asserted in tests/engine/test_git_adapter.py `test_worktree_makes_one_folder_per_branch_and_reuses_it`)

## Command
- `Command.poll` — the real answer is asserted in tests/engine/test_run.py (`test_a_passing_command_makes_checks_passed_on_the_head`: a run ends, `finished`); the fake ends at once
- `Command.result` — the real answer is asserted in tests/engine/test_run.py (`test_a_failing_command_sends_the_worker_the_tail_of_its_output`: `{exit, head, tail}`; exit 0 passes); the fake exits 0 or 1 by the world's checks
- `Command.start` — the real call is asserted in tests/engine/test_run.py (`test_a_command_still_running_is_not_started_twice_and_a_new_engine_reads_a_finished_one`); the fake runs nothing

## Host
- `Host.branch_head` — existing fake of tests/engine/test_run.py
- `Host.checks` — existing fake of tests/engine/test_run.py
- `Host.default_branch` — existing fake of tests/engine/test_run.py
- `Host.edit_pr` — existing fake of tests/engine/test_run.py
- `Host.first_parents` — existing fake of tests/engine/test_run.py
- `Host.me` — existing fake of tests/engine/test_run.py
- `Host.merge` — existing fake of tests/engine/test_run.py (`StaleHead` over a moved head)
- `Host.open_pr` — existing fake of tests/engine/test_run.py
- `Host.post_review` — existing fake of tests/engine/test_pr_review.py (my review that holds the marker is returned, not posted again; the real answer is asserted in tests/engine/test_forgejo_reviews.py)
- `Host.pr_for_branch` — existing fake of tests/engine/test_run.py; the blocker's PR is the one of tests/engine/test_stack.py
- `Host.pr` — existing fake of tests/engine/test_run.py
- `Host.reply` — existing fake of tests/engine/test_pr_comments.py (my comment that holds the marker is returned, not posted again; the real answer is asserted in tests/engine/test_forgejo_reviews.py)
- `Host.retarget` — existing fake of tests/engine/test_stack.py (the PR's base becomes the one asked)
- `Host.reviews_by` — existing fake of tests/engine/test_pr_review.py (my reviews of a PR; the real answer is asserted in tests/engine/test_github_adapter.py `test_reviews_by_reads_two_pages_and_keeps_only_mine`)
- `Host.threads` — existing fake of tests/engine/test_run.py; a thread is a `Thread` of tests/engine/test_pr_comments.py

## Tracker
- `Tracker.blocking` — fake of tests/engine/golden/world.py (no open task waits on the task under test)
- `Tracker.blockers` — existing fake of tests/engine/test_stack.py (the open blockers)
- `Tracker.close` — existing fake of tests/engine/test_run.py
- `Tracker.close_epic` — existing fake of tests/engine/numbered.py (closes the epic as a task)
- `Tracker.closing_reference` — existing fake of tests/engine/test_run.py
- `Tracker.epic_of` — existing fake of tests/engine/test_stack.py
- `Tracker.epic_tasks` — existing fake of tests/engine/test_stack.py
- `Tracker.epic` — existing fake of tests/engine/numbered.py
- `Tracker.mention` — existing fake of tests/engine/test_mentions.py (the comment, None when deleted; the real answer is asserted in tests/engine/test_github_adapter.py)
- `Tracker.queue_candidates` — existing fake of tests/engine/test_stack.py
- `Tracker.queue` — existing fake of tests/engine/numbered.py
- `Tracker.set_epic_status` — existing fake of tests/engine/numbered.py (the status of the epic as a task)
- `Tracker.set_status` — existing fake of tests/engine/test_run.py
- `Tracker.split` — existing fake of tests/engine/test_stack.py (the numbers of the sub-tasks made)
- `Tracker.task` — existing fake of tests/engine/test_run.py
