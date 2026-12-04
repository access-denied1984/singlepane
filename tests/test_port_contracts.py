import importlib
import inspect
import json
from pathlib import Path

import pytest


OPERATIONS = {
    "tracker": "reachable access issue status open_cards labelled labels columns members container me relations blockers is_mine notifications url epics epic_cards plan_epic card tagged create create_group edit rename close assign comment set_status block set_parent label look claim release finish batch scenario settle checkpoint_dependencies checkpoint_blockers checkpoint team_docs",
    "githost": "auth_status auth_token user repo_view pr_list pr_view pr_diff open_pr pr_edit pr_merge pr_unstack pr_request_reviewers review_threads pr_reply_thread post_review pr_reviews pr_comments comment_author prs_updated_since issue_timeline ci_runs ci_log ci_rerun ci_artifact notifications repo_events webhook_ensure webhook_test pr_comment_event",
    "board": "create show list block unblock complete request_review reclaim comment",
    "notify": "send pin list_pins ask",
    "model_client": "usage subagent_file capabilities",
    "session_hooks": "role_session_started role_session_ended",
}


@pytest.mark.parametrize("port,operations", OPERATIONS.items())
def test_schema_and_protocol_cover_operations(port, operations):
    path = Path(__file__).parents[1] / "singlepane" / "ports" / "schemas" / f"{port}.json"
    schema = json.loads(path.read_text())
    assert schema["port"] == port
    assert schema["version"] == "1.0"
    assert set(schema["operations"]) == set(operations.split())
    cls = getattr(importlib.import_module(f"singlepane.ports.{port}"), "".join(part.title() for part in port.split("_")))
    for name, operation in schema["operations"].items():
        method = getattr(cls, name)
        inputs = operation["input"]
        if "$ref" in inputs:
            inputs = schema["$defs"][inputs["$ref"].removeprefix("#/$defs/")]
        assert set(inspect.signature(method).parameters) - {"self"} == set(inputs["properties"])
        assert "output" in operation
