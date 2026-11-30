"""A card run whose handoff requests actions: performed after the reviewer's GO or the owner's yes (docs/items.md §8)."""
import dataclasses
import unittest
from unittest import mock

import test_item_gates as base
from agent_harness.core import actions, kanban_run
from agent_harness.core.items import Store

DECISION = base.DECISION
TASK = {'name': 'tracker_task', 'params': {'title': 'Ask the architect', 'body': 'Please look.'}}


class FakeTracker:
    def __init__(self):
        self.created = []

    def create(self, title, body):
        self.created.append((title, body))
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

    def mode(self, mode):
        self.project = dataclasses.replace(self.project, actions={**self.project.actions, 'tracker_task': mode})
        self.remote = FakeTracker()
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
             'metadata': {'items': [{'id': DECISION, 'status': 'action', 'actions': []}], 'actions': [{'item': DECISION, **TASK}]}},
            {'profile': 'reviewer', 'outcome': 'completed', 'metadata': {'items': [{'id': DECISION, 'confirmed': True}]}}])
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


if __name__ == '__main__':
    unittest.main()
