"""The lifecycle of an item's actions (docs/items.md §8): requests, modes, the performing record, retries, outcome."""
import json
from types import SimpleNamespace

import pytest

from agent_harness.core import action_run, actions
from agent_harness.core.items import Store

SUBJECT = 'run:nt-7'
ITEM = 'decision:t_1:5'


def project(retries=3, **modes):
    return SimpleNamespace(actions={'tracker_task': 'auto', 'tracker_comment': 'ask', 'pr_reply': 'auto', **modes},
                           items={'max_action_retries': retries}, repo='/repo')


class Registry:
    """A registry entry that counts its calls and can be told to fail."""

    def __init__(self, store, fail=0, found=None, find_fails=0):
        self.performed, self.finds, self.fail, self.found, self.find_fails = [], [], fail, found, find_fails
        self.states = []
        self.store = store

    def find(self, project, key, params):
        self.finds.append(key)
        if self.find_fails:
            self.find_fails -= 1
            raise RuntimeError('partial search')
        return self.found

    def perform(self, project, params, key):
        self.states.append([a['state'] for a in self.store.read(SUBJECT)['items'][0]['actions']])
        self.performed.append(key)
        if self.fail:
            self.fail -= 1
            raise RuntimeError('tracker down')
        return {'result': f"card {len(self.performed)}"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.collect(SUBJECT, [dict(id=ITEM, subject=SUBJECT, source='decision', ref='board:t_1', thread=None,
                                 author='owner', text='Owner decision: ask the architect', created_at='2026-01-01T00:00:00Z')])
    entry = Registry(store)
    for name in ('tracker_task', 'tracker_comment'):
        monkeypatch.setitem(actions.ACTIONS, name, dict(actions.ACTIONS[name], find=entry.find, perform=entry.perform))
    return store, entry


TASK = {'name': 'tracker_task', 'params': {'title': 'T', 'body': 'B'}}
COMMENT = {'name': 'tracker_comment', 'params': {'card': '5', 'text': 'x'}}


def item_of(store):
    return store.read(SUBJECT)['items'][0]


def request(store, *requests):
    return action_run.register(store, SUBJECT, ITEM, list(requests), confirmed=True)


def test_a_valid_request_is_recorded_with_its_key_and_the_item_stays_open(world):
    store, _ = world
    assert request(store, TASK, COMMENT) == []
    item = item_of(store)
    sha = item['text_sha'][:12]
    assert item['status'] == 'open'
    assert [(a['name'], a['key'], a['state']) for a in item['actions']] == [
        ('tracker_task', f'{ITEM}:{sha}:tracker_task:0', 'pending'),
        ('tracker_comment', f'{ITEM}:{sha}:tracker_comment:1', 'pending')]


def test_the_same_request_twice_is_one_action(world):
    store, _ = world
    request(store, TASK)
    request(store, TASK)
    assert len(item_of(store)['actions']) == 1


@pytest.mark.parametrize('bad', [{'name': 'ring_bell', 'params': {}}, {'name': 'tracker_task', 'params': {'title': 'T'}}, 'x'])
def test_an_unknown_action_or_bad_params_become_a_question(world, bad):
    store, _ = world
    problems = request(store, bad)
    item = item_of(store)
    assert item['actions'] == [] and len(problems) == 1
    assert [q['kind'] for q in item['waiting']] == ['owner_question']
    assert json.dumps(bad) in item['waiting'][0]['question']


def test_auto_performs_once_after_the_go_and_closes_with_the_created_id(world):
    store, entry = world
    request(store, TASK)
    action_run.step(project(), store, [SUBJECT])
    item = item_of(store)
    assert item['status'] == 'done' and item['by'] == 'action:tracker_task' and 'card 1' in item['evidence']
    assert item['confirmed'] is None
    action_run.step(project(), store, [SUBJECT])
    assert len(entry.performed) == 1


def test_the_performing_record_is_written_before_perform(world):
    store, entry = world
    request(store, TASK)
    action_run.step(project(), store, [SUBJECT])
    assert entry.states == [['performing']]
    assert item_of(store)['actions'][0]['state'] == 'performed'


def test_off_skips_the_action_and_closes_not_doing(world):
    store, entry = world
    request(store, TASK)
    action_run.step(project(tracker_task='off'), store, [SUBJECT])
    item = item_of(store)
    assert entry.performed == [] and item['status'] == 'not_doing' and item['waiting'] == []
    assert 'tracker_task' in item['reason']


def test_ask_waits_for_yes_then_performs(world):
    store, entry = world
    request(store, TASK)
    ask = project(tracker_task='ask')
    action_run.step(ask, store, [SUBJECT])
    item = item_of(store)
    assert entry.performed == [] and item['status'] == 'open'
    assert [(q['kind'], q['action_index']) for q in item['waiting']] == [('action', 0)]
    action_run.step(ask, store, [SUBJECT])
    assert len(item_of(store)['waiting']) == 1 and entry.performed == []
    store.answer(SUBJECT, ITEM, None, 'yes')
    action_run.step(ask, store, [SUBJECT])
    assert len(entry.performed) == 1 and item_of(store)['status'] == 'done'


def test_ask_no_skips_the_action(world):
    store, entry = world
    request(store, TASK)
    ask = project(tracker_task='ask')
    action_run.step(ask, store, [SUBJECT])
    store.answer(SUBJECT, ITEM, None, 'no')
    action_run.step(ask, store, [SUBJECT])
    assert entry.performed == [] and item_of(store)['status'] == 'not_doing'


@pytest.mark.parametrize('order', [(0, 1), (1, 0)])
def test_two_ask_actions_answered_in_either_order(world, order):
    store, entry = world
    request(store, TASK, COMMENT)
    ask = project(tracker_task='ask', tracker_comment='ask')
    action_run.step(ask, store, [SUBJECT])
    questions = item_of(store)['waiting']
    assert sorted(q['action_index'] for q in questions) == [0, 1]
    for index in order:
        answer = 'yes' if index == 0 else 'no'
        qid = next(q['qid'] for q in item_of(store)['waiting'] if q['action_index'] == index)
        store.answer(SUBJECT, ITEM, qid, answer)
        action_run.step(ask, store, [SUBJECT])
    item = item_of(store)
    assert len(entry.performed) == 1
    assert item['status'] == 'not_doing' and 'tracker_task' in item['reason'] and 'tracker_comment' in item['reason']
    assert 'card 1' in item['reason']


def test_one_off_one_performed_closes_not_doing_listing_both(world):
    store, entry = world
    request(store, TASK, COMMENT)
    action_run.step(project(tracker_comment='off'), store, [SUBJECT])
    item = item_of(store)
    assert len(entry.performed) == 1 and item['status'] == 'not_doing'
    assert 'card 1' in item['reason'] and 'tracker_comment' in item['reason']


def test_two_performed_close_done_with_every_result(world):
    store, entry = world
    request(store, TASK, COMMENT)
    action_run.step(project(tracker_comment='auto'), store, [SUBJECT])
    item = item_of(store)
    assert item['status'] == 'done' and 'card 1' in item['evidence'] and 'card 2' in item['evidence']


def test_a_failed_perform_keeps_the_item_open_and_is_retried_once_per_pass(world):
    store, entry = world
    entry.fail = 1
    request(store, TASK)
    action_run.step(project(), store, [SUBJECT])
    item = item_of(store)
    assert item['status'] == 'open' and len(entry.performed) == 1
    assert item['actions'][0]['state'] == 'performing' and 'tracker down' in item['history'][-1]['note']
    action_run.step(project(), store, [SUBJECT])
    assert len(entry.performed) == 2 and entry.finds == [item['actions'][0]['key']]
    assert item_of(store)['status'] == 'done'
    action_run.step(project(), store, [SUBJECT])
    assert len(entry.performed) == 2


def test_a_performing_action_whose_result_is_found_is_not_performed_again(world):
    store, entry = world
    entry.fail = 1
    request(store, TASK)
    action_run.step(project(), store, [SUBJECT])
    entry.found = {'result': 'card 77'}
    action_run.step(project(), store, [SUBJECT])
    item = item_of(store)
    assert len(entry.performed) == 1 and item['status'] == 'done' and 'card 77' in item['evidence']


def test_a_failed_find_never_performs(world):
    store, entry = world
    entry.fail = 1
    request(store, TASK)
    action_run.step(project(), store, [SUBJECT])
    entry.find_fails = 1
    action_run.step(project(), store, [SUBJECT])
    assert len(entry.performed) == 1 and item_of(store)['status'] == 'open'
    action_run.step(project(), store, [SUBJECT])
    assert len(entry.performed) == 2 and item_of(store)['status'] == 'done'


def test_after_max_action_retries_the_owner_gets_a_question_and_nothing_is_tried_until_answered(world):
    store, entry = world
    entry.fail = 99
    request(store, TASK)
    for _ in range(3):
        action_run.step(project(retries=3), store, [SUBJECT])
    item = item_of(store)
    assert len(entry.performed) == 3
    assert [q['kind'] for q in item['waiting']] == ['owner_question'] and 'tracker down' in item['waiting'][0]['question']
    action_run.step(project(retries=3), store, [SUBJECT])
    assert len(entry.performed) == 3
    store.answer(SUBJECT, ITEM, None, 'try again')
    entry.fail = 0
    action_run.step(project(retries=3), store, [SUBJECT])
    assert len(entry.performed) == 4 and item_of(store)['status'] == 'done'


def test_an_item_without_actions_is_left_alone(world):
    store, entry = world
    action_run.step(project(), store, [SUBJECT])
    assert item_of(store)['status'] == 'open' and entry.performed == []


def test_unconfirmed_requests_wait_for_the_reviewer_and_are_withdrawn_without_a_true_entry(world):
    store, entry = world
    action_run.register(store, SUBJECT, ITEM, [TASK])
    action_run.step(project(), store, [SUBJECT])
    assert entry.performed == [] and item_of(store)['status'] == 'open'
    action_run.review(store, [SUBJECT], {})
    assert item_of(store)['actions'] == []
    action_run.register(store, SUBJECT, ITEM, [TASK])
    action_run.review(store, [SUBJECT], {ITEM: True})
    action_run.step(project(), store, [SUBJECT])
    assert len(entry.performed) == 1 and item_of(store)['status'] == 'done'


def test_a_valid_action_beside_an_unknown_one_does_not_close_the_item_until_the_question_is_answered(world):
    store, entry = world
    request(store, TASK, {'name': 'ring_bell', 'params': {}})
    action_run.step(project(), store, [SUBJECT])
    item = item_of(store)
    assert len(entry.performed) == 1 and item['status'] == 'open'
    assert [q['kind'] for q in item['waiting']] == ['owner_question']
    store.answer(SUBJECT, ITEM, None, 'drop it')
    action_run.step(project(), store, [SUBJECT])
    assert item_of(store)['status'] == 'done'


def test_a_yes_to_an_earlier_version_of_the_item_is_not_consent_to_a_new_action(world):
    store, entry = world
    request(store, COMMENT)
    action_run.step(project(), store, [SUBJECT])
    old = item_of(store)['waiting'][0]
    assert old['kind'] == 'action' and old['action_key'] == item_of(store)['actions'][0]['key']
    store.answer(SUBJECT, ITEM, None, 'yes')
    data = store.read(SUBJECT)
    store.collect(SUBJECT, [dict(id=ITEM, subject=SUBJECT, source='decision', ref='board:t_1', thread=None,
                                 author='owner', text='Owner decision: ask the architect, differently',
                                 created_at='2026-01-01T00:00:00Z')])
    request(store, {'name': 'tracker_comment', 'params': {'card': '6', 'text': 'y'}})
    action_run.step(project(), store, [SUBJECT])
    item = item_of(store)
    assert entry.performed == [] and item['status'] == 'open'
    fresh = [q for q in item['waiting'] if q['kind'] == 'action' and not q['answer']]
    assert len(fresh) == 1 and fresh[0]['action_key'] == item['actions'][0]['key']
    store.answer(SUBJECT, ITEM, None, 'no')
    action_run.step(project(), store, [SUBJECT])
    assert entry.performed == [] and item_of(store)['status'] == 'not_doing'


def test_an_unanswered_question_of_a_dropped_action_does_not_linger(world):
    store, entry = world
    request(store, COMMENT)
    action_run.step(project(), store, [SUBJECT])
    store.collect(SUBJECT, [dict(id=ITEM, subject=SUBJECT, source='decision', ref='board:t_1', thread=None,
                                 author='owner', text='Owner decision: changed', created_at='2026-01-01T00:00:00Z')])
    request(store, TASK)
    assert [q for q in item_of(store)['waiting'] if q['kind'] == 'action' and not q['answer']] == []


def test_an_attached_action_is_performed_but_never_closes_the_item(world):
    store, entry = world
    action_run.register(store, SUBJECT, ITEM, [TASK], confirmed=True, attached=True)
    action_run.step(project(), store, [SUBJECT])
    item = item_of(store)
    assert len(entry.performed) == 1 and item['actions'][0]['state'] == 'performed' and item['status'] == 'open'


def test_an_edited_item_drops_its_actions_and_an_old_yes_performs_nothing(world):
    store, entry = world
    request(store, TASK)
    ask = project(tracker_task='ask')
    action_run.step(ask, store, [SUBJECT])
    store.answer(SUBJECT, ITEM, None, 'yes')
    store.collect(SUBJECT, [dict(id=ITEM, subject=SUBJECT, source='decision', ref='board:t_1', thread=None,
                                 author='owner', text='Owner decision: something else', created_at='2026-01-01T00:00:00Z')])
    action_run.step(ask, store, [SUBJECT])
    assert entry.performed == [] and item_of(store)['actions'] == []


def test_step_performs_nothing_for_an_action_of_an_older_text_even_when_the_store_kept_it(world):
    store, entry = world
    request(store, TASK)
    ask = project(tracker_task='ask')
    action_run.step(ask, store, [SUBJECT])
    store.answer(SUBJECT, ITEM, None, 'yes')
    data = store.read(SUBJECT)
    data['items'][0]['text_sha'] = 'f' * 64      # the text changed; the actions of the old text are still recorded
    store.write(SUBJECT, data)
    action_run.step(ask, store, [SUBJECT])
    assert entry.performed == [] and item_of(store)['actions'] == [] and item_of(store)['status'] == 'open'


def test_a_held_attached_action_asks_but_is_not_performed_even_after_yes(world):
    store, entry = world
    action_run.register(store, SUBJECT, ITEM, [TASK], confirmed=True, attached=True)
    ask = project(tracker_task='ask')
    action_run.step(ask, store, [SUBJECT], hold_attached=True)
    store.answer(SUBJECT, ITEM, None, 'yes')
    action_run.step(ask, store, [SUBJECT], hold_attached=True)
    assert entry.performed == [] and len(item_of(store)['waiting']) == 1
    action_run.step(ask, store, [SUBJECT])
    assert len(entry.performed) == 1
