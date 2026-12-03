"""A card run whose handoff requests actions: performed after the reviewer's GO or the owner's yes (docs/items.md §8)."""
import dataclasses
import unittest
from unittest import mock

import test_item_gates as base
from singlepane.core import actions, kanban_run
from singlepane.core.items import Store
from singlepane.ports.tracker import TrackerError

DECISION = base.DECISION
TASK = {'name': 'tracker_task', 'params': {'title': 'Ask the architect', 'body': 'Please look.'}}


class FakeTracker:
    def __init__(self, fail=0):
        self.created, self.fail = [], fail

    def create(self, title, body):
        self.created.append((title, body))
        if self.fail:
            self.fail -= 1
            raise TrackerError('tracker down')
        return 41

    def find_action(self, kind, key, card=None):
        return None


class ActionGates(unittest.TestCase):
    calls, board_set, work, open_pr, deliver = (base.Gates.calls, base.Gates.board_set, base.Gates.work,
                                                base.Gates.open_pr, base.Gates.deliver)
    post, feedback, start_fix, deliver_fix = base.Gates.post, base.Gates.feedback, base.Gates.start_fix, base.Gates.deliver_fix
    setUp, started, decision, item, handed, sweep = (base.Gates.setUp, base.Gates.started, base.Gates.decision,
                                                     base.Gates.item, base.Gates.handed, base.Gates.sweep)
    last_create, body = base.Gates.last_create, base.Gates.body
    fix_with, assess = base.Gates.fix_with, base.Gates.assess

    def mode(self, mode, fail=0, returns=None, retries=None):
        items = {**self.project.items}
        for key, value in (('max_item_returns', returns), ('max_action_retries', retries)):
            if value is not None:
                items[key] = value
        self.project = dataclasses.replace(self.project, items=items,
                                           actions={**self.project.actions, 'tracker_task': mode})
        self.remote = FakeTracker(fail)
        patcher = mock.patch.object(actions, 'tracker_client', lambda project: self.remote)
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, **more):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'action', 'actions': [TASK]}],
                    [{'id': DECISION, 'confirmed': True, 'why': 'the request is right'}], **more)
        return s

    def test_an_auto_action_is_performed_after_the_go_and_closes_the_item_with_the_created_id(self):
        self.mode('auto')
        self.request()
        self.assertEqual(self.deliver(), 'PR_OPEN')
        item = self.item()
        self.assertEqual((item['status'], item['by']), ('done', 'action:tracker_task'))
        self.assertIn('41', item['evidence'])
        self.assertEqual(len(self.remote.created), 1)
        self.assertIn('<!-- harness:', self.remote.created[0][1])

    def test_the_request_may_also_come_in_the_handoff_metadata_actions(self):
        self.mode('auto')
        s = self.started()
        self.decision()
        self.board_set(s['tasks'][-1], 'done', runs=[
            {'profile': 'worker', 'outcome': 'review_requested', 'summary': 'x',
             'metadata': {'items': [{'id': DECISION, 'status': 'action', 'actions': []}],
                          'actions': [{'item': DECISION, **TASK}], 'pr_text': base.PR_TEXT}},
            {'profile': 'reviewer', 'outcome': 'completed',
             'metadata': {'verdict': 'go', 'items': [{'id': DECISION, 'confirmed': True}]}}])
        self.assertEqual(self.deliver(), 'PR_OPEN')
        self.assertEqual(self.item()['status'], 'done')

    def test_an_ask_action_waits_for_the_owner_and_is_performed_after_yes(self):
        self.mode('ask')
        self.request()
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        self.assertEqual(self.remote.created, [])
        item = self.item()
        self.assertEqual([(q['kind'], q['action_index']) for q in item['waiting']], [('action', 0)])
        Store(self.state_dir).answer('run:nt-7', DECISION, None, 'yes')
        self.sweep()
        self.assertEqual(len(self.remote.created), 1)
        self.assertEqual(self.item()['status'], 'done')
        self.sweep()
        self.assertEqual(len(self.remote.created), 1)

    def test_an_off_action_is_skipped_and_the_item_closes_not_doing(self):
        self.mode('off')
        self.request()
        self.assertEqual(self.deliver(), 'PR_OPEN')
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.item()['status'], 'not_doing')

    def test_a_request_the_reviewer_did_not_confirm_is_not_performed(self):
        self.mode('auto')
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'action', 'actions': [TASK]}], [])
        self.assertEqual(self.deliver(), 'ITEMS_OPEN')
        self.assertEqual(self.remote.created, [])
        self.assertEqual(self.item()['actions'], [])

    def test_an_unknown_action_becomes_a_question_for_the_owner(self):
        self.mode('auto')
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'action', 'actions': [{'name': 'ring_bell', 'params': {}}]}],
                    [{'id': DECISION, 'confirmed': True}])
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        item = self.item()
        self.assertEqual([q['kind'] for q in item['waiting']], ['owner_question'])
        self.assertIn('ring_bell', item['waiting'][0]['question'])
        self.assertEqual(self.remote.created, [])

    def test_the_action_status_without_actions_goes_back_to_the_worker(self):
        self.mode('auto')
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'action'}], [{'id': DECISION, 'confirmed': True}])
        self.assertEqual(self.deliver(), 'ITEMS_OPEN')
        self.assertIn('action without actions', self.body())

    # ---- a fix run: the assessment verdict `action`

    def acting(self, **more):
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'action', 'why': 'needs the architect', 'reply': None,
                        'actions': [TASK], **more})
        return s

    def test_a_fix_verdict_action_is_performed_before_the_publish_and_closes_the_item(self):
        self.mode('auto')
        s = self.acting()
        self.assertEqual(self.deliver_fix(s['id']), 'PUBLISHED')
        item = self.item('pr:9', 'comment:1')
        self.assertEqual((item['status'], item['by']), ('done', 'action:tracker_task'))
        self.assertIn('41', item['evidence'])
        self.assertEqual(len(self.remote.created), 1)

    def test_a_fix_verdict_action_in_ask_mode_holds_the_publish_until_yes(self):
        self.mode('ask')
        s = self.acting()
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_OWNER')
        self.assertEqual(self.remote.created, [])
        Store(self.state_dir).answer('pr:9', 'comment:1', None, 'yes')
        self.sweep()
        self.assertEqual(self.sweep(), {s['id']: 'PUBLISHED'})
        self.assertEqual(len(self.remote.created), 1)
        self.assertEqual(self.item('pr:9', 'comment:1')['status'], 'done')

    def test_a_fix_verdict_action_without_actions_goes_back(self):
        self.mode('auto')
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'action', 'why': 'w', 'reply': None, 'actions': []})
        self.assertEqual(self.deliver_fix(s['id']), 'ITEMS_OPEN')
        self.assertIn('action without actions', self.body())

    def test_pr_reply_off_posts_no_reply_and_the_item_still_closes_by_its_verdict(self):
        self.project = dataclasses.replace(self.project, actions={**self.project.actions, 'pr_reply': 'off'})
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'fixed_differently', 'why': 'w', 'reply': 'Done.'})
        self.assertEqual(self.deliver_fix(s['id']), 'PUBLISHED')
        self.assertEqual([c for c in self.posted if 'issues/9/comments' in c[1]], [])
        self.assertEqual(self.item('pr:9', 'comment:1')['status'], 'done')

    # ---- retries of a failed perform are passes of the actions, not returns to the worker

    def test_a_failed_perform_is_retried_on_the_next_passes_without_a_worker_task(self):
        self.mode('auto', fail=2, returns=1, retries=3)
        self.request()
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        self.assertEqual(len(kanban_run.load(self.state_dir, 'nt-7')['tasks']), 1)
        self.assertEqual((len(self.remote.created), self.item()['status']), (1, 'open'))
        self.assertEqual(self.sweep(), {})
        self.assertEqual(len(self.remote.created), 2)
        self.assertEqual(self.sweep(), {'nt-7': 'RUNNING'})
        self.assertEqual((len(self.remote.created), self.item()['status']), (3, 'done'))
        self.assertEqual(len(kanban_run.load(self.state_dir, 'nt-7')['tasks']), 1)
        self.sweep()
        self.assertEqual(len(self.remote.created), 3)

    def test_after_max_action_retries_the_owner_is_asked_not_the_worker(self):
        self.mode('auto', fail=99, returns=5, retries=2)
        self.request()
        self.deliver()
        self.sweep()
        self.sweep()
        self.assertEqual(len(self.remote.created), 2)
        kinds = [(q['kind'], bool(q['answer'])) for q in self.item()['waiting']]
        self.assertEqual(kinds, [('owner_question', False)])
        self.assertEqual(len(kanban_run.load(self.state_dir, 'nt-7')['tasks']), 1)
        self.assertEqual(kanban_run.load(self.state_dir, 'nt-7')['phase'], 'WAITING_OWNER')

    def test_an_unknown_action_beside_a_good_one_does_not_close_the_item(self):
        self.mode('auto')
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'action',
                                      'actions': [TASK, {'name': 'ring_bell', 'params': {}}]}],
                    [{'id': DECISION, 'confirmed': True}])
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        self.assertEqual(len(self.remote.created), 1)
        item = self.item()
        self.assertEqual(item['status'], 'open')
        self.assertEqual([q['kind'] for q in item['waiting']], ['owner_question'])

    # ---- pr_reply in ask mode: a reply of a fix run is published only after the owner's yes

    def reply_mode(self, mode):
        self.project = dataclasses.replace(self.project, actions={**self.project.actions, 'pr_reply': mode})
        self.gh = []

        def gh(*args, cwd=None):
            self.gh.append(args)
            return 'o/r' if args[0] == 'repo' else '{"html_url": "https://pr/9#reply"}'
        patcher = mock.patch.object(actions, 'gh', gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def replied(self):
        return [a for a in self.gh if a[0] == 'api']

    def reply_fix(self):
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'fixed_differently', 'why': 'w', 'reply': 'Done.'})
        return s

    def test_pr_reply_ask_publishes_the_reply_only_after_yes(self):
        self.reply_mode('ask')
        s = self.reply_fix()
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_OWNER')
        self.assertEqual([c for c in self.posted if 'issues/9/comments' in c[1]] + self.replied(), [])
        item = self.item('pr:9', 'comment:1')
        self.assertEqual([(q['kind'], q['answer']) for q in item['waiting']], [('action', None)])
        Store(self.state_dir).answer('pr:9', 'comment:1', None, 'yes')
        self.sweep()
        self.assertEqual(self.sweep(), {s['id']: 'PUBLISHED'})
        self.assertEqual(len(self.replied()), 1)
        self.assertEqual([c for c in self.posted if 'issues/9/comments' in c[1]], [])
        self.assertEqual(self.item('pr:9', 'comment:1')['status'], 'done')

    def test_pr_reply_ask_answered_no_publishes_no_reply_and_the_item_still_closes_by_its_verdict(self):
        self.reply_mode('ask')
        s = self.reply_fix()
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_OWNER')
        Store(self.state_dir).answer('pr:9', 'comment:1', None, 'no')
        self.sweep()
        self.assertEqual(self.sweep(), {s['id']: 'PUBLISHED'})
        self.assertEqual(self.replied() + [c for c in self.posted if 'issues/9/comments' in c[1]], [])
        self.assertEqual(self.item('pr:9', 'comment:1')['status'], 'done')

    def answered_yes_run(self):
        self.reply_mode('ask')
        s = self.reply_fix()
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_OWNER')
        Store(self.state_dir).answer('pr:9', 'comment:1', None, 'yes')
        return s

    def sweep_with(self, verdict):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.open_pr, post=self.post, gate=lambda *a, **kw: verdict,
                                latest_release=lambda project: 'master')

    def test_pr_reply_ask_is_not_published_while_the_publish_gate_waits_even_after_yes(self):
        s = self.answered_yes_run()
        self.sweep_with('wait')
        self.sweep_with('wait')
        self.assertEqual(self.replied(), [])
        self.assertEqual(self.sweep_with('go'), {s['id']: 'PUBLISHED'})
        self.assertEqual(len(self.replied()), 1)

    def test_pr_reply_ask_is_not_published_when_the_publish_gate_stops(self):
        s = self.answered_yes_run()
        self.sweep_with('stop')
        self.sweep_with('stop')
        self.assertEqual(self.replied(), [])
        self.assertNotEqual(kanban_run.load(self.state_dir, s['id'])['phase'], 'PUBLISHED')

    def test_an_item_edited_while_its_ask_action_waits_is_not_performed_by_the_old_yes(self):
        self.mode('ask')
        self.request()
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        self.decision(text='Owner decision: use Y instead')
        Store(self.state_dir).answer('run:nt-7', DECISION, None, 'yes')
        self.sweep()
        self.assertEqual(self.remote.created, [])

    def test_pr_reply_auto_still_posts_the_reply_at_the_publish(self):
        self.reply_mode('auto')
        s = self.reply_fix()
        self.assertEqual(self.deliver_fix(s['id']), 'PUBLISHED')
        self.assertEqual(len([c for c in self.posted if 'issues/9/comments' in c[1]]), 1)
        self.assertEqual(self.replied(), [])


if __name__ == '__main__':
    unittest.main()
