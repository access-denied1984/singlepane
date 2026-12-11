from vataga import shipped
from vataga.engine import settings
from vataga.engine.fleet.placement import Candidate, allowed, choose
from vataga.engine.fleet.ports import Elsewhere, Here, Hold
from vataga.engine.refs import Ref

REF = Ref("owner/app", "task", "12")


def load(tmp_path, text=""):
    return settings.load(None, tmp_path / "machine.toml", text, shipped=shipped.DIR)


def cand(name, online=True, free=1, repositories=("owner/app",), models=("p:m",)):
    return Candidate(name, online, frozenset(repositories), free, frozenset(models))


def repo(body):
    return f'[repositories."owner/app"]\n{body}\n'


def test_default_is_hub_only(tmp_path):
    loaded = load(tmp_path)
    assert allowed(loaded, "alpha", "owner/app", "task") == ["alpha"]
    assert choose(loaded, "alpha", REF, {}, [cand("alpha"), cand("beta")]) == Here()


def test_machines_and_on_intersect(tmp_path):
    loaded = load(tmp_path, repo('machines=["alpha","beta"]\non=["beta","gamma"]'))
    assert allowed(loaded, "alpha", "owner/app", "task") == ["beta"]


def test_on_adds_beta(tmp_path):
    loaded = load(tmp_path, repo('machines=["alpha","beta"]\non=["alpha","beta"]'))
    assert allowed(loaded, "alpha", "owner/app", "task") == ["alpha", "beta"]


def test_newly_allowed_is_off(tmp_path):
    loaded = load(tmp_path, repo('machines=["alpha","beta"]'))
    assert allowed(loaded, "alpha", "owner/app", "task") == ["alpha"]
    loaded = load(tmp_path, repo('machines=["beta"]'))
    placement = choose(loaded, "alpha", REF, {}, [cand("alpha"), cand("beta")])
    assert placement == Hold("no machine on for owner/app: beta off")


def test_workflow_and_role_narrow(tmp_path):
    text = repo('machines=["alpha","beta","gamma"]\non=["alpha","beta","gamma"]') + '[repositories."owner/app".workflows.task]\nmachines=["beta","gamma"]\n[roles.worker]\nmachines=["gamma"]\n'
    loaded = load(tmp_path, text)
    assert allowed(loaded, "alpha", "owner/app", "task") == ["beta", "gamma"]
    placement = choose(loaded, "alpha", REF, {"worker": ["p:m"]}, [cand("alpha"), cand("beta"), cand("gamma")])
    assert placement == Elsewhere("gamma")


def test_prefer_then_free_slots(tmp_path):
    loaded = load(tmp_path, repo('machines=["alpha","beta","gamma"]\non=["alpha","beta","gamma"]'))
    candidates = [cand("alpha", free=1), cand("beta", free=2), cand("gamma", free=3)]
    assert choose(loaded, "alpha", REF, {}, candidates) == Elsewhere("gamma")
    loaded = load(tmp_path, repo('machines=["alpha","beta","gamma"]\non=["alpha","beta","gamma"]\nprefer=["beta"]'))
    assert choose(loaded, "alpha", REF, {}, candidates) == Elsewhere("beta")


def test_hold_reason_lists_each_machine(tmp_path):
    names = '["alpha","beta","gamma","delta","eps"]'
    loaded = load(tmp_path, repo(f'machines={names}\non=["alpha","beta","gamma","delta"]'))
    candidates = [cand("alpha", free=0), cand("beta", online=False), cand("gamma", repositories=()), cand("delta", models=()), cand("eps")]
    placement = choose(loaded, "alpha", REF, {"worker": ["p:x"]}, candidates)
    assert placement == Hold("no machine on for owner/app: alpha no model for role worker, beta offline, gamma no clone, delta no model for role worker, eps off")


def test_offline_preferred_falls_to_next_on(tmp_path):
    loaded = load(tmp_path, repo('machines=["alpha","beta"]\non=["alpha","beta"]\nprefer=["beta"]'))
    assert choose(loaded, "alpha", REF, {}, [cand("alpha"), cand("beta", online=False)]) == Here()


def test_no_model_for_role(tmp_path):
    loaded = load(tmp_path)
    placement = choose(loaded, "alpha", REF, {"worker": ["p:x", "q:y"]}, [cand("alpha")])
    assert placement == Hold("no machine on for owner/app: alpha no model for role worker")
