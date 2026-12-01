"""The action registry (docs/items.md §8): schema check, keys, markers, perform and find of the built-ins."""
import json
from types import SimpleNamespace

import pytest

from agent_harness.core import actions
from agent_harness.core.items import MARKER
from agent_harness.ports.tracker import TrackerError
from agent_harness.settings import config


class FakeTracker:
    def __init__(self, found=None, response=None):
        self.calls, self.found, self.response = [], found, response

    def create(self, title, body):
        self.calls.append(('create', title, body))
        return 41

    def comment(self, number, text):
        self.calls.append(('comment', number, text))
        return self.response

    def find_action(self, kind, key, card=None):
        self.calls.append(('find', kind, key, card))
        return self.found


@pytest.fixture
def tracker(monkeypatch):
    fake = FakeTracker()
    monkeypatch.setattr(actions, 'tracker_client', lambda project: fake)
    return fake


PROJECT = SimpleNamespace(name='p', repo='/repo')


def test_registry_holds_the_built_ins_with_their_default_modes():
    assert {name: entry['default_mode'] for name, entry in actions.ACTIONS.items()} == {
        'tracker_task': 'ask', 'tracker_comment': 'ask', 'pr_reply': 'auto'}
    for entry in actions.ACTIONS.values():
        assert callable(entry['find']) and callable(entry['perform']) and entry['params']['type'] == 'object'


def test_settings_defaults_come_from_the_registry(monkeypatch):
    entry = dict(actions.ACTIONS['pr_reply'], default_mode='off')
    monkeypatch.setitem(actions.ACTIONS, 'ask_person', entry)
    assert config.action_settings({})['ask_person'] == 'off'
    assert config.action_settings({'ask_person': 'auto'})['ask_person'] == 'auto'


def test_key_is_item_sha_prefix_name_and_index():
    item = {'id': 'comment:7', 'text_sha': 'a' * 64}
    assert actions.key_of(item, 'tracker_task', 2) == 'comment:7:' + 'a' * 12 + ':tracker_task:2'


@pytest.mark.parametrize('request_, why', [
    ({'name': 'ring_bell', 'params': {}}, 'unknown action'),
    ({'name': 'tracker_task', 'params': {'title': 't'}}, 'body'),
    ({'name': 'tracker_task', 'params': {'title': 't', 'body': 3}}, 'body'),
    ({'name': 'tracker_task', 'params': {'title': 't', 'body': 'b', 'extra': 1}}, 'extra'),
    ({'name': 'tracker_task', 'params': 'x'}, 'params'),
    ('tracker_task', 'request'),
    ({'params': {}}, 'name'),
])
def test_invalid_requests_are_named(request_, why):
    assert why in actions.problem(request_)


def test_valid_request_has_no_problem():
    assert actions.problem({'name': 'tracker_task', 'params': {'title': 't', 'body': 'b'}}) is None
    assert actions.problem({'name': 'tracker_comment', 'params': {'card': '5', 'text': 'x'}}) is None


def test_tracker_task_writes_both_markers_and_returns_the_card_id(tracker):
    done = actions.ACTIONS['tracker_task']['perform'](PROJECT, {'title': 'T', 'body': 'B'}, 'k1')
    assert done == {'result': '41'}
    kind, title, body = tracker.calls[0]
    assert (kind, title) == ('create', 'T')
    assert MARKER in body and '<!-- harness:k1 -->' in body and body.startswith('B')


def test_tracker_task_refusal_of_the_tracker_is_not_bypassed(monkeypatch):
    class Refusing(FakeTracker):
        def create(self, title, body):
            raise TrackerError('create would go around the card process')
    monkeypatch.setattr(actions, 'tracker_client', lambda project: Refusing())
    with pytest.raises(TrackerError, match='card process'):
        actions.ACTIONS['tracker_task']['perform'](PROJECT, {'title': 'T', 'body': 'B'}, 'k1')


def test_find_goes_to_the_tracker_by_kind_key_and_card(tracker):
    tracker.found = {'result': '9'}
    assert actions.ACTIONS['tracker_task']['find'](PROJECT, 'k1', {'title': 'T', 'body': 'B'}) == {'result': '9'}
    assert actions.ACTIONS['tracker_comment']['find'](PROJECT, 'k2', {'card': '5', 'text': 'x'}) == {'result': '9'}
    assert tracker.calls == [('find', 'tracker_task', 'k1', None), ('find', 'tracker_comment', 'k2', '5')]


def test_tracker_comment_returns_the_comment_url_with_markers(tracker):
    tracker.response = {'html_url': 'https://x/c/1'}
    done = actions.ACTIONS['tracker_comment']['perform'](PROJECT, {'card': '5', 'text': 'hi'}, 'k')
    assert done == {'result': 'https://x/c/1'}
    kind, number, text = tracker.calls[0]
    assert (kind, number) == ('comment', '5') and MARKER in text and '<!-- harness:k -->' in text


def test_tracker_comment_without_a_url_in_the_reply_finds_it_and_fails_when_it_cannot(tracker):
    tracker.response = None
    tracker.found = {'result': 'c-9'}
    assert actions.ACTIONS['tracker_comment']['perform'](PROJECT, {'card': '5', 'text': 'hi'}, 'k') == {'result': 'c-9'}
    tracker.found = None
    with pytest.raises(TrackerError):
        actions.ACTIONS['tracker_comment']['perform'](PROJECT, {'card': '5', 'text': 'hi'}, 'k')


def reply_params(**more):
    return {'item': 'comment:7', 'text': 'Done.', 'pr': 12, 'source': 'thread_comment', 'thread': 'T1',
            'ref': 'https://github.test/p/12#r7', 'slug': 'o/r', **more}


def test_pr_reply_to_a_thread_uses_the_thread_reply_mutation(monkeypatch):
    seen = []
    monkeypatch.setattr(actions, 'gh', lambda *args, cwd=None: seen.append(args) or json.dumps(
        {'data': {'addPullRequestReviewThreadReply': {'comment': {'url': 'https://github.test/c/1'}}}}))
    done = actions.ACTIONS['pr_reply']['perform'](PROJECT, reply_params(), 'k')
    assert done == {'result': 'https://github.test/c/1'}
    flat = ' '.join(seen[0])
    assert 'addPullRequestReviewThreadReply' in flat and 't=T1' in flat
    assert MARKER in flat and '<!-- harness:k -->' in flat


def test_pr_reply_to_a_conversation_comment_or_review_posts_a_linked_comment(monkeypatch):
    seen = []
    monkeypatch.setattr(actions, 'gh', lambda *args, cwd=None: seen.append(args) or json.dumps({'html_url': 'https://github.test/c/2'}))
    done = actions.ACTIONS['pr_reply']['perform'](PROJECT, reply_params(source='review', thread=None), 'k')
    assert done == {'result': 'https://github.test/c/2'}
    assert 'repos/o/r/issues/12/comments' in seen[0]
    body = next(a for a in seen[0] if a.startswith('body='))
    assert body.startswith('body=https://github.test/p/12#r7\n\nDone.') and '<!-- harness:k -->' in body


def fake_query(thread_nodes, comment_nodes, fail=False):
    def query(document, **variables):
        if fail:
            return {'repository': None}
        if 'reviewThreads' in document:
            return {'repository': {'pullRequest': {'reviewThreads': {'nodes': [{'id': 'T1'}], 'pageInfo': {'hasNextPage': False}}}}}
        if 'PullRequestReviewThread' in document:
            return {'node': {'comments': {'nodes': thread_nodes, 'pageInfo': {'hasNextPage': False}}}}
        return {'repository': {'pullRequest': {'comments': {'nodes': comment_nodes, 'pageInfo': {'hasNextPage': False}}}}}
    return query


def node(body, url):
    return {'databaseId': 1, 'url': url, 'author': {'login': 'me'}, 'body': body, 'createdAt': 't'}


def test_pr_reply_find_looks_in_threads_and_conversation(monkeypatch):
    monkeypatch.setattr(actions, 'pr_query', lambda project: fake_query([node('x <!-- harness:k -->', 'u-thread')], []))
    assert actions.ACTIONS['pr_reply']['find'](PROJECT, 'k', reply_params()) == {'result': 'u-thread'}
    monkeypatch.setattr(actions, 'pr_query', lambda project: fake_query([], [node('<!-- harness:k -->', 'u-conv')]))
    assert actions.ACTIONS['pr_reply']['find'](PROJECT, 'k', reply_params()) == {'result': 'u-conv'}
    assert actions.ACTIONS['pr_reply']['find'](PROJECT, 'other', reply_params()) is None


def test_pr_reply_find_raises_on_a_partial_read(monkeypatch):
    monkeypatch.setattr(actions, 'pr_query', lambda project: fake_query([], [], fail=True))
    with pytest.raises(Exception):
        actions.ACTIONS['pr_reply']['find'](PROJECT, 'k', reply_params())


def test_pr_reply_context_comes_from_the_item(monkeypatch):
    monkeypatch.setattr(actions, 'gh', lambda *args, cwd=None: 'o/r\n')
    item = {'id': 'comment:7', 'subject': 'pr:12', 'source': 'thread_comment', 'thread': 'T1', 'ref': 'u'}
    assert actions.ACTIONS['pr_reply']['context'](PROJECT, item) == {
        'pr': 12, 'source': 'thread_comment', 'thread': 'T1', 'ref': 'u', 'slug': 'o/r'}
    with pytest.raises(TrackerError):
        actions.ACTIONS['pr_reply']['context'](PROJECT, dict(item, subject='run:nt-1'))


@pytest.mark.parametrize('name', [[], {}, 5, None, True])
def test_a_name_of_any_json_type_is_a_problem_not_an_error(name):
    assert actions.problem({'name': name, 'params': {}}) is not None


PROBE = {'type': 'object', 'required': ['count'], 'additionalProperties': False, 'properties': {
    'count': {'type': 'integer', 'minimum': 1},
    'tags': {'type': 'array', 'items': {'type': 'string'}},
    'mode': {'enum': ['a', 'b']},
    'extra': {'type': 'object', 'required': ['x'], 'additionalProperties': False,
              'properties': {'x': {'type': 'string', 'minLength': 1}}}}}


@pytest.mark.parametrize('params, ok', [
    ({'count': 2}, True),
    ({'count': 2, 'tags': ['a'], 'mode': 'b', 'extra': {'x': 'y'}}, True),
    ({}, False),
    ({'count': '3'}, False),
    ({'count': True}, False),
    ({'count': 0}, False),
    ({'count': 1, 'tags': [1]}, False),
    ({'count': 1, 'tags': 'a'}, False),
    ({'count': 1, 'mode': 'c'}, False),
    ({'count': 1, 'extra': {}}, False),
    ({'count': 1, 'extra': {'x': 1}}, False),
    ({'count': 1, 'extra': {'x': ''}}, False),
    ({'count': 1, 'extra': {'x': 'y', 'z': 1}}, False),
    ({'count': 1, 'other': 1}, False)])
def test_the_declared_schema_is_what_is_checked(monkeypatch, params, ok):
    monkeypatch.setitem(actions.ACTIONS, 'probe', {'params': PROBE, 'default_mode': 'ask'})
    assert (actions.problem({'name': 'probe', 'params': params}) is None) is ok
