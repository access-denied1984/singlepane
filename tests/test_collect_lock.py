"""A project's collection lock held by another process leaves the pass free to go on with the other projects."""
import fcntl
import time

from singlepane.core import item_collection
from singlepane.core.items import Store


def test_a_held_collection_lock_is_skipped_without_waiting(tmp_path):
    store = Store(tmp_path / 'a')
    store.directory.mkdir(parents=True)
    called = []
    with (store.directory / '.collect.lock').open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        began = time.monotonic()
        started = item_collection.collect_and_start(store, lambda: called.append('collect') or [], called.append, 3)
    assert started == 0 and called == []
    assert time.monotonic() - began < 2


def test_one_project_s_held_lock_does_not_stop_another_project(tmp_path):
    held_store, free_store = Store(tmp_path / 'a'), Store(tmp_path / 'b')
    held_store.directory.mkdir(parents=True)
    seen = []
    with (held_store.directory / '.collect.lock').open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        item_collection.collect_and_start(held_store, lambda: seen.append('a') or [], lambda n: None, 1)
        item_collection.collect_and_start(free_store, lambda: seen.append('b') or [], lambda n: None, 1)
    assert seen == ['b']


def test_a_free_lock_collects_as_before(tmp_path):
    store = Store(tmp_path / 'a')
    called = []
    item_collection.collect_and_start(store, lambda: called.append('collect') or [], lambda n: None, 1)
    assert called == ['collect']


def test_collect_ready_gives_the_numbers_with_open_items_and_no_fix_run(tmp_path):
    store = Store(tmp_path / 'a')
    store.collect('pr:7', [dict(id='comment:1', subject='pr:7', source='conversation', ref='url', thread=None,
                                author='o', text='fix', created_at='now')])
    store.collect('pr:8', [])
    assert item_collection.collect_ready(store, lambda: [7, 8], None) == [7]


def test_collect_ready_gives_nothing_while_another_process_collects(tmp_path):
    store = Store(tmp_path / 'a')
    store.directory.mkdir(parents=True)
    with (store.directory / '.collect.lock').open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert item_collection.collect_ready(store, lambda: 1 / 0, None) == []
