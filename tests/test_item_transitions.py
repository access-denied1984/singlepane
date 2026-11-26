"""Item transitions for resolved and deleted comments."""
from agent_harness.core import items


def record(ident="comment:1", text="Please fix"):
    return dict(id=ident, subject="pr:7", source="thread_comment", ref="https://example.test/1",
                thread="thread", author="reviewer", text=text, created_at="2026-01-01T00:00:00Z")


def test_resolution_by_other_closes_all_open_thread_items(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [record(), record("comment:2")], resolved={"thread": "reviewer"}, me="owner")
    result = store.read("pr:7")["items"]
    assert [(i["status"], i["by"], i["evidence"]) for i in result] == [
        ("done", "github:reviewer", "resolved by reviewer"),
        ("done", "github:reviewer", "resolved by reviewer"),
    ]


def test_own_resolution_and_disabled_resolution_leave_open(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [record()], resolved={"thread": "owner"}, me="owner")
    store.collect("pr:7", [record()], resolved={"thread": "reviewer"}, me="owner", resolved_closes=False)
    assert store.read("pr:7")["items"][0]["status"] == "open"


def test_deleted_comment_is_retained_with_single_history_note(tmp_path):
    store = items.Store(tmp_path)
    store.collect("pr:7", [record()])
    store.mark("pr:7", "comment:1", "done", "abc")
    store.collect("pr:7", [], complete=True)
    store.collect("pr:7", [], complete=True)
    item = store.read("pr:7")["items"][0]
    assert item["status"] == "done"
    assert [h["note"] for h in item["history"]].count("deleted") == 1


def test_confirmation_from_previous_round_stays_closed(tmp_path):
    store = items.Store(tmp_path)
    store.collect('pr:7', [record(), record('comment:2')])
    store.mark('pr:7', 'comment:1', 'done', 'proof', by='worker')
    store.review('pr:7', {'comment:1': True})
    store.mark('pr:7', 'comment:2', 'done', 'proof', by='worker')
    store.review('pr:7', {'comment:2': True})
    assert [(i['status'], i['confirmed']) for i in store.read('pr:7')['items']] == [
        ('done', True), ('done', True)]


def test_answer_requires_qid_for_multiple_questions(tmp_path):
    store = items.Store(tmp_path)
    store.collect('pr:7', [record()])
    with store.locked('pr:7'):
        data = store.read('pr:7')
        data['items'][0]['waiting'] = [
            {'qid': '1', 'kind': 'owner_question', 'answer': None},
            {'qid': '2', 'kind': 'owner_question', 'answer': None}]
        store.write('pr:7', data)
    import pytest
    with pytest.raises(ValueError):
        store.answer('pr:7', 'comment:1', None, 'answer')
    store.answer('pr:7', 'comment:1', '1', 'answer')
    assert store.read('pr:7')['items'][0]['waiting'][0]['answer']['text'] == 'answer'
