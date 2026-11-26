import json
from types import SimpleNamespace
from unittest.mock import patch

from agent_harness import cli
from agent_harness.core import items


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
