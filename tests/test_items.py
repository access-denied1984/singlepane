"""Item storage and transitions."""
import json

import pytest

from agent_harness.core import items


def comment(text="Please fix this", ident="comment:123"):
    return dict(id=ident, subject="pr:7", source="thread_comment", ref="https://example.test/comment/123",
                thread="thread-id", author="reviewer", text=text, created_at="2026-01-01T00:00:00Z")


def test_collect_close_and_edit_reopens(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [comment()])
    store.mark("pr:7", "comment:123", "done", "abc123", by="owner")
    store.collect("pr:7", [comment("Please fix this differently")])
    item = store.read("pr:7")["items"][0]
    assert item["status"] == "open"
    assert item["confirmed"] is None
    assert item["history"][-1]["note"] == "edited"
    assert json.loads((tmp_path / "items" / "pr:7.json").read_text())["subject"] == "pr:7"


def test_close_requires_evidence_and_unknown_item_fails(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [comment()])
    with pytest.raises(ValueError):
        store.mark("pr:7", "comment:123", "done", " ")
    with pytest.raises(KeyError):
        store.mark("pr:7", "comment:missing", "done", "evidence")


def test_marked_replies_ignored_but_unmarked_own_comment_is_item(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [comment("<!-- harness -->\nReply", "comment:1"),
                           dict(comment("Handwritten", "comment:2"), author="me")])
    assert [i["id"] for i in store.read("pr:7")["items"]] == ["comment:2"]


def test_profile_close_needs_reviewer_and_missing_confirmation_reopens(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [comment()])
    store.mark("pr:7", "comment:123", "not_doing", "reason", by="codex")
    store.review("pr:7", {})
    item = store.read("pr:7")["items"][0]
    assert item["status"] == "open"
    assert item["confirmed"] is False
