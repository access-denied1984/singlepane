from types import SimpleNamespace

import pytest

from tests.engine.test_daemon import machine, REPOSITORY
from vataga.engine.journal import Journal
from vataga.engine.refs import Ref


class FakeFleet:
    def __init__(self, placement=None, remote=False, discovery=True, notify=True, root=None):
        self.placement, self.remote, self.discovery, self.notify, self.root = placement, remote, discovery, notify, root
        self.sent, self.calls = [], []

    def place(self, daemon, reference, begun):
        self.calls.append(('place', reference, begun))
        return self.placement

    def send(self, daemon, reference, placement): self.sent.append((reference, placement))
    def here(self, reference): return not self.remote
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
    fleet = FakeFleet(Elsewhere('beta'))
    found = machine.daemon(fleet=fleet)
    machine.tracker.add(1)
    found.tick()
    assert fleet.sent == [('demo#1', Elsewhere('beta'))]
    assert not found.busy and 'demo#1' not in found.woken and machine.calls == []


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


def test_scrub_waits_for_a_local_reference(machine):
    fleet = FakeFleet(remote=True)
    found = machine.daemon(fleet=fleet)
    ref = Ref(REPOSITORY, 'task', '1', '')
    found.add(ref, 'test')
    machine.agent.pending = ['left-over']
    found.scrub_leftovers()
    assert machine.agent.scrubs == []
    fleet.remote = False
    found.scrub_leftovers()
    assert machine.agent.scrubs == [('left-over', None)]
