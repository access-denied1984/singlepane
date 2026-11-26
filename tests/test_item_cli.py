import argparse
import json
from types import SimpleNamespace

from agent_harness import cli
from agent_harness.core.items import Store


def test_recorded_pr_items_mark_and_reopen_through_cli(tmp_path, capsys, monkeypatch):
    from agent_harness.core import item_collection
    from test_item_collection import comment, connection
    store = Store(tmp_path)
    thread = {'id': 't1', 'isResolved': False, 'resolvedBy': None}
    pages = {'threads': connection([thread]), 'thread_comments': connection([comment(1, 'first'), comment(2, 'second')]),
             'comments': connection([comment(3, 'conversation')]), 'reviews': connection([])}
    fetch = lambda kind, cursor, thread_id=None: pages[kind]
    item_collection.collect_pr(store, 7, fetch, 'owner')
    pages['thread_comments'] = connection([comment(1, 'first edited'), comment(2, 'second')])
    item_collection.collect_pr(store, 7, fetch, 'owner')
    machine = SimpleNamespace(projects={'x': SimpleNamespace(repo='repo')})
    monkeypatch.setattr(cli, 'state_dir_of', lambda repo: tmp_path)
    listing = argparse.Namespace(action='list', subject='pr:7', open=True, waiting=False, json=True)
    assert cli.run_item_command(listing, machine) == 0
    assert {i['id'] for i in json.loads(capsys.readouterr().out)} == {'comment:1', 'comment:2', 'comment:3'}
    mark = argparse.Namespace(action='mark', subject='pr:7', id='comment:1', status='done', detail='abc', by='owner')
    assert cli.run_item_command(mark, machine) == 0
    assert cli.run_item_command(listing, machine) == 0
    assert {i['id'] for i in json.loads(capsys.readouterr().out)} == {'comment:2', 'comment:3'}
    pages['thread_comments'] = connection([comment(1, 'edited'), comment(2, 'second')])
    item_collection.collect_pr(store, 7, fetch, 'owner')
    assert cli.run_item_command(listing, machine) == 0
    assert {i['id'] for i in json.loads(capsys.readouterr().out)} == {'comment:1', 'comment:2', 'comment:3'}


def test_notify_new_waiting_item_once(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.collect('pr:7', [dict(id='comment:1', subject='pr:7', source='conversation', ref='url', thread=None,
                               author='me', text='fix', created_at='now')])
    with store.locked('pr:7'):
        data = store.read('pr:7')
        data['items'][0]['waiting'] = [{'qid': 'q1', 'kind': 'owner_question', 'question': 'Proceed?', 'answer': None}]
        store.write('pr:7', data)
    machine = SimpleNamespace(projects={'x': SimpleNamespace(repo='repo', items={'announce': 'notify'})})
    monkeypatch.setattr(cli, 'state_dir_of', lambda repo: tmp_path)
    sent = []
    cli.notify_items(machine, sent.append)
    cli.notify_items(machine, sent.append)
    assert len(sent) == 1
    assert 'pr:7 comment:1: Proceed?' in sent[0]
    assert 'harness item answer' in sent[0]


def test_list_mark_and_unknown(tmp_path, capsys, monkeypatch):
    store = Store(tmp_path)
    store.collect('pr:7', [dict(id='comment:1', subject='pr:7', source='conversation', ref='url', thread=None,
                               author='me', text='fix', created_at='now')])
    machine = SimpleNamespace(projects={'x': SimpleNamespace(repo='repo')})
    monkeypatch.setattr(cli, 'state_dir_of', lambda repo: tmp_path)
    args = argparse.Namespace(action='list', subject='pr:7', open=True, waiting=False, json=True)
    assert cli.run_item_command(args, machine) == 0
    assert json.loads(capsys.readouterr().out)[0]['status'] == 'open'
    args = argparse.Namespace(action='mark', subject='pr:7', id='comment:1', status='done', detail='abc', by='session:phone')
    assert cli.run_item_command(args, machine) == 0
    assert store.read('pr:7')['items'][0]['by'] == 'session:phone'
    args.id = 'missing'
    assert cli.run_item_command(args, machine) == 2
