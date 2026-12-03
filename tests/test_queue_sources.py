"""Queue sources: detections that add typed entries to the work queue; they never choose what starts."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from singlepane import cli
from singlepane.core import controls, items, queue_sources, queue_store

OPEN = dict(id='comment:1', subject='pr:7', source='conversation', ref='url', thread=None, author='owner',
            text='fix', created_at='now')


def queue_of(tmp_path):
    return queue_store.Store(tmp_path / 'queue.json')


def project(tmp_path, name='a'):
    return SimpleNamespace(repo=tmp_path / name, name=name, key=name.upper(), delivery='pr')


def collecting(*records):
    def collect(project, store):
        for subject, found in records:
            store.collect(subject, found)
        return [int(subject.split(':')[1]) for subject, _ in records]
    return collect


def feed_fixes(tmp_path, collect, projects, only=None):
    machine = SimpleNamespace(projects={p.name: p for p in projects})
    with patch.object(cli, 'pr_projects', return_value=projects), \
         patch.object(cli.delivery, 'acts', return_value=False), \
         patch.object(cli, 'state_dir_of', side_effect=lambda repo: repo), \
         patch.object(cli, 'collect_project_items', side_effect=collect):
        return cli.feed_pr_fixes(machine, tmp_path / 'mode.json', project=only)


class PrFixSource:
    def test_a_pr_needing_a_fix_yields_one_pr_fix_entry_and_a_second_detection_adds_none(self, tmp_path):
        a = project(tmp_path)
        collect = collecting(('pr:7', [OPEN]))
        first = feed_fixes(tmp_path, collect, [a])
        second = feed_fixes(tmp_path, collect, [a])
        assert [e['id'] for e in first] == ['pr_fix:a:7']
        assert second == []
        entries = queue_of(tmp_path).entries()
        assert [(e['kind'], e['project'], e['ref'], e['state']) for e in entries] == [('pr_fix', 'a', 7, 'queued')]

    def test_a_pr_without_an_open_item_yields_nothing(self, tmp_path):
        a = project(tmp_path)
        assert feed_fixes(tmp_path, collecting(('pr:7', [])), [a]) == []
        assert queue_of(tmp_path).entries() == []

    def test_a_pr_with_a_live_fix_run_yields_nothing(self, tmp_path):
        a = project(tmp_path)
        (a.repo / 'kanban').mkdir(parents=True)
        (a.repo / 'kanban' / 'fix.json').write_text(json.dumps(
            {'id': 'fix', 'kind': 'fix', 'pr_number': 7, 'phase': 'RUNNING'}))
        assert feed_fixes(tmp_path, collecting(('pr:7', [OPEN])), [a]) == []

    def test_a_project_with_the_fix_job_off_is_still_detected(self, tmp_path):
        a = project(tmp_path)
        controls.update(tmp_path / 'controls.json', project='a', jobs={'pr_fixes': False})
        assert [e['id'] for e in feed_fixes(tmp_path, collecting(('pr:7', [OPEN])), [a])] == ['pr_fix:a:7']

    def test_only_the_named_project_is_detected(self, tmp_path):
        a, b = project(tmp_path, 'a'), project(tmp_path, 'b')
        feed_fixes(tmp_path, collecting(('pr:7', [OPEN])), [a, b], only='b')
        assert [e['id'] for e in queue_of(tmp_path).entries()] == ['pr_fix:b:7']

    def test_a_project_that_cannot_be_read_is_reported_and_the_others_go_on(self, tmp_path):
        a, b = project(tmp_path, 'a'), project(tmp_path, 'b')
        good = collecting(('pr:7', [OPEN]))

        def collect(project, store):
            if project.name == 'a':
                raise cli.item_collection.ReadError('network down')
            return good(project, store)
        with patch.object(cli.alarms, 'report') as report:
            added = feed_fixes(tmp_path, collect, [a, b])
        assert [e['id'] for e in added] == ['pr_fix:b:7']
        assert 'a' in report.call_args.args[0]


class ControlsSource:
    def test_a_queued_card_and_epic_become_entries_once(self, tmp_path):
        controls_file = tmp_path / 'controls.json'
        controls.update(controls_file, queue=[{'kind': 'card', 'project': 'a', 'number': 5},
                                              {'kind': 'epic', 'project': 'b', 'name': 'Big epic'}])
        for _ in range(2):
            cli.feed_controls_queue(tmp_path / 'mode.json')
        entries = queue_of(tmp_path).entries()
        assert [(e['id'], e['kind'], e['project'], e['ref']) for e in entries] == [
            ('card:a:5', 'card', 'a', 5), ('epic:b:Big epic', 'epic', 'b', 'Big epic')]

    def test_an_empty_queue_adds_nothing(self, tmp_path):
        cli.feed_controls_queue(tmp_path / 'mode.json')
        assert queue_of(tmp_path).entries() == []


class FeedInterface:
    def test_feed_adds_the_detections_of_every_source_with_dedupe_by_entry_id(self, tmp_path):
        store = queue_of(tmp_path)
        one = SimpleNamespace(detect=lambda: [queue_sources.Detection('card', 'p', 1)])
        two = SimpleNamespace(detect=lambda: [queue_sources.Detection('card', 'p', 1),
                                              queue_sources.Detection('pr_fix', 'p', 2, {'k': 'v'})])
        added = queue_sources.feed(store, [one, two], now=5.0)
        assert [e['id'] for e in added] == ['card:p:1', 'pr_fix:p:2']
        assert store.entries()[1]['payload'] == {'k': 'v'}
        assert queue_sources.feed(store, [one, two], now=6.0) == []


class StartPrFixes:
    def run(self, tmp_path, a, budget=1, detected=None):
        detected = {'a': [7, 8]} if detected is None else detected
        machine = SimpleNamespace(projects={a.name: a})
        with patch.object(cli, 'pr_projects', return_value=[a]), \
             patch.object(cli.delivery, 'acts', return_value=False), \
             patch.object(cli, 'state_dir_of', side_effect=lambda repo: repo), \
             patch.object(cli, 'collect_project_items') as collect, \
             patch.object(cli, 'pick_pair', return_value=('w', 'r')), \
             patch.object(cli, 'tracker_for', return_value=None), \
             patch.object(cli.kanban_run, 'fix_pr', return_value={'items': ['comment:1']}) as fix, \
             patch.object(cli.modes, 'started'):
            started = cli.start_pr_fixes(machine, budget, lambda _: None, tmp_path / 'mode.json', detected=detected)
        return started, collect, fix

    def test_it_starts_nothing_by_itself_and_does_not_detect(self, tmp_path):
        a = project(tmp_path)
        items.Store(a.repo).collect('pr:7', [OPEN])      # an open item, but no queue entry
        started, collect, fix = self.run(tmp_path, a)
        assert started == 0
        collect.assert_not_called()
        fix.assert_not_called()

    def test_it_starts_a_queued_pr_fix_entry(self, tmp_path):
        a = project(tmp_path)
        items.Store(a.repo).collect('pr:7', [OPEN])
        queue_of(tmp_path).add('pr_fix', 'a', 7, now=1.0)
        started, collect, fix = self.run(tmp_path, a)
        assert started == 1
        assert fix.call_args.args[1] == 7
        collect.assert_not_called()

    def test_it_does_not_start_an_entry_of_another_project_or_kind(self, tmp_path):
        a = project(tmp_path)
        items.Store(a.repo).collect('pr:7', [OPEN])
        queue_of(tmp_path).add('pr_fix', 'other', 7, now=1.0)
        queue_of(tmp_path).add('card', 'a', 7, now=1.0)
        assert self.run(tmp_path, a)[0] == 0

    def test_it_does_not_start_a_pr_whose_items_are_resolved(self, tmp_path):
        a = project(tmp_path)
        queue_of(tmp_path).add('pr_fix', 'a', 7, now=1.0)
        assert self.run(tmp_path, a)[0] == 0

    def test_the_budget_limits_the_starts(self, tmp_path):
        a = project(tmp_path)
        for number in (7, 8):
            items.Store(a.repo).collect(f'pr:{number}', [dict(OPEN, subject=f'pr:{number}')])
            queue_of(tmp_path).add('pr_fix', 'a', number, now=1.0)
        assert self.run(tmp_path, a, budget=1)[0] == 1

    def test_it_does_not_start_a_pr_the_source_no_longer_finds(self, tmp_path):
        a = project(tmp_path)
        items.Store(a.repo).collect('pr:7', [OPEN])      # stored item still open, the PR was closed or merged since
        queue_of(tmp_path).add('pr_fix', 'a', 7, now=1.0)
        started, _, fix = self.run(tmp_path, a, detected={'a': []})
        assert started == 0
        fix.assert_not_called()

    def test_it_starts_nothing_of_a_project_whose_detection_failed(self, tmp_path):
        a = project(tmp_path)
        items.Store(a.repo).collect('pr:7', [OPEN])
        queue_of(tmp_path).add('pr_fix', 'a', 7, now=1.0)
        started, _, fix = self.run(tmp_path, a, detected={})
        assert started == 0
        fix.assert_not_called()


class SeenOfFeed:
    def test_feed_reports_the_numbers_detected_per_project_and_none_for_a_failed_one(self, tmp_path):
        a, b = project(tmp_path, 'a'), project(tmp_path, 'b')
        good = collecting(('pr:7', [OPEN]))

        def collect(project, store):
            if project.name == 'a':
                raise cli.item_collection.ReadError('network down')
            return good(project, store)
        seen = {}
        machine = SimpleNamespace(projects={'a': a, 'b': b})
        with patch.object(cli, 'pr_projects', return_value=[a, b]), patch.object(cli.delivery, 'acts', return_value=False), \
             patch.object(cli, 'state_dir_of', side_effect=lambda repo: repo), \
             patch.object(cli, 'collect_project_items', side_effect=collect), patch.object(cli.alarms, 'report'):
            cli.feed_pr_fixes(machine, tmp_path / 'mode.json', seen=seen)
        assert seen == {'b': [7]}


def tick(tmp_path, projects, dry_run=False, collect=None):
    from singlepane.settings import config
    machine = config.Machine({}, {}, None, projects)
    with patch.object(cli, 'REVIEW_DRAFTS', tmp_path / 'none.json'), patch.object(cli.workers, 'reconcile'), \
         patch.object(cli, 'poll_cards'), patch.object(cli.kanban_run, 'sweep', return_value={}), \
         patch.object(cli, 'active_runs', return_value=0), patch.object(cli, 'state_dir_of', side_effect=lambda repo: __import__('pathlib').Path(repo)), \
         patch.object(cli, 'doctor_pass', return_value={'stop': False, 'problems': []}), \
         patch.object(cli.modes, 'allowed', return_value=(2, '')), patch.object(cli.modes, 'started'), \
         patch.object(cli, 'pr_projects', return_value=list(projects.values())), \
         patch.object(cli.delivery, 'acts', return_value=False), \
         patch.object(cli, 'collect_project_items', side_effect=collect), \
         patch.object(cli, 'pick_pair', return_value=('w', 'r')), patch.object(cli, 'tracker_for', return_value=None), \
         patch.object(cli.planning, 'build_port', side_effect=cli.planning.PortError('none')), \
         patch.object(cli.alarms, 'report'), \
         patch.object(cli.kanban_run, 'fix_pr', return_value={'items': ['comment:1']}) as fix:
        cli.run_tick(machine, lambda _: None, dry_run, tmp_path / 'mode.json', config_path=tmp_path / 'machine.toml')
    return fix


class Tick:
    def projects(self, tmp_path):
        return {n: SimpleNamespace(name=n, repo=str(tmp_path / n), key=n.upper(), tracker='acme', delivery='pr',
                                   skip_labels=[], items={'include_bots': False, 'resolved_closes': False}) for n in ('a', 'b')}

    def test_a_real_pass_adds_the_controls_queue_to_the_entries_and_a_dry_run_does_not(self, tmp_path):
        projects = self.projects(tmp_path)
        controls.update(tmp_path / 'controls.json', queue=[{'kind': 'card', 'project': 'a', 'number': 5}])
        tick(tmp_path, projects, dry_run=True, collect=collecting())
        assert queue_of(tmp_path).entries() == []
        tick(tmp_path, projects, collect=collecting())
        assert [e['id'] for e in queue_of(tmp_path).entries()] == ['card:a:5']

    def test_a_failed_collection_starts_no_fix_of_that_project_and_the_other_goes_on(self, tmp_path):
        projects = self.projects(tmp_path)
        for name in projects:
            items.Store(tmp_path / name).collect('pr:7', [OPEN])
            queue_of(tmp_path).add('pr_fix', name, 7, now=1.0)

        def collect(project, store):
            if project.name == 'a':
                raise cli.item_collection.ReadError('network down')
            return [7]
        fix = tick(tmp_path, projects, collect=collect)
        assert [call.args[0].name for call in fix.call_args_list] == ['b']

    def test_a_closed_pr_with_a_stored_open_item_is_not_fixed_on_a_later_tick(self, tmp_path):
        projects = self.projects(tmp_path)
        items.Store(tmp_path / 'a').collect('pr:7', [OPEN])
        queue_of(tmp_path).add('pr_fix', 'a', 7, now=1.0)
        fix = tick(tmp_path, projects, collect=lambda project, store: [])     # the search no longer returns it
        fix.assert_not_called()


for _cls in (PrFixSource, ControlsSource, FeedInterface, StartPrFixes, SeenOfFeed, Tick):
    globals()[f'Test{_cls.__name__}'] = _cls
