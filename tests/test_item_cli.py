import argparse
import json
from types import SimpleNamespace

from agent_harness import cli
from agent_harness.core.items import Store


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
