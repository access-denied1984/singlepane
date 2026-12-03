- `review_limit`: the reviewer completed its board task with `verdict = escalate` (`review_cap.py`): the task is
  `done`, not blocked, and nothing on the board carries your decision. Never unblock, complete, triage or comment a
  round onto it. Decide each open finding of the wake text against the card and `roles/reviewer.md`: fix now (a real
  defect in the card's Scope), accepted (a known limitation, goes into the PR's Notes) or separate card (a real need
  outside the card; a draft line for the owner). Then answer once with
  `singlepane kanban decide <run> --fix N --accepted N --separate N` (comma-separated finding numbers from the wake
  text; every finding in exactly one list). Fix now starts a new worker task, the others go to the PR Notes and the
  delivery goes on; the reviewer may escalate again and each time the answer is this command.
