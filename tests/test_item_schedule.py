"""Serialised collection and fix-run decisions."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

from singlepane.core import item_collection, items


def test_incomplete_fix_task_recovers_even_when_nothing_is_queued(tmp_path):
    store = items.Store(tmp_path)
    path = tmp_path / 'kanban' / 'fix.json'
    path.parent.mkdir()
    path.write_text(json.dumps({'id': 'fix', 'kind': 'fix', 'pr_number': 7, 'phase': 'PREPARE',
                                'tasks': [], 'brief_pr': {}}))
    recovered = []
    assert item_collection.start_fixes(store, [], lambda _: None, 0, recover=lambda run: recovered.append(run['id'])) == 0
    assert recovered == ['fix']


def test_a_failed_collection_raises_and_detects_nothing(tmp_path):
    import pytest
    def collect():
        raise item_collection.ReadError('network down')
    with pytest.raises(item_collection.ReadError):
        item_collection.detect_fixes(items.Store(tmp_path), collect)


def test_two_ticks_start_one_fix_and_retire_seen(tmp_path):
    store = items.Store(tmp_path)
    (tmp_path / 'pr-fixes-seen.json').write_text('{}')
    store.collect('pr:7', [dict(id='comment:1', subject='pr:7', source='conversation', ref='url',
                                thread=None, author='owner', text='fix', created_at='now')])
    started = []
    barrier = threading.Barrier(2)
    def tick():
        barrier.wait()
        numbers = item_collection.detect_fixes(store, lambda: [7])
        def start(number):
            started.append(number)
            path = tmp_path / 'kanban' / 'fix.json'
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({'id': 'fix', 'kind': 'fix', 'pr_number': number, 'phase': 'RUNNING'}))
        item_collection.start_fixes(store, [7], start, budget=1)
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: tick(), range(2)))
    assert started == [7]
    assert (tmp_path / 'pr-fixes-seen.json.retired').exists()
