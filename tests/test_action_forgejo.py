import pytest

from agent_harness.adapters.forgejo.client import Forgejo, WorkflowForgejo
from types import SimpleNamespace
from agent_harness.ports.tracker import TrackerError


def test_find_task_checks_exact_marker_and_excludes_pull_requests(monkeypatch):
    client = Forgejo('https://example.invalid/api/v1/repos/a/b', 'token')
    def pages(path, query):
        assert path == '/issues'
        assert query == {'state': 'all', 'type': 'issues'}
        return [
            {'number': 1, 'body': '<!-- harness:key-extra -->'},
            {'number': 2, 'body': '<!-- harness:key -->', 'pull_request': {'url': 'x'}},
            {'number': 3, 'body': 'body\n<!-- harness:key -->', 'pull_request': None},
        ]
    monkeypatch.setattr(client, 'pages', pages)
    assert client.find_action('tracker_task', 'key') == {'result': '3'}
    assert client.find_action('tracker_task', 'missing') is None


def test_find_comment_returns_url_and_propagates_search_failure(monkeypatch):
    client = Forgejo('https://example.invalid/api/v1/repos/a/b', 'token')
    monkeypatch.setattr(client, 'pages', lambda path: [{'body': '<!-- harness:key -->', 'html_url': 'https://example.invalid/comment/7'}])
    assert client.find_action('tracker_comment', 'key') == {'result': 'https://example.invalid/comment/7'}
    def failed(path):
        raise TrackerError('partial search')
    monkeypatch.setattr(client, 'pages', failed)
    with pytest.raises(TrackerError, match='partial search'):
        client.find_action('tracker_comment', 'key')


def test_find_task_rejects_truncated_pages(monkeypatch):
    client = Forgejo('https://example.invalid/api/v1/repos/a/b', 'token')
    pages = iter([([{'id': 1, 'number': 1, 'body': ''}], {'X-Total-Count': '2'}), ([], {'X-Total-Count': '2'})])
    monkeypatch.setattr(client, 'exchange', lambda *args, **kwargs: next(pages))
    with pytest.raises(TrackerError):
        client.find_action('tracker_task', 'key')


def test_comment_returns_result_url(monkeypatch):
    client = Forgejo('https://example.invalid/api/v1/repos/a/b', 'token')
    monkeypatch.setattr(client, 'call', lambda method, path, body: {'html_url': 'https://example.invalid/comment/7'})
    assert client.comment(4, 'text') == {'html_url': 'https://example.invalid/comment/7'}


def test_workflow_comment_returns_result_url(monkeypatch):
    client = object.__new__(WorkflowForgejo)
    client.statuses = SimpleNamespace(form=SimpleNamespace(claim_prefix='claim:', release_prefix='release:', owner_word_prefix='owner:'))
    monkeypatch.setattr(client, 'call', lambda method, path, body: {'html_url': 'https://example.invalid/comment/7'})
    assert client.comment(4, 'text') == {'html_url': 'https://example.invalid/comment/7'}
