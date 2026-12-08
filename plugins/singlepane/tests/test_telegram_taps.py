"""The Hermes gateway side of `telegram.via = "hermes"`: the handler of the buttons the daemon put on the Hermes bot's messages."""
import asyncio
import glob
import importlib.util
import json
import os
import re
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parent.parent
SECRET = "local-token"


def plugin():
    spec = importlib.util.spec_from_file_location("singlepane_plugin_taps", PLUGIN / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Query:
    def __init__(self, data, user=42):
        self.data, self.from_user, self.answers = data, types.SimpleNamespace(id=user), []

    async def answer(self, text=None, **_):
        self.answers.append(text)


class FakeStop(Exception):
    pass


@pytest.fixture
def fake_ptb(monkeypatch):
    """`telegram.ext` as far as the plugin uses it: a handler that keeps its callback and pattern, and the stop exception."""
    class CallbackQueryHandler:
        def __init__(self, callback, pattern=None):
            self.callback, self.pattern = callback, pattern

    ext = types.ModuleType("telegram.ext")
    ext.CallbackQueryHandler, ext.ApplicationHandlerStop = CallbackQueryHandler, FakeStop
    parent = types.ModuleType("telegram")
    parent.ext = ext
    monkeypatch.setitem(sys.modules, "telegram", parent)
    monkeypatch.setitem(sys.modules, "telegram.ext", ext)


class App:
    def __init__(self):
        self.added = []

    def add_handler(self, handler, group=0):
        self.added.append((handler, group))


def test_register_adds_the_telegram_handler_factory():
    seen = []
    module = plugin()
    module.register(types.SimpleNamespace(register_telegram_handler=seen.append))
    assert seen == [module.taps_factory]


def test_factory_registers_the_sp_pattern_in_group_minus_one(fake_ptb):
    app = App()
    plugin().taps_factory(app, object())
    ((handler, group),) = app.added
    assert group == -1 and handler.pattern == "^sp2?:"
    assert re.match(handler.pattern, "sp:abc:0") and re.match(handler.pattern, "sp2:abc:1:0") and not re.match(handler.pattern, "approve:1")


def test_handle_posts_the_tap_answers_the_callback_and_stops(fake_ptb, monkeypatch):
    module, app, posted = plugin(), App(), []
    monkeypatch.setattr(module, "forward", lambda short, k, user, v=1, g=None, chat=None, message=None: posted.append((short, k, user, v, g, chat, message)) or "ok")
    module.taps_factory(app, object())
    query = Query("sp:0123456789:2")
    with pytest.raises(FakeStop):
        asyncio.run(app.added[0][0].callback(types.SimpleNamespace(callback_query=query), None))
    assert posted == [("0123456789", 2, 42, 1, None, None, None)] and query.answers == ["ok"]


def test_handle_says_offline_when_the_api_is_not_reachable(fake_ptb, monkeypatch):
    module, app = plugin(), App()

    def down(short, k, user, *rest):
        raise OSError("refused")

    monkeypatch.setattr(module, "forward", down)
    module.taps_factory(app, object())
    query = Query("sp:abc:0")
    with pytest.raises(FakeStop):
        asyncio.run(app.added[0][0].callback(types.SimpleNamespace(callback_query=query), None))
    assert query.answers == ["singlepane is offline"]


def test_a_malformed_sp_callback_is_answered_and_stopped_without_a_post(fake_ptb, monkeypatch):
    module, app, posted = plugin(), App(), []
    monkeypatch.setattr(module, "forward", lambda *args: posted.append(args) or "ok")
    module.taps_factory(app, object())
    query = Query("sp:only-two")
    with pytest.raises(FakeStop):
        asyncio.run(app.added[0][0].callback(types.SimpleNamespace(callback_query=query), None))
    assert posted == [] and query.answers == ["already answered"]


def test_forward_uses_endpoint(tmp_path, monkeypatch):
    seen = {}

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.update(path=self.path, auth=self.headers["Authorization"],
                        body=json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            out = json.dumps({"text": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (tmp_path / "api.token").write_text(SECRET + "\n")
        script = tmp_path / "singlepane"
        script.write_text("#!/bin/sh\n" + f"echo '{json.dumps({'api': 'http://127.0.0.1:%d' % server.server_address[1], 'token_file': str(tmp_path / 'api.token')})}'\n")
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
        monkeypatch.setenv("HOME", str(tmp_path / "nohome"))        # no settings of its own to read
        assert plugin().forward("abc", 1, 42) == "ok"
        assert plugin().forward("abc", 1, 42, 2, 3, 77, 9) == "ok"
    finally:
        server.shutdown()
    assert seen == {"path": "/api/answer-tap", "auth": f"Bearer {SECRET}",
                    "body": {"short": "abc", "g": 3, "k": 1, "user": 42, "v": 2, "chat": 77, "message": 9}}
    assert "import singlepane.engine" not in (PLUGIN / "__init__.py").read_text()


def fake_endpoint(tmp_path, monkeypatch, extra=None):
    (tmp_path / "api.token").write_text(SECRET + "\n")
    payload = {"api": "http://127.0.0.1:9", "token_file": str(tmp_path / "api.token"), **(extra or {})}
    script = tmp_path / "singlepane"
    script.write_text("#!/bin/sh\n" + f"echo '{json.dumps(payload)}'\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")


def test_forward_waits_twice_the_answer_wait(tmp_path, monkeypatch):
    fake_endpoint(tmp_path, monkeypatch, {"answer_wait": 100})
    seen = []

    def urlopen(request, timeout):
        seen.append(timeout)
        raise OSError("stop")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    with pytest.raises(OSError):
        plugin().forward("abc", 1, 42)
    assert seen == [200]


def test_forward_cli_timeout_is_an_oserror(monkeypatch):
    import subprocess

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 10)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(OSError):
        plugin().forward("abc", 1, 42)


def real_telegram():
    try:
        import telegram.ext  # noqa: F401
        return
    except ImportError:
        pass
    found = sorted(glob.glob(str(Path.home() / ".hermes/installs/*/environments/*/venv/lib/python3*/site-packages/telegram/ext")))
    if not found:
        pytest.skip("no python-telegram-bot (the Hermes venv has it)")
    sys.path.append(str(Path(found[-1]).parent.parent))


def test_with_the_real_ptb_an_sp_update_reaches_only_the_plugin_and_another_only_the_core(monkeypatch):
    real_telegram()
    from telegram import CallbackQuery, Update
    from telegram.ext import Application, CallbackQueryHandler

    module, reached, answered = plugin(), [], []
    monkeypatch.setattr(module, "forward", lambda short, k, user, *rest: reached.append(("plugin", short, k, user)) or "ok")

    async def answer(self, text=None, **_):
        answered.append(text)

    monkeypatch.setattr(CallbackQuery, "answer", answer)

    async def core(update, context):
        reached.append(("core", update.callback_query.data))

    app = Application.builder().token("1:x").build()
    app.add_handler(CallbackQueryHandler(core))                 # the core's catch-all, group 0
    module.taps_factory(app, object())
    app._initialized = True                                     # `initialize()` would call getMe

    def update(data):
        return Update.de_json({"update_id": 1, "callback_query": {"id": "1", "chat_instance": "c", "data": data,
                                                                   "from": {"id": 42, "is_bot": False, "first_name": "o"}}}, app.bot)

    asyncio.run(app.process_update(update("sp:abc:1")))
    assert reached == [("plugin", "abc", 1, 42)] and answered == ["ok"]
    reached.clear()
    asyncio.run(app.process_update(update("approve:once")))
    assert reached == [("core", "approve:once")]


def test_plugin_forwards_version(fake_ptb, monkeypatch):
    module, app, posted = plugin(), App(), []
    monkeypatch.setattr(module, "forward", lambda *args: posted.append(args) or "ok")
    module.taps_factory(app, object())
    shown = types.SimpleNamespace(chat=types.SimpleNamespace(id=77), message_id=9)
    for data in ("sp2:abc:3:1", "sp:abc:1"):
        query = Query(data)
        query.message = shown
        with pytest.raises(FakeStop):
            asyncio.run(app.added[0][0].callback(types.SimpleNamespace(callback_query=query), None))
    assert posted == [("abc", 1, 42, 2, 3, 77, 9), ("abc", 1, 42, 1, None, 77, 9)]
