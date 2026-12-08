"""The tags a node of a scheme may carry and the reader that uses each; a tag not listed is a validator warning (`scheme_check`)."""

TAGS = {"target_journal": "works_on.journalled_target", "publishes": "run.expected_remote, run.pushed_commit", "head_made": "run.target_head",
        "delivers": "report.week, epics.delivering, run.epic_members, facts passed_any/…", "final": "facts reached('final'), epics.finished",
        "pr_summary": "pr_body.summary_of", "pr_checks": "pr_body.checks_of", "pr_review": "pr_body.review_of", "code_host": "inbox.last_output"}

# step name -> its tags, for the settings' `steps` lists until a scheme carries them (the Ledger)
OLD_TAGS = {"branch": frozenset({"target_journal"}), "push": frozenset({"publishes", "head_made"}), "review checkout": frozenset({"head_made"}),
            "merge": frozenset({"delivers", "final"}), "merge locally": frozenset({"delivers", "final"}), "worker": frozenset({"pr_summary"}),
            "checks": frozenset({"pr_checks"}), "reviewer": frozenset({"pr_review"})}
