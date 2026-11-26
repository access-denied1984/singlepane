"""GitHub connection shape probed with gh api graphql viewer.pullRequests."""
import sqlite3

import pytest

from agent_harness.core import item_collection


def connection(nodes, more=False, cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}


def comment(number, body):
    return {"databaseId": number, "url": f"https://example.test/{number}", "author": {"login": "owner"},
            "body": body, "createdAt": "2026-01-01T00:00:00Z"}


def test_paginated_comments_and_conversation_are_separate_and_edits_reopen(tmp_path):
    store = item_collection.Store(tmp_path)
    thread = {"id": "t1", "isResolved": False, "resolvedBy": None}
    pages = {
        ("threads", None): connection([thread]),
        ("thread_comments", None): connection([comment(1, "first")], True, "next"),
        ("thread_comments", "next"): connection([comment(2, "second")]),
        ("comments", None): connection([comment(3, "conversation")]),
        ("reviews", None): connection([]),
    }
    def fetch(kind, cursor, thread_id=None):
        return pages[kind, cursor]
    item_collection.collect_pr(store, 7, fetch, "owner")
    assert {i["id"] for i in store.read("pr:7")["items"]} == {"comment:1", "comment:2", "comment:3"}
    store.mark("pr:7", "comment:1", "done", "commit")
    pages["thread_comments", None] = connection([comment(1, "edited")], True, "next")
    item_collection.collect_pr(store, 7, fetch, "owner")
    assert next(i for i in store.read("pr:7")["items"] if i["id"] == "comment:1")["status"] == "open"


def test_over_100_threads_are_collected(tmp_path):
    store = item_collection.Store(tmp_path)
    def fetch(kind, cursor, thread_id=None):
        if kind == 'threads':
            if cursor is None:
                return connection([{'id': f't{i}', 'isResolved': False} for i in range(100)], True, 'next')
            return connection([{'id': 't100', 'isResolved': False}])
        if kind == 'thread_comments':
            return connection([comment(int(thread_id[1:]), 'request')])
        return connection([])
    item_collection.collect_pr(store, 7, fetch, 'owner')
    assert len(store.read('pr:7')['items']) == 101


def test_missing_comment_author_field_is_partial_read(tmp_path):
    store = item_collection.Store(tmp_path)
    partial = comment(1, 'request')
    del partial['author']
    def fetch(kind, cursor, thread_id=None):
        return connection([partial] if kind == 'comments' else [])
    with pytest.raises(item_collection.ReadError):
        item_collection.collect_pr(store, 7, fetch, 'owner')
    assert store.read('pr:7')['unreadable'] is True


def test_missing_cursor_marks_unreadable_without_deleting_prior_items(tmp_path):
    store = item_collection.Store(tmp_path)
    item_collection.collect_pr(store, 7, lambda kind, cursor, thread_id=None: connection([]), "owner")
    def bad(kind, cursor, thread_id=None):
        return connection([], True, None)
    with pytest.raises(item_collection.ReadError):
        item_collection.collect_pr(store, 7, bad, "owner")
    assert store.read("pr:7")["unreadable"] is True


def test_graphql_errors_are_not_partial_success():
    with pytest.raises(item_collection.ReadError):
        item_collection.graphql_data('{"data": {"search": {}}, "errors": [{"message": "failed"}]}')
    assert item_collection.graphql_data('{"data": {"ok": true}}') == {'ok': True}


def test_pull_request_connection_routes_thread_cursor():
    calls = []
    def query(document, **variables):
        calls.append((document, variables))
        return {'node': {'comments': connection([comment(1, 'test')])}}
    fetch = item_collection.pr_fetch(query, 'org', 'repo', 7)
    assert fetch('thread_comments', 'cursor', 'thread')['nodes'][0]['databaseId'] == 1
    assert calls[0][1] == {'id': 'thread', 'cursor': 'cursor'}


def test_search_paginates_and_rejects_partial_graphql_response():
    calls = []
    def query(document, **variables):
        calls.append(variables)
        if variables.get('cursor') is None:
            return {'search': connection([{'number': 1}], True, 'next')}
        return {'search': connection([{'number': 2}])}
    assert item_collection.open_prs(query, 'org/repo', 'me') == [1, 2]
    assert calls[1]['cursor'] == 'next'
    with pytest.raises(item_collection.ReadError):
        item_collection.open_prs(lambda *a, **kw: {}, 'org/repo', 'me')


def test_partial_search_node_is_read_error():
    with pytest.raises(item_collection.ReadError):
        item_collection.open_prs(lambda *a, **kw: {'search': connection([{}])}, 'org/repo', 'me')


def test_subjects_for_card_run_derive_pr_number_from_saved_url():
    assert item_collection.subjects({'id': 'card-run', 'pr': 'https://github.com/org/repo/pull/507'}) == [
        'run:card-run', 'pr:507']


def test_board_decisions_for_live_runs_only(tmp_path):
    db = tmp_path / 'board.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL)')
        conn.executemany('INSERT INTO task_comments VALUES (?,?,?,?,?)', [
            (1, 'task-1', 'owner', 'Owner decision: proceed', 10),
            (2, 'task-1', 'owner', 'ordinary comment', 11),
            (3, 'task-2', 'owner', 'Owner decision: finished', 12)])
    store = item_collection.Store(tmp_path)
    item_collection.collect_runs(store, [
        {'id': 'live', 'phase': 'WAITING_OWNER', 'tasks': ['task-1'], 'pr_number': 7},
        {'id': 'finished', 'phase': 'MERGED', 'tasks': ['task-2']}], db)
    assert [(i['id'], i['text']) for i in store.read('run:live')['items']] == [('decision:task-1:1', 'Owner decision: proceed')]
    assert item_collection.subjects({'id': 'live', 'pr_number': 7}) == ['run:live', 'pr:7']
    with pytest.raises(KeyError):
        store.read('run:finished')


def test_recollect_reads_the_run_and_marks_an_unreadable_pr(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import patch
    db = tmp_path / 'board.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL)')
        conn.execute("INSERT INTO task_comments VALUES (1, 'task-1', 'owner', 'Owner decision: go', 10)")
    store = item_collection.Store(tmp_path / 'state')
    project = SimpleNamespace(repo=tmp_path, items={'include_bots': False, 'resolved_closes': True})
    run = {'id': 'r', 'phase': 'RUNNING', 'tasks': ['task-1'], 'pr_number': 7}
    answers = {'user': 'me\n', 'repo': 'o/r\n'}

    def gh(*args, cwd=None):
        return answers['user' if args[0] == 'api' else 'repo']

    def broken(document, **variables):
        raise item_collection.ReadError('down')
    with patch.dict('os.environ', {'HERMES_KANBAN_DB': str(db)}), patch('agent_harness.core.kanban_run.gh', gh), \
            patch('agent_harness.core.alarms.report'):
        item_collection.recollect(project, store, run, query=broken)
    assert [i['id'] for i in store.read('run:r')['items']] == ['decision:task-1:1']
    assert store.read('pr:7')['unreadable'] is True
