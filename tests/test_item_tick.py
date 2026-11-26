import json
import subprocess
import pytest
from types import SimpleNamespace
from unittest.mock import patch

from agent_harness import cli
from agent_harness.core import items


def test_failed_pr_search_marks_known_subject_unreadable_once(tmp_path):
    project = SimpleNamespace(repo='repo')
    store = items.Store(tmp_path)
    store.collect('pr:7', [])
    with patch.object(cli.item_collection, 'collect_runs'), \
         patch.object(cli.kanban_run, 'gh', side_effect=subprocess.CalledProcessError(1, 'gh')), \
         patch.object(cli.alarms, 'report') as alarm:
        for _ in range(2):
            with pytest.raises(cli.item_collection.ReadError):
                cli.collect_project_items(project, store)
    assert store.read('pr:7')['unreadable'] is True
    alarm.assert_called_once()


def test_local_delivery_collects_board_without_github(tmp_path):
    project = SimpleNamespace(repo='repo', delivery='local')
    store = items.Store(tmp_path)
    with patch.object(cli.item_collection, 'collect_runs') as collect, \
         patch.object(cli.kanban_run, 'gh', side_effect=AssertionError('unexpected GitHub read')):
        assert cli.collect_project_items(project, store) == []
    collect.assert_called_once()


def test_tick_collection_persists_both_pr_and_owner_decisions(tmp_path):
    project = SimpleNamespace(repo='repo', items={'include_bots': False, 'resolved_closes': True})
    store = items.Store(tmp_path)
    calls = []
    def collect_pr(store, number, fetch, me, **options):
        calls.append(number)
        store.collect(f'pr:{number}', [])
    with patch.object(cli.kanban_run, 'gh', side_effect=['me', 'org/repo']), \
         patch.object(cli.item_collection, 'open_prs', return_value=[7]), \
         patch.object(cli.item_collection, 'collect_pr', side_effect=collect_pr), \
         patch.object(cli.item_collection, 'collect_runs') as runs:
        assert cli.collect_project_items(project, store) == [7]
        assert calls == [7]
        assert runs.called
