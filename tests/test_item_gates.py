"""The gates of docs/items.md §5 on a card run, a fix run, the merge offer and the replies of §7, on a real
repository with a fake board (the helpers of test_kanban_run)."""
import dataclasses
import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import test_kanban_run as base
from singlepane.core import item_collection, kanban_run
from singlepane.core.items import Store, MARKER

git, ID = base.git, base.ID
DECISION = 'decision:t_1:5'
PR_TEXT = '## What changed\n- X is cached now.\n\n## Checks\n- Tests passed.'


class Gates(unittest.TestCase):
    calls = base.KanbanRun.calls
    board_set = base.KanbanRun.board_set
    work = base.KanbanRun.work
    open_pr = base.KanbanRun.open_pr
    deliver = base.KanbanRun.deliver
    post = base.FixPr.post
    feedback = base.FixPr.feedback
    start_fix = base.FixPr.start_fix
    deliver_fix = base.FixPr.deliver_fix

    def setUp(self):
        base.KanbanRun.setUp(self)
        git(self.repo, "checkout", "-q", "-b", "feat/nt-7/x")
        (self.repo / "x.py").write_text("x = 5\n")
        git(self.repo, *ID, "commit", "-q", "-am", "feat(x): five [NT-7]")
        git(self.repo, "push", "-q", "origin", "feat/nt-7/x")
        git(self.repo, "checkout", "-q", "master")
        self.posted = []

    def started(self, number=7):
        s = kanban_run.start(self.project, number, self.state_dir, self.tracker, worker='worker', reviewer='reviewer')
        self.work(s)
        return s

    def decision(self, ident=DECISION, text='Owner decision: use X', run='nt-7'):
        subject = f'run:{run}'
        Store(self.state_dir).collect(subject, [dict(id=ident, subject=subject, source='decision', ref='board:t_1',
                                                     thread=None, author='owner', text=text, created_at='now')])

    def item(self, subject='run:nt-7', ident=DECISION):
        return next(i for i in Store(self.state_dir).read(subject)['items'] if i['id'] == ident)

    def handed(self, task, worker=(), reviewer=None, status='done'):
        runs = [{'profile': 'worker', 'outcome': 'review_requested', 'summary': 'did it',
                 'metadata': {'items': list(worker), 'pr_text': PR_TEXT}}]
        if reviewer is not None:
            runs.append({'profile': 'reviewer', 'outcome': 'completed', 'metadata': {'verdict': 'go', 'items': list(reviewer)}})
        self.board_set(task, status, runs=runs)

    def last_create(self):
        return [c for c in self.calls() if c[:2] == ['kanban', 'create']][-1]

    def body(self):
        call = self.last_create()
        return call[call.index('--body') + 1]

    def sweep(self):
        return kanban_run.sweep([self.project], lambda repo: self.state_dir, lambda project: self.tracker,
                                self.sent.append, open_pr=self.open_pr, post=self.post,
                                latest_release=lambda project: 'master')

    def owner_refusals(self):
        self.project = dataclasses.replace(self.project, items={**self.project.items, 'refusal_accepted_by': 'owner'})

    # ---- a card run: the handoff

    def test_a_handoff_without_an_entry_for_an_owner_decision_goes_back_to_the_worker(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [], [])
        self.assertEqual(self.deliver(), 'ITEMS_OPEN')
        run = kanban_run.load(self.state_dir, 'nt-7')
        self.assertEqual((run['fixes'], len(run['tasks'])), (0, 2))
        self.assertEqual(self.last_create()[2], 'NT-7 open items')
        self.assertIn(DECISION, self.body())
        self.assertIn('Owner decision: use X', self.body())
        self.assertIn('without an entry', self.body())
        self.assertEqual(self.opened, [])
        self.assertEqual(self.item()['status'], 'open')

    def test_a_handoff_closing_it_with_evidence_and_a_reviewer_entry_is_delivered(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'done', 'evidence': 'abc123'}],
                    [{'id': DECISION, 'confirmed': True, 'why': 'the commit does it'}])
        self.assertEqual(self.deliver(), 'PR_OPEN')
        item = self.item()
        self.assertEqual((item['status'], item['evidence'], item['by'], item['confirmed']),
                         ('done', 'abc123', 'worker', True))
        self.assertEqual(len(self.opened), 1)

    def test_a_missing_reviewer_entry_reopens_the_item_and_nothing_is_delivered(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'done', 'evidence': 'abc123'}], [])
        self.assertEqual(self.deliver(), 'ITEMS_OPEN')
        self.assertEqual(self.item()['status'], 'open')
        self.assertEqual(self.opened, [])
        self.assertEqual(kanban_run.load(self.state_dir, 'nt-7')['fixes'], 0)

    def test_an_unknown_id_and_a_close_without_evidence_go_back_with_the_list(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': 'nope', 'status': 'done', 'evidence': 'x'},
                                     {'id': DECISION, 'status': 'done', 'evidence': ''}], [])
        self.assertEqual(self.deliver(), 'ITEMS_OPEN')
        self.assertIn('unknown item: nope', self.body())
        self.assertIn(f'{DECISION}: done without evidence', self.body())

    def test_a_comment_that_arrives_between_the_tick_and_the_gate_stops_the_gate(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'done', 'evidence': 'abc'}],
                    [{'id': DECISION, 'confirmed': True}])
        with mock.patch.object(kanban_run, 'recollect',
                               side_effect=lambda *a: self.decision('decision:t_1:6', 'Owner decision: and Y')):
            self.assertEqual(self.deliver(), 'ITEMS_OPEN')
        self.assertIn('decision:t_1:6', self.body())
        self.assertEqual(self.opened, [])

    def test_three_refusals_with_the_same_open_set_go_to_the_owner_without_a_verify_count(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [], [])
        phases = [self.deliver()]
        for _ in range(2):
            self.handed(kanban_run.load(self.state_dir, 'nt-7')['tasks'][-1], [], [])
            phases.append(self.deliver())
        self.assertEqual(phases, ['ITEMS_OPEN', 'ITEMS_OPEN', 'WAITING_OWNER'])
        run = kanban_run.load(self.state_dir, 'nt-7')
        self.assertEqual((run['fixes'], len(run['tasks'])), (0, 3))
        question = self.item()['waiting'][-1]
        self.assertEqual(question['kind'], 'owner_question')
        self.assertIn('returned 3 times: did it', question['question'])

    def test_a_waiting_item_sends_the_run_to_the_owner_at_once_and_its_answer_resumes_it(self):
        s = self.started()
        self.decision()
        store = Store(self.state_dir)
        data = store.read('run:nt-7')
        data['items'][0]['waiting'].append(dict(qid='q1', kind='owner_question', action_index=None, question='which?',
                                                 asked_at='now', answer=None))
        store.write('run:nt-7', data)
        self.handed(s['tasks'][-1], [], [])
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        self.assertEqual(len(kanban_run.load(self.state_dir, 'nt-7')['tasks']), 1)
        self.sweep()                                              # unanswered: still waiting
        self.assertEqual(kanban_run.load(self.state_dir, 'nt-7')['phase'], 'WAITING_OWNER')
        store.answer('run:nt-7', DECISION, None, 'use Y')
        self.assertEqual(self.sweep(), {'nt-7': 'ITEMS_OPEN'})
        self.assertIn('Owner\'s answer: use Y', self.body())

    def test_an_unreadable_subject_stops_the_gate_without_a_task(self):
        s = self.started()
        Store(self.state_dir).set_unreadable('run:nt-7')
        self.handed(s['tasks'][-1], [], [])
        self.assertEqual(self.deliver(), 'RUNNING')
        self.assertEqual((self.opened, len(kanban_run.load(self.state_dir, 'nt-7')['tasks'])), ([], 1))

    def test_a_refusal_closes_on_the_reviewers_confirmation_by_default(self):
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'not_doing', 'reason': 'out of the card'}],
                    [{'id': DECISION, 'confirmed': True, 'why': 'agreed'}])
        self.assertEqual(self.deliver(), 'PR_OPEN')
        self.assertEqual(self.item()['status'], 'not_doing')

    def test_a_refusal_the_owner_accepts_waits_for_his_yes_and_a_no_reopens_it(self):
        self.owner_refusals()
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'not_doing', 'reason': 'out of the card'}],
                    [{'id': DECISION, 'confirmed': True}])
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        self.assertEqual([q['kind'] for q in self.item()['waiting']], ['refusal'])
        self.assertEqual(self.opened, [])
        Store(self.state_dir).answer('run:nt-7', DECISION, None, 'no')
        self.assertEqual(self.sweep(), {'nt-7': 'ITEMS_OPEN'})
        self.assertEqual(self.item()['status'], 'open')

    def test_a_refusal_the_owner_accepted_is_delivered_after_his_yes(self):
        self.owner_refusals()
        s = self.started()
        self.decision()
        self.handed(s['tasks'][-1], [{'id': DECISION, 'status': 'not_doing', 'reason': 'out of the card'}],
                    [{'id': DECISION, 'confirmed': True}])
        self.assertEqual(self.deliver(), 'WAITING_OWNER')
        Store(self.state_dir).answer('run:nt-7', DECISION, None, 'Yes')
        self.assertEqual(self.sweep(), {'nt-7': 'RUNNING'})
        self.assertEqual(self.deliver(), 'PR_OPEN')

    def test_the_merge_offer_waits_while_an_item_is_open(self):
        s = self.started()
        s.update(pr='https://github.com/o/r/pull/9', phase='PR_OPEN')
        kanban_run.save(self.state_dir, s)
        info = {'number': 9, 'baseRefName': 'master', 'headRefOid': 'abc', 'isDraft': False,
                'reviewDecision': 'APPROVED', 'mergeStateStatus': 'CLEAN'}
        asked, merged = [], []
        gate = lambda *a, **kw: asked.append(a) or 'go'
        Store(self.state_dir).collect('pr:9', [dict(id='comment:1', subject='pr:9', source='conversation', ref='u',
                                                    thread=None, author='a', text='please', created_at='now')])
        kanban_run.offer_merge(self.project, self.state_dir, s, info, self.sent.append, gate,
                               lambda *a: merged.append(a), 'master')
        self.assertEqual((asked, merged), ([], []))
        Store(self.state_dir).mark('pr:9', 'comment:1', 'done', 'seen')
        kanban_run.offer_merge(self.project, self.state_dir, s, info, self.sent.append, gate,
                               lambda *a: merged.append(a), 'master')
        self.assertEqual((len(asked), len(merged)), (1, 1))

    def test_the_phase_is_an_active_one_of_the_board(self):
        self.assertEqual(kanban_run.PHASES['ITEMS_OPEN'], 'RUN')
        self.assertIn('ITEMS_OPEN', kanban_run.ACTIVE)

    def test_the_briefs_carry_the_two_shapes(self):
        kanban_run.start(self.project, 7, self.state_dir, self.tracker, worker='worker', reviewer='reviewer')
        self.assertIn('"evidence"', self.body())
        self.assertIn('"confirmed"', self.body())
        Store(self.state_dir).collect('pr:9', [dict(id='comment:1', subject='pr:9', source='conversation', ref='u',
                                                    thread=None, author='a', text='please', created_at='now')])
        self.start_fix()
        self.assertIn('evidence', self.body())
        self.assertIn('"confirmed"', self.body())

    def test_the_owner_decision_on_the_board_is_read_at_the_gate_and_gates_the_delivery(self):
        db = self.dir / 'board.db'
        with sqlite3.connect(db) as conn:
            conn.execute('CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, author TEXT NOT NULL, '
                         'body TEXT NOT NULL, created_at INTEGER NOT NULL)')
            conn.execute("INSERT INTO task_comments VALUES (5, 't_1', 'owner', 'Owner decision: use X', 10)")
        os.environ['HERMES_KANBAN_DB'] = str(db)
        self.addCleanup(os.environ.pop, 'HERMES_KANBAN_DB', None)
        real = lambda project, state_dir, s: item_collection.recollect(project, Store(state_dir), s)
        s = self.started()
        with mock.patch.object(kanban_run, 'recollect', side_effect=real):
            self.handed(s['tasks'][-1], [], [])
            self.assertEqual(self.deliver(), 'ITEMS_OPEN')
            self.assertEqual(self.opened, [])
            self.handed('t_2', [{'id': DECISION, 'status': 'done', 'evidence': 'abc123'}],
                        [{'id': DECISION, 'confirmed': True, 'why': 'the commit does it'}])
            self.assertEqual(self.deliver(), 'PR_OPEN')
        self.assertEqual(len(self.opened), 1)

    def test_an_answer_to_a_block_question_handed_off_after_it_does_not_hold_the_delivery(self):
        db = self.dir / 'board.db'
        with sqlite3.connect(db) as conn:
            conn.execute('CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, author TEXT NOT NULL, '
                         'body TEXT NOT NULL, created_at INTEGER NOT NULL)')
            conn.execute('CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, '
                         'run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL)')
            conn.execute("INSERT INTO task_comments VALUES (5, 't_1', 'owner', "
                         "'Owner decision: yes (harness:blocked:t_1 @2026-12-03T10:00:00Z)', 10)")
            conn.executemany('INSERT INTO task_events (task_id, kind, created_at) VALUES (?,?,?)',
                             [('t_1', 'blocked', 5), ('t_1', 'commented', 10), ('t_1', 'unblocked', 10), ('t_1', 'review_requested', 20)])
        os.environ['HERMES_KANBAN_DB'] = str(db)
        self.addCleanup(os.environ.pop, 'HERMES_KANBAN_DB', None)
        real = lambda project, state_dir, s: item_collection.recollect(project, Store(state_dir), s)
        s = self.started()
        with mock.patch.object(kanban_run, 'recollect', side_effect=real):
            self.handed(s['tasks'][-1], [], [])
            self.assertEqual(self.deliver(), 'PR_OPEN')
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(len(kanban_run.load(self.state_dir, 'nt-7')['tasks']), 1)
        self.assertNotIn('NT-7 open items', [c[2] for c in self.calls() if c[:2] == ['kanban', 'create']])

    # ---- a fix run

    def fix_with(self, *ids, sources=None):
        store = Store(self.state_dir)
        store.collect('pr:9', [dict(id=ident, subject='pr:9', source=(sources or {}).get(ident, 'conversation'),
                                    ref=f'https://pr/9#{ident}', thread='T1' if (sources or {}).get(ident) == 'thread_comment' else None,
                                    author='me', text=f'fix {ident}', created_at='now') for ident in ids])
        s = self.start_fix()
        (Path(s['worktree']) / 'ok.flag').write_text('')
        return s

    def assess(self, s, *entries, reviewer=None):
        Path(s['assessment']).write_text(json.dumps(list(entries)))
        confirmed = [{'id': e['item'], 'confirmed': True} for e in entries] if reviewer is None else reviewer
        self.board_set(s['tasks'][-1], 'done', runs=[{'outcome': 'completed', 'profile': 'reviewer',
                                                      'metadata': {'verdict': 'go', 'items': confirmed}}])

    def test_a_new_comment_between_the_review_and_the_publish_stops_the_publish(self):
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'fixed', 'why': 'done', 'reply': 'Done.'})
        gate = lambda *a, **kw: 'wait'
        self.assertEqual(kanban_run.deliver(self.project, self.state_dir, s['id'], self.tracker, self.sent.append,
                                            post=self.post, gate=gate), 'WAITING_DECISION')
        Store(self.state_dir).collect('pr:9', [dict(id='comment:2', subject='pr:9', source='conversation', ref='u',
                                                    thread=None, author='a', text='one more', created_at='now')])
        self.assertEqual(kanban_run.publish(self.project, self.state_dir, s['id'], self.sent.append, post=self.post),
                         'ITEMS_OPEN')
        run = kanban_run.load(self.state_dir, s['id'])
        self.assertEqual((run['fixes'], self.posted), (0, []))
        self.assertEqual(git(self.dir / 'origin.git', 'show', 'feat/nt-7/x:x.py'), 'x = 5')
        self.assertIn('comment:2', self.body())
        self.assertIn(s['assessment'], self.body())
        self.assertEqual(self.item('pr:9', 'comment:1')['status'], 'open')

    def test_a_fix_assessment_without_an_entry_goes_back_without_a_verify_count(self):
        s = self.fix_with('comment:1', 'comment:2')
        self.assess(s, {'item': 'comment:1', 'verdict': 'fixed', 'why': 'done'})
        self.assertEqual(self.deliver_fix(s['id']), 'ITEMS_OPEN')
        self.assertEqual(kanban_run.load(self.state_dir, s['id'])['fixes'], 0)
        self.assertIn('comment:2', self.body())

    def test_a_fix_item_the_reviewer_did_not_confirm_goes_back(self):
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'fixed', 'why': 'done'}, reviewer=[])
        self.assertEqual(self.deliver_fix(s['id']), 'ITEMS_OPEN')
        self.assertEqual(self.posted, [])
        self.assertIn('did not confirm', self.body())

    def test_replies_go_where_their_item_lives_and_carry_the_marker(self):
        s = self.fix_with('comment:1', 'comment:2', 'review:3',
                          sources={'comment:1': 'thread_comment', 'comment:2': 'conversation', 'review:3': 'review'})
        self.assess(s, *[{'item': i, 'verdict': 'fixed_differently', 'why': 'w', 'reply': f'Reply {i}.'}
                         for i in ('comment:1', 'comment:2', 'review:3')])
        self.assertEqual(self.deliver_fix(s['id']), 'PUBLISHED')
        thread, conversation, review = self.posted[:3]
        self.assertIn('graphql', thread)
        self.assertIn('t=T1', thread)
        self.assertTrue(any(MARKER in str(part) and 'Reply comment:1.' in str(part) for part in thread))
        for call, ident in ((conversation, 'comment:2'), (review, 'review:3')):
            self.assertIn(f'repos/o/r/issues/9/comments', call)
            body = next(part for part in call if str(part).startswith('body='))
            self.assertTrue(body.startswith(f'body=https://pr/9#{ident}\n\nReply {ident}.'))
            self.assertTrue(body.rstrip().endswith(MARKER))

    def test_a_refusal_the_owner_accepts_holds_the_publish_until_his_yes(self):
        self.owner_refusals()
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'disagree', 'why': 'not needed', 'reply': 'No.'})
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_OWNER')
        self.assertEqual((self.posted, [q['kind'] for q in self.item('pr:9', 'comment:1')['waiting']]),
                         ([], ['refusal']))
        Store(self.state_dir).answer('pr:9', 'comment:1', None, 'yes')
        self.sweep()
        self.assertEqual(self.sweep(), {s['id']: 'PUBLISHED'})
        self.assertEqual(self.item('pr:9', 'comment:1')['status'], 'not_doing')
        self.assertEqual(len([c for c in self.posted if 'issues/9/comments' in c[1]]), 1)

    def test_a_refusal_the_owner_rejects_goes_back_to_the_worker(self):
        self.owner_refusals()
        s = self.fix_with('comment:1')
        self.assess(s, {'item': 'comment:1', 'verdict': 'disagree', 'why': 'not needed', 'reply': 'No.'})
        self.assertEqual(self.deliver_fix(s['id']), 'WAITING_OWNER')
        Store(self.state_dir).answer('pr:9', 'comment:1', None, 'no')
        self.assertEqual(self.sweep(), {s['id']: 'ITEMS_OPEN'})
        self.assertEqual(self.posted, [])
