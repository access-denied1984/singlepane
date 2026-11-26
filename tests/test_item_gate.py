"""Closing and confirming the items of a run, and what blocks a gate (docs/items.md §4-5)."""
from agent_harness.core import item_gate
from agent_harness.core.items import Store


def record(ident='decision:t_1:5', subject='run:nt-7', text='Owner decision: use X'):
    return dict(id=ident, subject=subject, source='decision', ref='board:t_1', thread=None, author='owner',
                text=text, created_at='2026-01-01T00:00:00Z')


def store_with(tmp_path, *records):
    store = Store(tmp_path)
    for subject in {r['subject'] for r in records}:
        store.collect(subject, [r for r in records if r['subject'] == subject])
    return store


def test_a_handoff_closes_an_item_with_evidence_and_a_reason(tmp_path):
    store = store_with(tmp_path, record('decision:t_1:5'), record('decision:t_1:6'))
    problems = item_gate.close(store, ['run:nt-7'], [
        {'id': 'decision:t_1:5', 'status': 'done', 'evidence': 'abc123'},
        {'id': 'decision:t_1:6', 'status': 'not_doing', 'reason': 'out of the card'}], 'worker')
    items = {i['id']: i for i in store.read('run:nt-7')['items']}
    assert problems == []
    assert (items['decision:t_1:5']['status'], items['decision:t_1:5']['evidence'], items['decision:t_1:5']['by']) \
        == ('done', 'abc123', 'worker')
    assert (items['decision:t_1:6']['status'], items['decision:t_1:6']['reason']) == ('not_doing', 'out of the card')


def test_an_open_item_without_an_entry_is_a_problem(tmp_path):
    store = store_with(tmp_path, record())
    problems = item_gate.close(store, ['run:nt-7'], [], 'worker')
    assert len(problems) == 1 and 'decision:t_1:5' in problems[0] and 'without an entry' in problems[0]
    assert store.read('run:nt-7')['items'][0]['status'] == 'open'


def test_an_unknown_id_is_a_problem_and_the_valid_entries_still_close(tmp_path):
    store = store_with(tmp_path, record())
    problems = item_gate.close(store, ['run:nt-7'], [{'id': 'nope', 'status': 'done', 'evidence': 'x'},
                                                      {'id': 'decision:t_1:5', 'status': 'done', 'evidence': 'sha'}], 'worker')
    assert len(problems) == 1 and 'nope' in problems[0] and 'unknown' in problems[0]
    assert store.read('run:nt-7')['items'][0]['status'] == 'done'


def test_done_without_evidence_and_not_doing_without_a_reason_are_problems(tmp_path):
    store = store_with(tmp_path, record('decision:t_1:5'), record('decision:t_1:6'), record('decision:t_1:7'))
    problems = item_gate.close(store, ['run:nt-7'], [
        {'id': 'decision:t_1:5', 'status': 'done', 'evidence': '  '},
        {'id': 'decision:t_1:6', 'status': 'not_doing'},
        {'id': 'decision:t_1:7', 'status': 'wrong', 'evidence': 'x'}], 'worker')
    assert len(problems) == 3
    assert {i['status'] for i in store.read('run:nt-7')['items']} == {'open'}


def test_an_item_waiting_for_the_owner_needs_no_entry(tmp_path):
    store = store_with(tmp_path, record())
    data = store.read('run:nt-7')
    data['items'][0]['waiting'].append(dict(qid='q', kind='owner_question', action_index=None, question='?',
                                             asked_at='t', answer=None))
    store.write('run:nt-7', data)
    assert item_gate.close(store, ['run:nt-7'], [], 'worker') == []


def test_a_missing_reviewer_entry_reopens_and_a_confirmed_one_keeps_the_item_closed(tmp_path):
    store = store_with(tmp_path, record('decision:t_1:5'), record('decision:t_1:6'))
    item_gate.close(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'status': 'done', 'evidence': 'a'},
                                           {'id': 'decision:t_1:6', 'status': 'done', 'evidence': 'b'}], 'worker')
    errors = item_gate.confirm(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'confirmed': True, 'why': 'ok'},
                                                      {'id': 'ghost', 'confirmed': True}])
    items = {i['id']: i for i in store.read('run:nt-7')['items']}
    assert (items['decision:t_1:5']['status'], items['decision:t_1:5']['confirmed']) == ('done', True)
    assert items['decision:t_1:6']['status'] == 'open'
    assert len(errors) == 1 and 'ghost' in errors[0]


def test_for_a_repeated_id_the_last_reviewer_entry_counts_and_junk_counts_as_nothing(tmp_path):
    store = store_with(tmp_path, record())
    item_gate.close(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'status': 'done', 'evidence': 'a'}], 'worker')
    item_gate.confirm(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'confirmed': True},
                                            {'id': 'decision:t_1:5', 'confirmed': False}, 'junk'])
    assert store.read('run:nt-7')['items'][0]['status'] == 'open'


def test_a_refusal_waits_for_the_owner_when_the_owner_accepts_refusals(tmp_path):
    store = store_with(tmp_path, record())
    item_gate.close(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'status': 'not_doing', 'reason': 'no'}], 'worker')
    item_gate.confirm(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'confirmed': True}], refusals='owner')
    item = store.read('run:nt-7')['items'][0]
    assert [q['kind'] for q in item['waiting']] == ['refusal'] and item['waiting'][0]['answer'] is None
    found = item_gate.blockers(store, ['run:nt-7'])
    assert [i['id'] for i in found['waiting']] == ['decision:t_1:5'] and not found['open']
    store.answer('run:nt-7', 'decision:t_1:5', None, 'yes')
    assert not item_gate.blockers(store, ['run:nt-7'])['waiting']
    item_gate.confirm(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'confirmed': True}], refusals='owner')
    assert len(store.read('run:nt-7')['items'][0]['waiting']) == 1       # asked once


def test_a_refusal_the_reviewer_confirmed_is_closed_when_the_reviewer_accepts_refusals(tmp_path):
    store = store_with(tmp_path, record())
    item_gate.close(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'status': 'not_doing', 'reason': 'no'}], 'worker')
    item_gate.confirm(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'confirmed': True}], refusals='reviewer')
    found = item_gate.blockers(store, ['run:nt-7'])
    assert not (found['open'] or found['waiting'] or found['unreadable'])


def test_blockers_name_open_unconfirmed_waiting_and_unreadable(tmp_path):
    store = store_with(tmp_path, record('decision:t_1:5'), record('decision:t_1:6'), record('decision:t_1:7'),
                       record('comment:1', subject='pr:3'))
    item_gate.close(store, ['run:nt-7'], [{'id': 'decision:t_1:5', 'status': 'done', 'evidence': 'a'}], 'worker')
    store.set_unreadable('pr:3')
    found = item_gate.blockers(store, ['run:nt-7', 'pr:3', 'pr:99'])
    assert sorted(i['id'] for i in found['open']) == ['comment:1', 'decision:t_1:6', 'decision:t_1:7']
    assert {i['id'] for i in found['unconfirmed']} == {'decision:t_1:5'}
    assert found['unreadable'] == ['pr:3']


def test_an_owner_session_close_needs_no_reviewer(tmp_path):
    store = store_with(tmp_path, record())
    store.mark('run:nt-7', 'decision:t_1:5', 'done', 'seen', 'owner')
    found = item_gate.blockers(store, ['run:nt-7'])
    assert not (found['open'] or found['unconfirmed'])


def test_a_refusal_with_an_answer_that_is_not_yes_or_no_stays_unsettled(tmp_path):
    question = dict(kind='refusal', answer={'text': 'maybe', 'at': 't'})
    assert not item_gate.settled(question)
    assert item_gate.settled(dict(kind='refusal', answer={'text': ' YES ', 'at': 't'}))
    assert item_gate.settled(dict(kind='owner_question', answer={'text': 'anything', 'at': 't'}))
    assert not item_gate.settled(dict(kind='owner_question', answer=None))


def test_a_question_left_on_a_closed_item_blocks_nothing_but_a_refusal_waits(tmp_path):
    store = store_with(tmp_path, record('decision:t_1:5'), record('decision:t_1:6'))
    data = store.read('run:nt-7')
    for item in data['items']:
        item['waiting'].append(dict(qid=item['id'], kind='owner_question', action_index=None, question='?',
                                    asked_at='t', answer=None))
    store.write('run:nt-7', data)
    store.mark('run:nt-7', 'decision:t_1:5', 'done', 'seen', 'owner')
    assert [i['id'] for i in item_gate.blockers(store, ['run:nt-7'])['waiting']] == ['decision:t_1:6']
