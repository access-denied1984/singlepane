"""The Hermes-bot adapter (`telegram.via = "hermes"`): the daemon sends with the Hermes bot's token, taps arrive by the API."""
from vataga import shipped
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from vataga import cli
from vataga.engine import api, daemon, inbox, notify, settings, telegram_auth
from vataga.engine.adapters import notify_hermes, telegram_bot
from vataga.engine.ports import NotifyError


def load(name, file):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules[name]


bot_tests = load("engine_test_bot_fakes", "test_telegram_bot.py")
answer_tests = load("engine_test_answer_fakes", "test_answers.py")
SECRET = "123456:HERMES-SECRET"
QID = bot_tests.QID


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".hermes").mkdir(parents=True)
    (tmp_path / "home" / ".hermes" / ".env").write_text(f"OTHER=1\nTELEGRAM_BOT_TOKEN={SECRET}\n")
    return tmp_path


def loaded_for(tmp_path, text='[telegram]\nvia = "hermes"\nowners = [42]\n'):
    (tmp_path / "engine.toml").write_text(text)
    return settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)


def hermes(tmp_path, api=None, owners=(42,)):
    api = api or bot_tests.Api()
    sent = notify.Sent(tmp_path)
    return notify_hermes.HermesBotNotify(lambda: SECRET, list(owners), api, sent), api, sent


def test_keyboard_equals_the_own_bots_for_the_same_item(tmp_path):
    own, own_api, own_sent = bot_tests.build(tmp_path / "own")
    other, other_api, other_sent = hermes(tmp_path / "hermes")
    bot_tests.deliver(own, own_sent)
    bot_tests.deliver(other, other_sent)
    assert other_api.of("sendMessage") == own_api.of("sendMessage")
    assert other_sent.of(QID)["sent"] == [{"chat": 42, "message": 101}]


def test_getupdates_is_never_called_and_taps_are_empty(tmp_path):
    bot, api, sent = hermes(tmp_path)
    bot_tests.deliver(bot, sent)
    assert bot.taps(25) == []
    bot.close(QID, sent.of(QID)["sent"], "answered")
    assert [method for method, _ in api.calls] == ["sendMessage", "editMessageReplyMarkup"]


def test_token_is_read_by_name_from_the_hermes_env_and_never_shown(home):
    loaded = loaded_for(home)
    calls, logs = [], []

    def refusing(url, payload, timeout):
        calls.append(url)
        raise OSError(f"cannot reach {url}")

    bot = notify.connect(loaded, logs.append, sent=notify.Sent(home), http=refusing)
    with pytest.raises(NotifyError) as failed:
        bot.send(bot_tests.item(), "")
    assert calls and SECRET in calls[0]                   # the request does carry it
    assert SECRET not in str(failed.value) and not any(SECRET in line for line in logs)


def test_the_name_is_the_setting(home):
    (home / "home" / ".hermes" / ".env").write_text(f"MY_BOT='{SECRET}'\nTELEGRAM_BOT_TOKEN=other\n")
    loaded = loaded_for(home, '[telegram]\nvia = "hermes"\nowners = [42]\ntarget = "MY_BOT"\n')
    api = bot_tests.Api()
    bot = notify.connect(loaded, print, sent=notify.Sent(home), http=api)
    bot.send(bot_tests.item(), "")
    assert api.calls and api.calls[0][0] == "sendMessage"


def test_a_missing_token_is_a_notify_error_naming_the_variable_only(home):
    (home / "home" / ".hermes" / ".env").write_text("OTHER=1\n")
    bot = notify.connect(loaded_for(home), print, sent=notify.Sent(home), http=bot_tests.Api())
    with pytest.raises(NotifyError, match="TELEGRAM_BOT_TOKEN"):
        bot.send(bot_tests.item(), "")


def test_mini_app_check_uses_the_hermes_token_when_via_is_hermes(home):
    assert telegram_auth.token_of(loaded_for(home)) == SECRET
    assert telegram_auth.token_of(loaded_for(home, '[telegram]\nvia = "hermes"\ntarget = "NOPE"\n')) is None
    (home / "tok").write_text("own\n")
    assert telegram_auth.token_of(loaded_for(home, f'[telegram]\nvia = "bot"\ntoken_file = "{home / "tok"}"\n')) == "own"


def test_target_is_a_machine_only_key_with_a_shipped_value(home):
    assert loaded_for(home).value("telegram.target") == "TELEGRAM_BOT_TOKEN"
    repository = home / "repo" / "engine"
    repository.mkdir(parents=True)
    (repository / "demo.toml").write_text('[telegram]\ntarget = "X"\n')
    machine = home / "machine.toml"
    machine.write_text(f'config_repo = "{home / "repo"}"\n')
    with pytest.raises(settings.SettingsError, match="machine"):
        settings.load("demo", machine, shipped=shipped.DIR)


# POST /api/answer-tap


def tap_server(tmp_path, world_engine, owners=(42,)):
    loaded = SimpleNamespace(value=lambda key, default=None: {"telegram.owners": list(owners)}.get(key, default))
    state = world_engine.state
    fake = SimpleNamespace(engine=lambda repository: world_engine)
    daemon_like = SimpleNamespace(engines=lambda: {answer_tests.REPOSITORY: world_engine}, state=state, sent=notify.Sent(state), facts=dict)
    daemon_like.answer_tap = lambda qid, option, user: daemon.Daemon.answer_tap(fake, qid, option, user)
    daemon_like.open_item = lambda qid: daemon.Daemon.open_item(daemon_like, qid)
    daemon_like.notifier = notify_hermes.HermesBotNotify(lambda: SECRET, list(owners), bot_tests.Api(), daemon_like.sent,
                                                          answer=daemon_like.answer_tap, items=daemon_like.open_item)
    return SimpleNamespace(daemon=daemon_like, loaded=loaded)


def sent_short(server, qid):
    """The short of `qid` after its message went out with the Hermes bot (generation 1)."""
    found, sent = server.daemon.open_item(qid), server.daemon.sent
    short = sent.mark_sending(qid)
    sent.mark_sent(qid, server.daemon.notifier.send(found, ""))
    return short


def post_tap(server, **body):
    status, found = api.ROUTES[("POST", "/api/answer-tap")](server, {}, {}, json.dumps(body).encode())
    return status, found


def test_answer_tap_of_an_owner_records_the_answer(tmp_path):
    world, engine = answer_tests.at_merge_question(tmp_path)
    server = tap_server(tmp_path, engine)
    short = sent_short(server, answer_tests.open_qid(tmp_path))
    assert post_tap(server, short=short, g=1, k=0, user=42, v=2) == (200, {"text": "ok"})
    owner = [e for e in answer_tests.journal(tmp_path).read() if e.get("source") == "owner"]
    assert [e["result"] for e in owner] == ["yes"]
    assert post_tap(server, short=short, g=1, k=0, user=42, v=2) == (200, {"text": "already answered"})


def test_answer_tap_of_the_older_button_is_sent_again_and_records_nothing(tmp_path):
    world, engine = answer_tests.at_merge_question(tmp_path)
    server = tap_server(tmp_path, engine)
    short = sent_short(server, answer_tests.open_qid(tmp_path))
    assert post_tap(server, short=short, k=0, user=42, chat=42, message=101) == (200, {"text": "sent again"})
    assert not any(e.get("source") == "owner" for e in answer_tests.journal(tmp_path).read())
    (edit,) = server.daemon.notifier.http.of("editMessageReplyMarkup")
    assert (edit["chat_id"], edit["message_id"]) == (42, 101) and edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"sp2:{short}:2:0"


def test_answer_tap_of_a_stranger_is_not_allowed_and_records_nothing(tmp_path):
    world, engine = answer_tests.at_merge_question(tmp_path)
    server = tap_server(tmp_path, engine)
    short = sent_short(server, answer_tests.open_qid(tmp_path))
    assert post_tap(server, short=short, g=1, k=0, user=7, v=2) == (200, {"text": "not allowed"})
    assert not any(e.get("source") == "owner" for e in answer_tests.journal(tmp_path).read())


def test_answer_tap_with_an_unknown_short_or_key_or_body(tmp_path):
    world, engine = answer_tests.at_merge_question(tmp_path)
    server = tap_server(tmp_path, engine)
    short = sent_short(server, answer_tests.open_qid(tmp_path))
    assert post_tap(server, short="nope", g=1, k=0, user=42, v=2) == (200, {"text": "already answered"})
    assert post_tap(server, short=short, g=1, k=99, user=42, v=2) == (200, {"text": "changed"})
    assert post_tap(server, short=short, g=9, k=0, user=42, v=2) == (200, {"text": "changed"})
    assert post_tap(server, short=short, user=42)[0] == 400
    assert post_tap(server, short=short, k=0, user=42, v=2)[0] == 400           # v 2 names its generation
    assert api.ROUTES[("POST", "/api/answer-tap")](server, {}, {}, b"nonsense")[0] == 400


def test_answer_tap_is_not_served_on_the_public_listener(tmp_path):
    loaded = settings.load(None, machine_file=tmp_path / "machine.toml", shipped=shipped.DIR)
    server = api.Server(SimpleNamespace(), loaded, ports=(0, 0))
    session, _ = server.sessions.open(42, 3600)
    status, _, _ = api.public(server, "POST", "/api/answer-tap", {}, {"authorization": f"Session {session}"}, b"{}")
    assert status in (403, 404)


# engine setup --host hermes


def read(path):
    import tomllib
    return tomllib.loads(Path(path).read_text())


def test_setup_sets_via_once_and_leaves_an_explicit_value(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    machine = tmp_path / "machine.toml"
    file = tmp_path / "engine.toml"
    file.write_text("# mine\n[queue]\nmode = \"pause\"\n")
    assert cli.run(["--config", str(machine), "engine", "setup", "--host", "hermes"]) == 0
    assert read(file)["telegram"]["via"] == "hermes" and "# mine" in file.read_text() and read(file)["queue"]["mode"] == "pause"
    file.write_text('[telegram]\nvia = "none"  # off on purpose\n')
    assert cli.run(["--config", str(machine), "engine", "setup", "--host", "hermes"]) == 0
    assert file.read_text() == '[telegram]\nvia = "none"  # off on purpose\n'


def test_install_calls_setup(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "install_version", lambda source, command, config=None: ("a" * 40, True, tmp_path / "root"))
    monkeypatch.setattr(cli, "link_plugins", lambda plugins: 0)
    monkeypatch.setattr(cli, "link_gateway_hooks", lambda hooks: 0)
    monkeypatch.setattr(cli.pathinstall, "have_pip", lambda python: False)
    machine = tmp_path / "config" / "machine.toml"
    code = cli.run(["--config", str(machine), "install", "--from-worktree"])
    assert code == 0 and read(tmp_path / "config" / "engine.toml")["telegram"]["via"] == "hermes"
