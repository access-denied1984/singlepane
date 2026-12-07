"""The Mini App's packaging and its entry points in Telegram: the Pages build, the menu button, the "Open" button."""
import subprocess
import sys
from pathlib import Path

from singlepane.engine import notify
from singlepane.engine.adapters.telegram_bot import BotNotify
from tests.engine.test_notify import SET_UP, Recorder, ask, load, machine  # noqa: F401  (fixture)
from tests.engine.test_telegram_bot import Api, Daemon

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "singlepane" / "web"
TELEGRAM = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'


def build_pages(source, destination):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "build_pages.py"), str(source), str(destination)],
                          capture_output=True, text=True)


def test_pages_build_adds_telegram_script(tmp_path):
    assert "telegram.org" not in (WEB / "index.html").read_text()
    done = build_pages(WEB, tmp_path / "_site")
    assert done.returncode == 0, done.stderr
    page = (tmp_path / "_site" / "index.html").read_text()
    source = (WEB / "index.html").read_text()
    assert page.count(TELEGRAM) == 1 and page.count("telegram.org") == 1
    first = source.index("<script")
    assert page == source[:first] + TELEGRAM + source[first:]
    for name in ("app.js", "api.js", "style.css", "fields.json", "strings.js"):
        assert (tmp_path / "_site" / name).read_bytes() == (WEB / name).read_bytes()


def test_pages_build_refuses_a_page_without_script(tmp_path):
    source = tmp_path / "web"
    source.mkdir()
    (source / "index.html").write_text("<html></html>")
    assert build_pages(source, tmp_path / "_site").returncode != 0


def test_menu_button_payload_is_exact(tmp_path):
    api = Api()
    bot = BotNotify("TOKEN", [42], api, notify.Sent(tmp_path), Daemon(), poll_timeout=7, menu_url="https://p/#api=x")
    bot.stop()
    bot.set_menu()
    assert api.of("setChatMenuButton") == [
        {"menu_button": {"type": "web_app", "text": "singlepane", "web_app": {"url": "https://p/#api=x"}}}]


def test_connect_sets_the_menu_url_from_settings(tmp_path):
    token = tmp_path / "bot.token"
    token.write_text("123:abc\n")
    loaded = load(tmp_path, SET_UP.replace("/nowhere/bot.token", str(token)))
    bot = notify.connect(loaded, answer=Daemon(), sent=notify.Sent(tmp_path), http=Api())
    assert bot.menu_url == notify.open_url(loaded, None, None)


def test_open_button_carries_ref_and_qid(tmp_path):
    loaded = load(tmp_path, SET_UP)
    qid = "demo#5@1"
    url = notify.open_url(loaded, "demo#5", qid)
    assert url == "https://access-denied1984.github.io/singlepane/#api=https%3A%2F%2Fbox.ts.net%3A8443&ref=demo%235&qid=demo%235%401"
    api = Api()
    bot = BotNotify("TOKEN", [42], api, notify.Sent(tmp_path), Daemon())
    bot.send({"qid": qid, "ref": "demo#5", "title": "t", "step": "s", "options": ["yes"], "pr": None, "output": None}, url)
    (message,) = api.of("sendMessage")
    assert message["reply_markup"]["inline_keyboard"][-1] == [{"text": "Open", "web_app": {"url": url}}]


def test_missing_api_url_is_not_set_up_and_the_daemon_runs(machine, tmp_path):  # noqa: F811
    machine.set('[telegram]\nvia = "bot"\ntoken_file = "/nowhere/bot.token"\nowners = [42]\n')
    assert notify.status(machine.daemon().loaded) == "not set up (web.api_url)"
    ask(machine)
    recorder = Recorder()
    found = machine.daemon(notifier=recorder)
    found.tick()
    found.tick()
    assert recorder.sends == [] and not notify.Sent(machine.state).path.exists()
