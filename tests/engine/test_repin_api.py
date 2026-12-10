"""`POST /api/repin` and the task page's `pin` and `actions` (vataga/engine/api.py, api_json.py)."""
from vataga import shipped
import json
from types import SimpleNamespace

from vataga import cli
from vataga.engine import api, daemon, pin, repin, run, settings
from vataga.engine.scheme import digest
from vataga.engine.scheme_flow import SchemeFlow
from tests.engine.test_repin import LOADED, NEW, OLD, REF, REPOSITORY, TASK, asking
from tests.engine.test_replay import FakeLive
from tests.engine.test_run import NUMBER


def server_of(engine):
    return SimpleNamespace(daemon=SimpleNamespace(engines=lambda: {REPOSITORY: engine}, state=engine.state, facts=dict,
                                                  kick=SimpleNamespace(set=lambda: None)), loaded=engine.loaded)


def post(server, ref=REF):
    return api.ROUTES[("POST", "/api/repin")](server, {}, {}, json.dumps({"reference": ref}).encode())


def page(server, monkeypatch):
    monkeypatch.setattr(daemon, "step_of", lambda *a: "check")
    monkeypatch.setattr(run, "pr_of", lambda *a: None)
    monkeypatch.setattr(daemon, "task_rows", lambda *a: [])
    monkeypatch.setattr(daemon, "done_rows", lambda *a: [])
    status, body = api.ROUTES[("GET", "/api/task")](server, {"ref": REF}, {}, b"")
    assert status == 200
    return body


def test_repin_is_offered_only_when_the_pin_differs(tmp_path, monkeypatch):
    engine, j = asking(tmp_path)
    body = page(server_of(engine), monkeypatch)
    assert body["pin"] == {"differs": True} and "repin" in body["actions"]
    engine.workflow = SchemeFlow(OLD, FakeLive(), False)
    body = page(server_of(engine), monkeypatch)
    assert body["pin"] == {"differs": False} and "repin" not in body["actions"]
    assert settings.load(None, machine_file="/nonexistent/machine.toml", shipped=shipped.DIR).value("inbox.actions") == ["retry", "stop", "repin"]


def test_repin_is_offered_when_nothing_is_asked(tmp_path, monkeypatch):
    engine, j = asking(tmp_path)
    j.append({"step": "check", "result": "yes"})
    body = page(server_of(engine), monkeypatch)
    assert body["pin"] == {"differs": True} and "repin" in body["actions"]


def test_the_api_and_the_cli_call_the_same_function(tmp_path, monkeypatch):
    engine, j = asking(tmp_path)
    calls = []
    monkeypatch.setattr(repin, "repin", lambda eng, ref: calls.append((eng, ref.text())) or {"hash": "h", "differs": False})
    assert post(server_of(engine)) == (200, {"hash": "h", "differs": False})
    monkeypatch.setattr(run, "connect", lambda loaded, repository: engine)
    monkeypatch.setattr(settings, "load", lambda repository, config=None, **kw: LOADED)
    assert cli.main(["engine", "repin", REF]) == 0
    assert calls == [(engine, TASK.text())] * 2


def test_a_successful_repin_answers_the_hash(tmp_path):
    engine, j = asking(tmp_path)
    assert post(server_of(engine)) == (200, {"hash": digest(NEW), "differs": True})
    assert pin.pin_of(j.read()) == pin.pin_record(NEW)


def test_a_refused_repin_answers_422_with_the_reason(tmp_path):
    from tests.engine.test_repin import scheme
    engine, j = asking(tmp_path, current=scheme(ask="other"))
    before = j.read()
    status, body = post(server_of(engine))
    assert status == 422 and "check" in body["error"]
    assert j.read() == before


def test_a_bad_body_is_400_and_an_unknown_repository_404(tmp_path):
    engine, _ = asking(tmp_path)
    assert api.ROUTES[("POST", "/api/repin")](server_of(engine), {}, {}, b"{}")[0] == 400
    assert post(server_of(engine), "nope#3")[0] == 404
