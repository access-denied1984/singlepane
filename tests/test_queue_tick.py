"""The tick starts work through the queue rule: kinds, tiebreak, sources, the owner's old priority, the events that carry
it, and one project's lock that no other project waits for."""
import dataclasses
import functools
import json
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from singlepane import cli
from singlepane.core import controls, events as inbox, queue_dispatch, queue_intents, queue_store, run_events
from singlepane.settings import config, workflow

OLD_PRIORITY = ['pr_fix', 'comment_reply', 'colleague_review', 'card', 'epic']


class Tick:
    def __init__(self, tmp_path, tables=None, names=('a', 'b')):
        self.tmp_path, self.events, self.alarms = tmp_path, [], []
        self.controls_file = tmp_path / 'controls.json'
        self.projects = {name: config.Project(name=name, repo=str(tmp_path / name), key=name.upper(), tracker='acme',
                                              delivery='local', workflow=workflow.build(
                                                  project={'queue': (tables or {}).get(name, {})}, project_name=name))
                         for name in names}
        self.machine = config.Machine({}, {}, None, self.projects)
        self.fix_numbers = {name: [] for name in names}
        self.ready = {}
        self.unreadable = set()      # the projects whose PR items cannot be read
        self.closed = set()          # the cards the tracker has closed

    def state(self, name):
        return self.tmp_path / 'state' / name

    def collect_fixes(self, machine, project, mode):
        if project.name in self.unreadable:
            raise cli.item_collection.ReadError('network down')
        return list(self.fix_numbers[project.name])

    def plan(self, port, entries, ways, **kwargs):
        numbers = [n for e in entries for n in self.ready.get(e.get('name', e.get('number')), [e.get('number')])]
        return SimpleNamespace(denied=False, ready=numbers, prepared={}, titles={n: f'T{n}' for n in numbers},
                               finished=[], waiting={}, cycles={})

    def run(self, budget=5, real_sweep=False, **more):
        def start(project, number, state, tracker, **kwargs):
            self.events.append(('card', project.name, number))
            (state / 'kanban').mkdir(parents=True, exist_ok=True)
            (state / 'kanban' / f'run-{number}.json').write_text(json.dumps({'id': f'run-{number}', 'phase': 'RUNNING', 'number': number}))

        def fix(project, number, state, **kwargs):
            self.events.append(('fix', project.name, number))
        port = SimpleNamespace(card=lambda number: SimpleNamespace(takeable=number not in self.closed,
                                                                   why='closed' if number in self.closed else None))
        patches = [(cli.reconcile, 'record', lambda *a: None), (cli, 'poll_cards', lambda *a, **k: None),
                   (cli, 'controls_path_of_mode', lambda mode: self.controls_file),
                   (cli, 'REVIEW_DRAFTS', self.tmp_path / 'pending.json'),
                   (cli, 'state_dir_of', lambda repo: self.state(Path(repo).name)),
                   (cli, 'active_runs', lambda machine, project=None: 0),
                   (cli, 'doctor_pass', lambda *a: {'stop': False, 'problems': []}),
                   (cli, 'collect_pr_fixes', self.collect_fixes),
                   (cli, 'tracker_for', lambda p: None), (cli, 'pick_pair', lambda *a: ('w', 'r')),
                   (cli.planning, 'build_port', lambda project: port), (cli.planning, 'plan', self.plan),
                   (cli.delivery, 'for_project', lambda *a: SimpleNamespace(busy=lambda: set())),
                   (cli.workers, 'reconcile', lambda *a: None), (cli.alarms, 'report', self.alarms.append),
                   (cli.kanban_run, 'start', start), (cli.kanban_run, 'fix_pr', fix),
                   (cli.kanban_run, 'ready_waiters', lambda *a: []),
                   (cli.modes, 'allowed', lambda *a: (budget, '')), (cli.modes, 'started', lambda *a: None)]
        if real_sweep:
            patches.append((run_events.Handlers, 'preflight', lambda self, project: True))
        else:
            patches.append((cli.kanban_run, 'sweep', lambda *a, **kw: {}))
        with ExitStack() as stack:
            for obj, name, value in patches:
                stack.enter_context(patch.object(obj, name, value))
            cli.run_tick(self.machine, lambda text: None, False, self.tmp_path / 'mode.json')
        return [event for event in self.events]


def queue(tick, *entries):
    queue_intents.save(queue_intents.of_machine(tick.controls_file), [{**e, 'project': e.get('project', 'a')} for e in entries], now=0.0)
    controls.update(tick.controls_file, jobs={'pr_fixes': True})


def test_the_epic_kind_is_a_kind_of_its_own_and_one_the_list_leaves_out_never_starts(tmp_path):
    tick = Tick(tmp_path, {'a': {'kinds': ['card']}}, names=('a',))
    queue(tick, {'kind': 'epic', 'name': 'E'}, {'kind': 'card', 'number': 1})
    tick.ready = {'E': [2]}
    assert tick.run() == [('card', 'a', 1)]


def test_a_reversed_pair_of_kinds_starts_the_epic_card_first(tmp_path):
    tick = Tick(tmp_path, {'a': {'kinds': ['epic', 'card']}}, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'epic', 'name': 'E'})
    tick.ready = {'E': [2]}
    assert tick.run(budget=1) == [('card', 'a', 2)]


def test_the_default_kinds_start_the_card_before_the_epic_cards_in_queue_order(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'epic', 'name': 'E'}, {'kind': 'card', 'number': 1})
    tick.ready = {'E': [2]}
    assert tick.run(budget=1) == [('card', 'a', 1)]


@pytest.mark.parametrize('tiebreak,first', [('queue_order', 1), ('oldest', 2)])
def test_the_tiebreak_decides_between_cards_of_one_kind(tmp_path, tiebreak, first):
    tick = Tick(tmp_path, {'a': {'tiebreak': tiebreak}}, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'card', 'number': 2})
    store = queue_store.Store(queue_store.path_of(tick.controls_file))
    store.add('card', 'a', 1, {'number': 1, 'on_prs': [], 'title': 'T1'}, now=500.0)      # the queue remembers when each card came
    store.add('card', 'a', 2, {'number': 2, 'on_prs': [], 'title': 'T2'}, now=100.0)
    assert tick.run(budget=1) == [('card', 'a', first)]


def test_intake_off_starts_nothing_and_reads_no_source(tmp_path):
    tick = Tick(tmp_path, {'a': {'intake': 'off'}}, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1})
    tick.fix_numbers['a'] = [7]
    assert tick.run() == []


def test_sources_decide_which_kinds_enter_the_queue(tmp_path):
    tick = Tick(tmp_path, {'a': {'sources': ['card']}}, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'epic', 'name': 'E'})
    tick.ready, tick.fix_numbers['a'] = {'E': [2]}, [7]
    assert tick.run() == [('card', 'a', 1)]


def test_the_owner_s_old_priority_orders_the_kinds_until_a_layer_sets_them(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1})
    controls.update(tick.controls_file, policy={'priority': ['cards', 'pr_fixes']})
    tick.fix_numbers['a'] = [7]
    assert tick.run(budget=1) == [('card', 'a', 1)]
    other = Tick(tmp_path / 'again', {'a': {'kinds': ['pr_fix', 'card', 'epic']}}, names=('a',))
    (tmp_path / 'again').mkdir()
    queue(other, {'kind': 'card', 'number': 1})
    controls.update(other.controls_file, policy={'priority': ['cards', 'pr_fixes']})
    other.fix_numbers['a'] = [7]
    assert other.run(budget=1) == [('fix', 'a', 7)]          # the project's own `[queue] kinds` wins


def test_the_machine_and_the_project_limits_bound_the_starts(tmp_path):
    tick = Tick(tmp_path)
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'card', 'number': 1, 'project': 'b'},
          {'kind': 'card', 'number': 2, 'project': 'b'})
    controls.update(tick.controls_file, project='b', max_active=1)
    assert tick.run(budget=5) == [('card', 'a', 1), ('card', 'b', 1)]       # b is at its limit of 1 after one start


def test_the_events_carry_the_start_and_are_handled(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1})
    tick.run()
    sent, _ = inbox.read(tick.state('a'))
    assert {e['kind'] for e in sent} == {'queue.changed', 'slot.free'}
    assert all(inbox.is_done(tick.state('a'), e['id']) for e in sent)


def test_an_entry_a_reaction_queued_starts_when_the_source_lists_nothing(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick)
    queue_store.Store(queue_store.path_of(tick.controls_file)).add('pr_fix', 'a', 7, {'origin': queue_store.REACTION}, now=1.0)
    assert tick.run() == [('fix', 'a', 7)]
    sent, _ = inbox.read(tick.state('a'))
    assert 'slot.free' in {e['kind'] for e in sent}


def test_a_tick_with_nothing_to_start_sends_no_event(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick)
    tick.run()
    assert inbox.read(tick.state('a'))[0] == []


def test_a_project_s_held_lock_does_not_keep_another_project_from_starting_a_card(tmp_path):
    tick = Tick(tmp_path)
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'card', 'number': 1, 'project': 'b'})
    held, free = threading.Event(), threading.Event()

    def holder():                                          # another process is in the middle of a handler of project a
        with inbox.hold(tick.state('a'), 'project:a'):
            held.set()
            free.wait(20)
    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    began = time.monotonic()
    try:
        found = tick.run(real_sweep=True)
        took = time.monotonic() - began
    finally:
        free.set()
        thread.join()
    assert ('card', 'b', 1) in found
    assert took < 5
    assert not tick.alarms


def test_the_event_of_one_project_never_starts_another_project_s_entry_while_its_lock_is_held(tmp_path):
    tick = Tick(tmp_path)
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'card', 'number': 1, 'project': 'b'})
    held, free = threading.Event(), threading.Event()

    def holder():
        with inbox.hold(tick.state('a'), 'project:a'):
            held.set()
            free.wait(20)
    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    try:
        found = tick.run(budget=1, real_sweep=True)           # one free slot: a's entry comes first in the queue
    finally:
        free.set()
        thread.join()
    assert found == [('card', 'b', 1)]
    pending = [e for e in inbox.read(tick.state('a'))[0] if not inbox.is_done(tick.state('a'), e['id'])]
    assert {e['kind'] for e in pending} >= {'queue.changed', 'slot.free'}        # a's events wait for its lock


def test_a_project_that_no_longer_acts_keeps_its_stored_entry_unstarted(tmp_path):
    tick = Tick(tmp_path)
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'card', 'number': 1, 'project': 'b'})
    store = queue_store.Store(queue_store.path_of(tick.controls_file))
    store.add('card', 'a', 1, {'number': 1, 'on_prs': [], 'title': 'T1'}, now=1.0)      # stored while a still acted
    tick.projects['a'] = dataclasses.replace(tick.projects['a'], delivery='preview')
    tick.machine.projects['a'] = tick.projects['a']
    assert tick.run(budget=1) == [('card', 'b', 1)]


def test_the_queue_events_stay_in_the_inbox_of_a_sweep_that_cannot_handle_them(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    state = tick.state('a')
    state.mkdir(parents=True)
    records = [run_events.queue_event(kind, 'a', 'g1') for kind in run_events.QUEUE_KINDS]
    for record in records:
        inbox.append(state, record)
    run_events.sweep([tick.projects['a']], lambda repo: state, lambda p: None, lambda text: None)
    assert not any(inbox.is_done(state, record['id']) for record in records)


@pytest.mark.parametrize('cards,fixes,expected', [('a', 'b', ('fix', 'b', 7)), ('b', 'a', ('fix', 'a', 7))])
def test_one_free_slot_goes_to_the_first_kind_across_the_projects(tmp_path, cards, fixes, expected):
    tick = Tick(tmp_path)
    queue(tick, {'kind': 'card', 'number': 1, 'project': cards})
    tick.fix_numbers[fixes] = [7]
    assert tick.run(budget=1) == [expected]          # whichever project's event is handled first, the pick is the machine's


def test_the_events_left_for_a_held_lock_are_handled_after_it_is_released(tmp_path):
    tick = Tick(tmp_path)
    queue(tick, {'kind': 'card', 'number': 1}, {'kind': 'card', 'number': 1, 'project': 'b'})
    held, free = threading.Event(), threading.Event()

    def holder():
        with inbox.hold(tick.state('a'), 'project:a'):
            held.set()
            free.wait(20)
    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    try:
        assert tick.run(budget=1, real_sweep=True) == [('card', 'b', 1)]
    finally:
        free.set()
        thread.join()
    state = tick.state('a')
    pending = [e for e in inbox.read(state)[0] if not inbox.is_done(state, e['id'])]
    assert {e['kind'] for e in pending} >= {'queue.changed', 'slot.free'}
    got = tick.run(budget=1, real_sweep=True)
    assert got == [('card', 'b', 1), ('card', 'a', 1)]
    assert all(inbox.is_done(state, e['id']) for e in inbox.read(state)[0])


@pytest.mark.parametrize('cards,fixes', [('a', 'b'), ('b', 'a')])
def test_one_free_slot_goes_to_the_first_kind_while_both_handlers_hold_their_locks(tmp_path, cards, fixes):
    tick = Tick(tmp_path)
    tick.machine = dataclasses.replace(tick.machine, event_workers=2)
    queue(tick, {'kind': 'card', 'number': 1, 'project': cards})
    tick.fix_numbers[fixes] = [7]
    both_hold = threading.Barrier(2, timeout=10)
    fill = queue_dispatch.Filler.fill

    def after_both_hold(self, skip=()):
        both_hold.wait()          # each handler holds its own project's lock before either one picks
        return fill(self, skip)
    with patch.object(queue_dispatch.Filler, 'fill', after_both_hold):
        assert tick.run(budget=1, real_sweep=True) == [('fix', fixes, 7)]


def test_a_project_another_process_locks_after_the_dispatch_began_is_left_out_of_the_pick(tmp_path):
    tick = Tick(tmp_path)
    tick.machine = dataclasses.replace(tick.machine, event_workers=1)     # a's handler runs first
    queue(tick, {'kind': 'card', 'number': 1})
    tick.fix_numbers['b'] = [7]
    fill = queue_dispatch.Filler.fill

    def after_another_process_locks_b(self, skip=()):
        with inbox.hold(tick.state('b'), 'project:b', wait=False):     # taken after the dispatch's first look, before the pick
            return fill(self, skip)
    with patch.object(queue_dispatch.Filler, 'fill', after_another_process_locks_b):
        found = tick.run(budget=1, real_sweep=True)
    assert ('fix', 'b', 7) not in found
    assert found == [('card', 'a', 1)]


def test_a_project_without_a_handler_in_the_dispatch_is_locked_for_the_length_of_its_start(tmp_path):
    state = tmp_path / 'b'
    holders = queue_dispatch.Holders(lambda name: inbox.hold(state, f'project:{name}', wait=False))
    with holders.protect('b') as owned:
        assert owned
        with inbox.hold(state, 'project:b', wait=False) as other:
            assert not other          # another process finds the lock held while the start runs
    with inbox.hold(state, 'project:b', wait=False) as after:
        assert after                  # and free again when it ends


def finishes(target, *args):
    """Runs `target` in a thread; (finished, result). The bound only ends a run that would wait for ever."""
    result = []
    thread = threading.Thread(target=lambda: result.append(target(*args)), daemon=True)
    thread.start()
    thread.join(10)
    return not thread.is_alive(), result


def test_a_project_another_process_holds_is_refused_at_once(tmp_path):
    state = tmp_path / 'b'
    holders = queue_dispatch.Holders(lambda name: inbox.hold(state, f'project:{name}', wait=False))

    def start():
        with holders.protect('b') as owned:
            return owned
    with inbox.hold(state, 'project:b'):
        finished, result = finishes(start)      # no handler of the dispatch is near it: nothing to wait for
    assert finished and result == [False]


def test_a_handler_that_found_its_project_locked_by_another_process_is_refused_without_waiting_for_that_lock(tmp_path):
    state = tmp_path / 'b'
    holders = queue_dispatch.Holders(lambda name: inbox.hold(state, f'project:{name}', wait=False))

    def handler_then_start():
        with holders.holding('b') as owned:
            assert not owned
        with holders.protect('b') as owned:
            return owned
    with inbox.hold(state, 'project:b'):
        finished, result = finishes(handler_then_start)
    assert finished and result == [False]


def test_a_handler_holding_its_lock_before_it_is_registered_still_counts_as_the_dispatch_own(tmp_path):
    state = tmp_path / 'b'
    locked, go, asked = threading.Event(), threading.Event(), threading.Event()

    def take(name):
        outer = inbox.hold(state, f'project:{name}', wait=False)

        class Slow:
            def __enter__(self):
                owned = outer.__enter__()
                locked.set()           # the lock is held; the handler is not registered yet
                go.wait(10)
                return owned

            def __exit__(self, *exc):
                return outer.__exit__(*exc)
        return Slow()
    holders = queue_dispatch.Holders(take)
    answers = []

    def handler():
        with holders.holding('b') as owned:
            asked.wait(10)              # idle behind the filler's guard while the other start runs
            assert owned

    def start():
        with holders.protect('b') as owned:
            answers.append(owned)
            asked.set()
    thread = threading.Thread(target=handler)
    thread.start()
    assert locked.wait(10)
    starter = threading.Thread(target=start)
    starter.start()
    starter.join(0.3)
    assert starter.is_alive() and not answers          # it waits for the handler to settle, not for any lock
    go.set()
    starter.join(10)
    thread.join(10)
    assert answers == [True]


def test_a_handler_stays_registered_until_the_start_it_guards_ends(tmp_path):
    state = tmp_path / 'b'
    holders = queue_dispatch.Holders(lambda name: inbox.hold(state, f'project:{name}', wait=False))
    registered, starting, left = threading.Event(), threading.Event(), threading.Event()

    def handler():
        with holders.holding('b'):
            registered.set()
            starting.wait(10)
        left.set()

    def start():
        with holders.protect('b') as owned:
            starting.set()
            left.wait(0.3)
            return owned, left.is_set()      # the handler's lock outlives the start
    thread = threading.Thread(target=handler)
    thread.start()
    assert registered.wait(10)
    assert finishes(start) == (True, [(True, False)])
    thread.join(10)
    assert left.is_set()


def test_a_handler_cannot_register_between_the_check_of_the_handlers_and_the_take_of_the_lock(tmp_path):
    state = tmp_path / 'b'
    taking, go, registered = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def take(name):
        outer = inbox.hold(state, f'project:{name}', wait=False)
        if calls:
            return outer          # the handler's own attempt
        calls.append(name)

        class Slow:
            def __enter__(self):
                taking.set()      # protect checked the handlers and is about to take the lock
                go.wait(10)
                return outer.__enter__()

            def __exit__(self, *exc):
                return outer.__exit__(*exc)
        return Slow()
    holders = queue_dispatch.Holders(take)
    answers = []

    def start():
        with holders.protect('b') as owned:
            answers.append(owned)

    def handler():
        with holders.holding('b'):
            registered.set()
    starter = threading.Thread(target=start)
    starter.start()
    assert taking.wait(10)
    late = threading.Thread(target=handler)
    late.start()
    assert not registered.wait(0.3)       # the handler cannot begin to register while the start decides about the lock
    go.set()
    starter.join(10)
    late.join(10)
    assert answers == [True]


def test_the_first_kind_is_picked_when_the_other_project_s_handler_arrives_in_the_window_of_the_start(tmp_path):
    tick = Tick(tmp_path)
    tick.machine = dataclasses.replace(tick.machine, event_workers=2)
    queue(tick, {'kind': 'card', 'number': 1, 'project': 'a'})
    tick.fix_numbers['b'] = [7]
    window, locked, attempted = threading.Event(), threading.Event(), threading.Event()
    stages = []                      # unreached stages; a timeout must fail the test, not pass around the race
    hold, holding = inbox.hold, queue_dispatch.Holders.holding

    def late_holding(self, project):
        if project == 'b':
            if not window.wait(10):          # b's handler tries its lock only once the start of b's pick has looked at the handlers
                stages.append('the start never reached the window')
            attempted.set()
        return holding(self, project)

    def watched_hold(state, key, wait=True):
        taken = hold(state, key, wait=wait)
        caller = sys._getframe(2).f_code.co_name      # frame 1 is the lambda `cli` hands to Holders
        if key != 'project:b' or caller not in ('protect', 'holding'):
            return taken

        class Watched:
            def __enter__(self):
                if caller == 'protect':
                    window.set()               # the start looked at the handlers and is about to take the lock
                    if not attempted.wait(10):
                        stages.append('the handler never started its attempt')
                    locked.wait(1)             # a handler that could register now takes it first; none can once the step is one
                owned = taken.__enter__()
                if caller == 'holding':
                    locked.set()
                return owned

            def __exit__(self, *exc):
                return taken.__exit__(*exc)
        return Watched()
    with patch.object(inbox, 'hold', watched_hold), patch.object(queue_dispatch.Holders, 'holding', late_holding):
        assert tick.run(budget=1, real_sweep=True) == [('fix', 'b', 7)]
    assert stages == []
    assert window.is_set() and attempted.is_set()      # the handler of b tried to register while the window was open


def stored(tick):
    """The startable entries of the queue store; the owner's intents (`card_intent`, `epic_intent`) share the store."""
    return [(e['id'], e['state']) for e in queue_store.Store(queue_store.path_of(tick.controls_file)).entries()
            if e['kind'] not in queue_intents.OWNED]


def test_a_real_pass_stores_the_ready_cards_of_the_controls_queue_as_entries_and_a_dry_run_does_not(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'card', 'number': 5})
    with patch.object(cli.planning, 'plan', tick.plan), patch.object(cli.planning, 'build_port', lambda project: SimpleNamespace()), \
            patch.object(cli.delivery, 'for_project', lambda *a: SimpleNamespace(busy=lambda: set())), \
            patch.object(cli, 'active_runs', lambda machine, project=None: 0), patch.object(cli, 'collect_pr_fixes', tick.collect_fixes), \
            patch.object(cli, 'controls_path_of_mode', lambda mode: tick.controls_file), patch.object(cli.kanban_run, 'sweep', lambda *a, **kw: {}), \
            patch.object(cli, 'doctor_pass', lambda *a: {'stop': False, 'problems': []}), patch.object(cli.modes, 'allowed', lambda *a: (0, '')), \
            patch.object(cli, 'state_dir_of', lambda repo: tick.state(Path(repo).name)), patch.object(cli.workers, 'reconcile'), \
            patch.object(cli, 'poll_cards'), patch.object(cli.reconcile, 'record'), patch.object(cli, 'REVIEW_DRAFTS', tmp_path / 'none.json'):
        cli.run_tick(tick.machine, lambda text: None, True, tmp_path / 'mode.json')
        assert stored(tick) == []
        cli.run_tick(tick.machine, lambda text: None, False, tmp_path / 'mode.json')
    assert stored(tick) == [('card:a:5', 'queued')]


def test_a_failed_collection_starts_no_fix_of_that_project_and_the_other_goes_on(tmp_path):
    tick = Tick(tmp_path)
    tick.fix_numbers, tick.unreadable = {'a': [7], 'b': [7]}, {'a'}
    assert tick.run() == [('fix', 'b', 7)]
    assert any('network down' in str(alarm) for alarm in tick.alarms)


def test_a_closed_pr_with_a_stored_open_item_is_not_fixed_on_a_later_tick(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue_store.Store(queue_store.path_of(tick.controls_file)).add('pr_fix', 'a', 7, now=1.0)
    tick.fix_numbers['a'] = []      # the search no longer returns it
    assert tick.run() == []
    assert stored(tick) == []


def github(comments):
    """The outside boundary of the PR collection: `gh` answers the login and the repository, and the GraphQL query the
    search and the pages of the PR."""
    def gh(*args, cwd=None):
        return 'acme/a' if args[0] == 'repo' else 'me'

    def query(repo, document, **variables):
        empty = {'nodes': [], 'pageInfo': {'hasNextPage': False, 'endCursor': None}}
        if 'search(' in document:
            return {'search': {**empty, 'nodes': [{'number': 7}]}}
        field = next(f for f in ('reviewThreads', 'comments', 'reviews') if f'{f}(' in document)
        page = {**empty, 'nodes': [{'databaseId': 1, 'url': 'u', 'author': {'login': 'colleague'}, 'body': 'please fix',
                                    'createdAt': '2026-01-01T00:00:00Z'}]} if field == 'comments' and comments else empty
        return {'repository': {'pullRequest': {field: page}}}
    return gh, query


def test_a_pr_that_needs_a_fix_stays_queued_and_unstarted_while_the_fix_job_is_off(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    tick.projects['a'] = dataclasses.replace(tick.projects['a'], delivery='pr')
    tick.machine = config.Machine({}, {}, None, tick.projects)
    tick.collect_fixes = cli.collect_pr_fixes      # the real collection of the PR items and of the fixes
    controls.update(tick.controls_file, jobs={'pr_fixes': False})
    gh, query = github(comments=True)
    with patch.object(cli.kanban_run, 'gh', gh), patch.object(cli.item_collection, 'gh_query', query):
        assert tick.run() == []
        assert stored(tick) == [('pr_fix:a:7', 'queued')]
        controls.update(tick.controls_file, jobs={'pr_fixes': True})
        assert tick.run() == [('fix', 'a', 7)]


def test_a_pass_with_unchanged_intents_sends_no_queue_changed_event(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1})
    sent = []
    real = cli.event_inbox.append
    with patch.object(cli.event_inbox, 'append', lambda state, event: (sent.append(event['kind']), real(state, event))[1]):
        tick.run(budget=0)
        first = sent.count('queue.changed')
        tick.run(budget=0)
    assert first == 1 and sent.count('queue.changed') == 1       # the second pass changed nothing: no new event


def test_a_card_a_reaction_queued_is_planned_and_starts_with_its_payload_when_the_source_lists_nothing_else(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick)
    enqueue = cli.queue_hooks(tick.controls_file)['enqueue']
    enqueue(tick.projects['a'], 'card', 5)
    enqueue(tick.projects['a'], 'card', 5)                 # a retried event adds it once
    assert [e['number'] for e in queue_intents.load(queue_intents.of_machine(tick.controls_file))] == [5]
    assert tick.run() == [('card', 'a', 5)]
    assert not tick.alarms
    assert tick.run() == [('card', 'a', 5)]                # its run exists now: nothing starts twice


def test_a_card_a_reaction_queued_waits_for_the_readiness_of_the_planner(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick)
    cli.queue_hooks(tick.controls_file)['enqueue'](tick.projects['a'], 'card', 5)
    tick.ready = {5: []}                                    # the planner finds it not ready (a dependency, a wait)
    assert tick.run() == []
    assert stored(tick) == []


def test_a_closed_card_only_the_store_holds_is_dropped_by_the_real_sweep_of_the_tick(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick)
    queue_store.Store(queue_store.path_of(tick.controls_file)).add('card', 'a', 9, {'origin': queue_store.REACTION}, now=1.0)
    tick.closed = {9}
    tick.run(budget=0, real_sweep=True)
    assert stored(tick) == []


def test_a_card_a_reaction_queued_starts_though_the_sources_leave_cards_out_and_an_owner_s_card_does_not(tmp_path):
    tick = Tick(tmp_path, {'a': {'sources': ['pr_fix']}}, names=('a',))
    queue(tick, {'kind': 'card', 'number': 1})
    cli.queue_hooks(tick.controls_file)['enqueue'](tick.projects['a'], 'card', 5)
    assert tick.run() == [('card', 'a', 5)]


def test_a_card_the_owner_queued_and_a_reaction_enqueues_is_the_reaction_s(tmp_path):
    tick = Tick(tmp_path, {'a': {'sources': ['pr_fix']}}, names=('a',))
    queue(tick, {'kind': 'card', 'number': 5})
    cli.queue_hooks(tick.controls_file)['enqueue'](tick.projects['a'], 'card', 5)
    assert len(queue_intents.load(queue_intents.of_machine(tick.controls_file))) == 1
    assert tick.run() == [('card', 'a', 5)]


def test_a_reaction_card_the_store_holds_takes_the_payload_of_the_source_and_starts(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'card', 'number': 5})
    queue_store.Store(queue_store.path_of(tick.controls_file)).add('card', 'a', 5, {'origin': queue_store.REACTION}, now=1.0)
    assert tick.run() == [('card', 'a', 5)]
    assert not tick.alarms


def test_a_reaction_card_the_store_holds_waits_for_the_readiness_the_planner_reads(tmp_path):
    tick = Tick(tmp_path, names=('a',))
    queue(tick, {'kind': 'card', 'number': 5})
    queue_store.Store(queue_store.path_of(tick.controls_file)).add('card', 'a', 5, {'origin': queue_store.REACTION}, now=1.0)
    tick.ready = {5: []}
    assert tick.run() == []
    assert stored(tick) == []
