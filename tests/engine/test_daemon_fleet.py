from types import SimpleNamespace

import pytest

from tests.engine.test_daemon import machine, REPOSITORY
from vataga.engine.journal import Journal
from vataga.engine.refs import Ref


class FakeFleet:
    def __init__(self, placement=None, remote=False, discovery=True, notify=True, root=None):
        self.placement, self.remote, self.discovery, self.notify, self.root = placement, remote, discovery, notify, root
        self.sent, self.calls, self.away = [], [], set()

    def place(self, daemon, reference, begun):
        self.calls.append(('place', reference, begun))
        return self.placement

    def send(self, daemon, reference, placement): self.sent.append((reference, placement))
    def here(self, reference): return not self.remote and reference not in self.away
    def discovers(self, repository): return self.discovery
    def root_of(self, reference): return self.root
    def notifies(self): return self.notify
    def tick(self, daemon): self.calls.append(('tick',))
    def start(self, daemon): self.calls.append(('start',))
    def stop(self): self.calls.append(('stop',))


def test_solo_is_default(machine):
    from vataga.engine.fleet.solo import Solo
    assert isinstance(machine.daemon().fleet, Solo)


def test_elsewhere_sends_and_takes_no_slot(machine):
    from vataga.engine.fleet.ports import Elsewhere, Here
    fleet = FakeFleet(Here())
    found = machine.daemon(fleet=fleet)
    machine.tracker.add(1)
    found.tick()
    assert machine.calls == [1] and found.free_slots() == 0
    fleet.placement = Elsewhere('beta')
    fleet.away.add('demo#2')
    machine.tracker.add(2)
    found.polled_at.clear()
    found.next_poll = 0
    found.tick()
    assert fleet.sent == [('demo#2', Elsewhere('beta'))]
    assert 'demo#2' not in found.busy and 'demo#2' not in found.woken and machine.calls == [1]


def test_hold_keeps_task_woken_and_logs_once(machine):
    from vataga.engine.fleet.ports import Hold
    fleet = FakeFleet(Hold('offline'))
    found = machine.daemon(fleet=fleet)
    logs = []
    found.log = logs.append
    machine.tracker.add(1)
    found.tick()
    found.tick()
    assert 'demo#1' in found.woken and machine.calls == []
    assert logs.count('demo#1: wait offline') == 1
    fleet.placement = Hold('busy')
    found.tick()
    assert logs.count('demo#1: wait busy') == 1


def test_not_here_is_not_watched_or_flushed(machine, monkeypatch):
    fleet = FakeFleet(remote=True)
    found = machine.daemon(fleet=fleet)
    ref = Ref(REPOSITORY, 'task', '1', '')
    found.add(ref, 'test')
    monkeypatch.setattr(found, 'handles_in', lambda *a: pytest.fail('remote watched'))
    monkeypatch.setattr('vataga.engine.daemon.chat.pending', lambda *a: pytest.fail('remote flushed'))
    found.watch_agents()
    found.flush_chat(ref)


def test_no_discovery_when_fleet_says_so(machine, monkeypatch):
    fleet = FakeFleet(discovery=False)
    found = machine.daemon(fleet=fleet)
    monkeypatch.setattr(found, 'discover', lambda *a: pytest.fail('discovery called'))
    called = []
    monkeypatch.setattr(found, 'read_known', lambda *a: called.append(a))
    found.poll_repository(REPOSITORY, found.engine(REPOSITORY))
    assert len(called) == 1


def test_hook_respects_discovery_permission_and_wakes_known_task(machine, monkeypatch):
    found = machine.daemon(fleet=FakeFleet(discovery=False))
    ref = Ref(REPOSITORY, 'task', '1', '')
    found.add(ref, 'test')
    found.woken.clear()
    monkeypatch.setattr(found, 'discover', lambda *a: pytest.fail('discovery called'))
    found.handle_hook('issue_comment', 'delivery', {
        'repository': {'full_name': 'acme/demo'}, 'issue': {'number': 1},
    })
    assert ref.text() in found.woken


def test_scrub_retries_after_corrupt_unknown_journal(machine):
    found = machine.daemon()
    found.add(Ref(REPOSITORY, 'task', '1', ''), 'test')
    journal = Journal('owner/app', '2', machine.state)
    journal.path.parent.mkdir(parents=True)
    journal.path.write_text('corrupt\n')
    machine.agent.pending = ['protected', 'left-over']

    found.scrub_leftovers()
    assert machine.agent.scrubs == []
    assert not found.leftovers_done

    journal.path.unlink()
    journal.append({'started': 'worker', 'handle': 'protected', 'source': 'engine'})
    found.scrub_leftovers()
    assert machine.agent.scrubs == [('left-over', None)]


def test_read_only_journal_for_remote(machine, tmp_path, monkeypatch):
    from vataga.engine.fleet.ports import Elsewhere
    from vataga.engine.journal import ReplicaWrite
    fleet = FakeFleet(Elsewhere('beta'), remote=True, root=tmp_path / 'replica')
    found = machine.daemon(fleet=fleet)
    ref = Ref(REPOSITORY, 'task', '1', '')
    journal = found.journal(found.engine(REPOSITORY), ref)
    with pytest.raises(ReplicaWrite):
        journal.append({'step': 'worker'})
    monkeypatch.setattr(found, 'fail', lambda *a: pytest.fail('fail called for remote task'))
    monkeypatch.setattr(found, 'failed', lambda *a: pytest.fail('failed called for remote task'))
    machine.tracker.add(1)
    found.tick()
    assert fleet.sent and not journal.path.exists()


def test_runner_has_no_notifier(machine, monkeypatch):
    fleet = FakeFleet(notify=False)
    found = machine.daemon(fleet=fleet)
    monkeypatch.setattr('vataga.engine.daemon.notify.ready', lambda *a: pytest.fail('notifier accessed'))
    found.connect_notifier()
    found.notify_owner()


def test_fleet_tick_before_dispatch(machine):
    from vataga.engine.fleet.ports import Hold
    fleet = FakeFleet(Hold('wait'))
    found = machine.daemon(fleet=fleet)
    machine.tracker.add(1)
    found.tick()
    assert fleet.calls[0] == ('tick',)
    assert fleet.calls[1] == ('place', 'demo#1', False)


def test_remote_agent_is_not_woken_after_placement_changes(machine):
    fleet = FakeFleet()
    found = machine.daemon(fleet=fleet)
    ref = Ref(REPOSITORY, 'task', '1', '')
    found.add(ref, 'test')
    found.woken.clear()
    found.flying[ref.text()] = 1
    fleet.remote = True
    found.watch_agents()
    assert ref.text() not in found.woken


def test_scrub_remote_reference_preserves_its_local_unfinished_handle(machine):
    fleet = FakeFleet(remote=True)
    found = machine.daemon(fleet=fleet)
    ref = Ref(REPOSITORY, 'task', '1', '')
    found.add(ref, 'test')
    machine.journal(1).append({'started': 'worker', 'handle': 'protected', 'source': 'engine'})
    machine.agent.pending = ['protected', 'left-over']
    found.scrub_leftovers()
    assert machine.agent.scrubs == [('left-over', None)]


def test_scrub_cleans_leftovers_with_mixed_placement(machine, tmp_path):
    fleet = FakeFleet()
    fleet.here = lambda reference: reference != 'demo#2'
    fleet.root_of = lambda reference: tmp_path / 'replica' if reference == 'demo#2' else None
    found = machine.daemon(fleet=fleet)
    for number in ('1', '2'):
        found.add(Ref(REPOSITORY, 'task', number, ''), 'test')
    machine.journal(2).append({'started': 'worker', 'handle': 'remote-run', 'source': 'engine'})
    machine.agent.pending = ['remote-run', 'left-over']

    found.scrub_leftovers()
    assert machine.agent.scrubs == [('left-over', None)]
    assert not (tmp_path / 'replica').exists()


def test_scrub_preserves_unknown_local_journal_without_discovery(machine):
    from vataga.engine.agent import FINISHED
    fleet = FakeFleet(discovery=False)
    found = machine.daemon(fleet=fleet)
    machine.tracker.add(1)
    found.add(Ref(REPOSITORY, 'task', '1', ''), 'test')
    machine.journal(2).append({'started': 'worker', 'handle': 'finished-run', 'source': 'engine'})
    machine.agent.state['finished-run'] = FINISHED
    machine.agent.pending = ['finished-run', 'left-over']

    found.poll_repository(REPOSITORY, found.engine(REPOSITORY))
    assert 'demo#2' not in found.known
    found.scrub_leftovers()
    assert machine.agent.scrubs == [('left-over', None)]


def test_orphan_scan_waits_until_remote_task_is_local(machine):
    fleet = FakeFleet(remote=True)
    found = machine.daemon(fleet=fleet)
    found.orphaned = True
    ref = Ref(REPOSITORY, 'task', '1', '')
    found.add(ref, 'test')
    machine.journal(1).append({'started': 'worker', 'handle': 'old', 'source': 'engine'})
    found.stop_orphans()
    assert not any('stopping' in entry for entry in machine.journal(1).read())
    fleet.remote = False
    found.stop_orphans()
    assert any(entry.get('reason') == 'daemon gone' and entry.get('stopping')
               for entry in machine.journal(1).read())


def test_serve_starts_and_stops_fleet_around_loop(machine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    fleet = FakeFleet()
    found = machine.daemon(fleet=fleet, pool=ThreadPoolExecutor())
    stop = Event()
    monkeypatch.setattr('vataga.engine.daemon.api.Server', lambda *a, **kw: SimpleNamespace(start=lambda: None, stop=lambda: None))
    monkeypatch.setattr(found, 'reconcile_funnel', lambda: None)
    def tick():
        fleet.calls.append(('loop',))
        stop.set()
        found.kick.set()
    monkeypatch.setattr(found, 'tick', tick)
    found.serve(stop)
    assert fleet.calls == [('start',), ('loop',), ('stop',)]


def test_no_free_slot_leaves_blocked_task_untouched_under_solo(machine, monkeypatch):
    found = machine.daemon()
    found.log = (logs := []).append
    machine.tracker.add(1)
    found.tick()
    machine.tracker.add(2)
    found.polled_at.clear()
    found.next_poll = 0
    found.poll()
    assert found.free_slots() == 0 and 'demo#2' in found.known
    found.woken['demo#2'] = 'test'
    monkeypatch.setattr(found, 'passed_over', lambda known: pytest.fail('passed_over called'))
    monkeypatch.setattr(found, 'blocked', lambda known: pytest.fail('blocked called'))
    read = []
    monkeypatch.setattr(found, 'journal', lambda engine, ref: read.append(ref) or SimpleNamespace(read=lambda: []))
    found.dispatch()
    assert 'demo#2' in found.woken and not [r for r in read if str(r) == 'demo#2']
    assert not [line for line in logs if 'wait' in line and 'demo#2' in line]


def test_held_queue_never_places_or_sends(machine, monkeypatch):
    from vataga.engine.fleet.ports import Elsewhere
    fleet = FakeFleet(Elsewhere('beta'))
    found = machine.daemon(fleet=fleet)
    machine.tracker.add(1)
    monkeypatch.setattr(found, 'may_start', lambda: False)
    found.tick()
    assert 'demo#1' in found.woken
    assert fleet.sent == [] and not [c for c in fleet.calls if c[0] == 'place']
