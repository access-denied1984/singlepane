"""GitHub connection shape probed with gh api graphql viewer.pullRequests."""
import sqlite3

import pytest

from singlepane.core import item_collection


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
    with patch.dict('os.environ', {'HERMES_KANBAN_DB': str(db)}), patch('singlepane.core.kanban_run.gh', gh), \
            patch('singlepane.core.alarms.report'):
        item_collection.recollect(project, store, run, query=broken)
    assert [i['id'] for i in store.read('run:r')['items']] == ['decision:task-1:1']
    assert store.read('pr:7')['unreadable'] is True


def board_with_events(tmp_path, comments, events):
    db = tmp_path / 'board.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL)')
        conn.execute('CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL)')
        conn.executemany('INSERT INTO task_comments VALUES (?,?,?,?,?)', comments)
        conn.executemany('INSERT INTO task_events (task_id, kind, created_at, payload) VALUES (?,?,?,?)', [(e + (None,))[:4] for e in events])
    return db


def collected(tmp_path, db):
    store = item_collection.Store(tmp_path / 'state')
    item_collection.collect_runs(store, [{'id': 'r', 'phase': 'RUNNING', 'tasks': ['t_1']}], db)
    return {i['id']: i for i in store.read('run:r')['items']}


ANSWER = 'Owner decision: yes (harness:blocked:t_1 @2026-12-03T10:00:00Z)'


ANSWER_2 = 'Owner decision: no (harness:blocked:t_1 @2026-12-03T10:00:01Z)'


def test_an_answer_to_a_block_is_closed_by_the_handoff_after_it(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'review_requested', 90), ('t_1', 'commented', 100), ('t_1', 'unblocked', 100),
                            ('t_1', 'review_requested', 150)])
    item = collected(tmp_path, db)['decision:t_1:5']
    assert item['status'] == 'done'
    assert 'review_requested, событие 4' in item['evidence']


def test_a_completed_handoff_closes_the_answer_too(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 100), ('t_1', 'completed', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_an_answer_to_a_block_without_a_handoff_after_it_stays_open(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'review_requested', 90), ('t_1', 'commented', 100), ('t_1', 'blocked', 120),
                            ('t_1', 'worker_result', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


def test_an_owner_decision_without_a_block_reference_stays_open_after_a_handoff(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', 'Owner decision: also add X', 100)],
                           [('t_1', 'commented', 100), ('t_1', 'review_requested', 150), ('t_1', 'completed', 160)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


def test_a_block_reference_to_another_task_does_not_make_an_answer(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', 'Owner decision: yes (harness:blocked:t_9 @x)', 100)],
                           [('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


def test_a_closed_answer_stays_closed_on_the_next_collection(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    collected(tmp_path, db)
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_a_handoff_in_the_same_second_as_the_answer_closes_it_only_after_the_comment(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'review_requested', 100), ('t_1', 'blocked', 100), ('t_1', 'commented', 100),
                            ('t_1', 'unblocked', 100), ('t_1', 'review_requested', 100)])
    item = collected(tmp_path, db)['decision:t_1:5']
    assert item['status'] == 'done'
    assert 'review_requested, событие 5' in item['evidence']


def test_a_handoff_in_the_same_second_before_the_comment_does_not_close_the_answer(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'blocked', 100), ('t_1', 'review_requested', 100), ('t_1', 'commented', 100)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


def test_a_new_answer_is_not_closed_by_the_earlier_handoff_of_the_same_second(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100), (6, 't_1', 'owner', ANSWER_2, 100)],
                           [('t_1', 'blocked', 100), ('t_1', 'commented', 100), ('t_1', 'unblocked', 100),
                            ('t_1', 'review_requested', 100), ('t_1', 'blocked', 100), ('t_1', 'commented', 100)])
    items = collected(tmp_path, db)
    assert items['decision:t_1:5']['status'] == 'done'
    assert items['decision:t_1:6']['status'] == 'open'


def test_a_block_after_the_answer_and_handoff_of_the_same_second_does_not_hide_the_handoff(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'blocked', 100), ('t_1', 'commented', 100), ('t_1', 'unblocked', 100),
                            ('t_1', 'review_requested', 100), ('t_1', 'blocked', 100)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_comments_that_do_not_match_the_commented_events_close_nothing(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100), (6, 't_1', 'owner', 'note', 101)],
                           [('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


SPECIFIED = 'Specified — updated title and promoted to todo.'


INVALIDATED = "Invalidated: ancestor t_0 was reopened; retracted from 'done' to 'todo' (will resume via 'ready')."


def test_a_service_comment_before_the_answer_does_not_stop_the_handoff_from_closing_it(tmp_path):
    db = board_with_events(tmp_path, [(4, 't_1', 'board', SPECIFIED, 90), (5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'specified', 90), ('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_a_service_comment_after_the_answer_does_not_stop_the_handoff_from_closing_it(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100), (6, 't_1', 'board', INVALIDATED, 100)],
                           [('t_1', 'commented', 100), ('t_1', 'descendant_invalidated', 100),
                            ('t_1', 'review_requested', 100)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_an_earlier_handoff_does_not_close_the_answer_around_service_comments(tmp_path):
    db = board_with_events(tmp_path, [(4, 't_1', 'board', SPECIFIED, 100), (5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'review_requested', 100), ('t_1', 'specified', 100), ('t_1', 'commented', 100)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


def test_a_comment_of_another_author_than_the_commented_event_is_not_placed(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 100, '{"author": "someone", "len": 99}'), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'


def test_a_commented_event_of_the_same_author_places_the_comment(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 100, '{"author": "owner", "len": %d}' % len(ANSWER)), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_a_plain_comment_that_starts_like_a_service_comment_is_placed(tmp_path):
    db = board_with_events(tmp_path, [(4, 't_1', 'agent', SPECIFIED, 90), (5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 90), ('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_a_plain_invalidated_look_alike_after_the_answer_does_not_hide_the_handoff(tmp_path):
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', ANSWER, 100), (6, 't_1', 'agent', INVALIDATED, 101)],
                           [('t_1', 'commented', 100), ('t_1', 'commented', 101), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_a_real_service_comment_is_told_from_a_plain_look_alike_by_its_event(tmp_path):
    db = board_with_events(tmp_path, [(3, 't_1', 'agent', SPECIFIED, 80), (4, 't_1', 'board', SPECIFIED, 90), (5, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 80, '{"author": "agent", "len": 99}'), ('t_1', 'specified', 90),
                            ('t_1', 'commented', 100, '{"author": "owner", "len": 99}'), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'done'


def test_many_plain_look_alikes_do_not_stop_the_handoff_from_closing_the_answer(tmp_path):
    look_alikes = [(i, 't_1', 'agent', SPECIFIED, 50 + i) for i in range(1, 18)]
    db = board_with_events(tmp_path, look_alikes + [(30, 't_1', 'owner', ANSWER, 100)],
                           [('t_1', 'commented', 50 + i) for i in range(1, 18)] + [('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:30']['status'] == 'done'


def test_many_plain_look_alikes_around_one_real_service_comment_still_close_the_answer(tmp_path):
    rows = [(i, 't_1', 'agent', SPECIFIED, 50 + i) for i in range(1, 18)] + [(20, 't_1', 'board', SPECIFIED, 80), (30, 't_1', 'owner', ANSWER, 100)]
    events = [('t_1', 'commented', 50 + i, '{"author": "agent", "len": 99}') for i in range(1, 18)] + [
        ('t_1', 'specified', 80), ('t_1', 'commented', 100, '{"author": "owner", "len": 99}'), ('t_1', 'review_requested', 150)]
    assert collected(tmp_path, board_with_events(tmp_path, rows, events))['decision:t_1:30']['status'] == 'done'


def test_many_plain_look_alikes_among_many_real_service_comments_still_close_the_answer(tmp_path):
    rows, events = [], []
    for n in range(21):
        if n % 4 == 3:
            rows.append((n + 1, 't_1', 'board', SPECIFIED, 50 + n))
            events.append(('t_1', 'specified', 50 + n))
        else:
            rows.append((n + 1, 't_1', 'agent', SPECIFIED, 50 + n))
            events.append(('t_1', 'commented', 50 + n, '{"author": "agent", "len": 99}'))
    rows.append((100, 't_1', 'owner', ANSWER, 100))
    events += [('t_1', 'commented', 100, '{"author": "owner", "len": 99}'), ('t_1', 'review_requested', 150)]
    assert sum(r[2] == 'board' for r in rows) == 5
    assert collected(tmp_path, board_with_events(tmp_path, rows, events))['decision:t_1:100']['status'] == 'done'


def test_a_history_longer_than_the_recursion_limit_still_closes_the_answer(tmp_path):
    count = 3000
    rows = [(i, 't_1', 'agent', 'note %d' % i, 10 + i) for i in range(1, count)] + [(count + 1, 't_1', 'owner', ANSWER, 100000)]
    events = [('t_1', 'commented', 10 + i) for i in range(1, count)] + [('t_1', 'commented', 100000), ('t_1', 'review_requested', 100001)]
    assert collected(tmp_path, board_with_events(tmp_path, rows, events))[f'decision:t_1:{count + 1}']['status'] == 'done'


def test_an_answer_that_names_a_task_with_the_same_prefix_is_not_closed(tmp_path):
    other = ANSWER.replace('harness:blocked:t_1', 'harness:blocked:t_10')
    assert other != ANSWER
    db = board_with_events(tmp_path, [(5, 't_1', 'owner', other, 100)],
                           [('t_1', 'commented', 100), ('t_1', 'review_requested', 150)])
    assert collected(tmp_path, db)['decision:t_1:5']['status'] == 'open'
