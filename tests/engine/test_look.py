"""The look settings (`look.*`), the theme and language readers and `GET /api/look`."""
from vataga import shipped
import json
import logging
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from vataga.engine import api, settings
from tests.engine.test_settings_api import FakeDaemon, folder, put  # noqa: F401  (fixtures)

WEB = Path(api.__file__).resolve().parent.parent / "web"


@pytest.fixture
def server(folder):  # noqa: F811
    daemon = FakeDaemon(folder / "machine.toml")
    found = api.Server(daemon, daemon.loaded, ports=(0, 0))
    found.start()
    yield found
    found.stop()


def set_look(folder, text):
    path = folder / "engine.toml"
    path.write_text(path.read_text() + "\n[look]\n" + text)


def get_look(server, query="", listener="local", auth=True):
    if listener == "local":
        port, header = server.local_port, f"Bearer {server.token}"
    else:
        port, header = server.public_port, f"Session {server.sessions.open(1, 600)[0]}"
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/look{query}", headers={"Authorization": header} if auth else {})
    try:
        with urllib.request.urlopen(request) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_look_defaults(server):
    status, found = get_look(server)
    assert status == 200
    assert found["theme"]["name"] == "telegram" and set(found["theme"]) == {"name", "light", "dark"}
    assert (found["appearance"], found["font"], found["language_setting"], found["language"], found["mode"]) == ("system", "", "", "en", "auto")
    assert found["languages"] == ["en", "ru"]
    assert found["fonts"] == ["Inter", "Roboto", "Golos Text", "IBM Plex Sans", "Manrope"]
    en = json.loads((WEB / "strings" / "en.json").read_text())
    assert found["strings"] == en


def test_shipped_themes_hold_light_dark_and_font(server):
    for name in ("telegram", "linear", "github"):
        theme = json.loads((WEB / "themes" / f"{name}.json").read_text())
        assert theme["name"] == name and theme["light"] and theme["dark"] and "font-family" in theme["light"]
        assert all(key == "font-family" or key.startswith("--ion-") for key in {**theme["light"], **theme["dark"]})


def test_user_theme_file(server, folder):
    (folder / "themes").mkdir()
    (folder / "themes" / "mine.json").write_text(json.dumps({"name": "mine", "light": {"--ion-color-primary": "#123456"}, "dark": {}}))
    set_look(folder, 'theme = "mine"\n')
    server.daemon.reload()
    assert get_look(server)[1]["theme"] == {"name": "mine", "light": {"--ion-color-primary": "#123456"}, "dark": {}}


@pytest.mark.parametrize("name", ["../x", "A", "a/b", "a.json"])
def test_theme_name_refused(folder, name):
    set_look(folder, f'theme = "{name}"\n')
    with pytest.raises(settings.SettingsError, match="look.theme"):
        settings.load(None, folder / "machine.toml", shipped=shipped.DIR)


def test_unknown_theme_refused(folder):
    set_look(folder, 'theme = "nothere"\n')
    with pytest.raises(settings.SettingsError, match="look.theme"):
        settings.load(None, folder / "machine.toml", shipped=shipped.DIR)


def test_font_not_in_fonts_refused(folder):
    set_look(folder, 'font = "Comic"\n')
    with pytest.raises(settings.SettingsError, match="look.font"):
        settings.load(None, folder / "machine.toml", shipped=shipped.DIR)
    (folder / "engine.toml").write_text(f'[api]\ntoken_file = "{folder / "t"}"\n[look]\nfont = "Inter"\n')
    assert settings.load(None, folder / "machine.toml", shipped=shipped.DIR).value("look.font") == "Inter"


def test_user_strings_overlay(server, folder, caplog):
    (folder / "strings").mkdir()
    ru = json.loads((WEB / "strings" / "ru.json").read_text())
    key = next(iter(ru))
    (folder / "strings" / "ru.json").write_text(json.dumps({key: "MINE", "not.a.key": "x"}))
    found = get_look(server, "?lang=ru")[1]
    assert found["language"] == "ru" and found["strings"][key] == "MINE" and "not.a.key" not in found["strings"]
    other = [k for k in ru if k != key][0]
    assert found["strings"][other] == ru[other]
    (folder / "strings" / "ru.json").write_text("{not json")
    with caplog.at_level(logging.WARNING):
        again = get_look(server, "?lang=ru")[1]
    assert again["strings"][key] == ru[key]
    assert len([r for r in caplog.records if "ru.json" in r.getMessage()]) == 1


def test_non_string_values_dropped(server, folder):
    (folder / "strings").mkdir()
    en = json.loads((WEB / "strings" / "en.json").read_text())
    a, b = list(en)[:2]
    (folder / "strings" / "en.json").write_text(json.dumps({a: 5, b: "ok"}))
    found = get_look(server)[1]["strings"]
    assert found[a] == en[a] and found[b] == "ok"


def test_look_language_from_client(server, folder):
    assert get_look(server, "?lang=ru")[1]["language"] == "ru"
    assert get_look(server, "?lang=de")[1]["language"] == "en"
    set_look(folder, 'language = "en"\n')
    server.daemon.reload()
    found = get_look(server, "?lang=ru")[1]
    assert found["language"] == "en" and found["language_setting"] == "en"


def test_look_needs_auth(server):
    assert get_look(server, auth=False)[0] == 401
    assert get_look(server, listener="public", auth=False)[0] == 401


def test_look_writable_from_public(server, folder):
    for key, value in {"look.theme": "github", "look.appearance": "dark", "look.font": "Manrope", "look.language": "ru",
                       "look.mode": "ios", "look.fonts": ["Inter", "Manrope"]}.items():
        status, _ = put(server, folder, {key: value}, listener="public")
        assert status == 200, key
        found = get_look(server, listener="public")[1]
        short = key.split(".")[1]
        assert found["language_setting" if short == "language" else short if short != "theme" else "theme"] in (value, {"name": value}) or \
            (short == "theme" and found["theme"]["name"] == value), key
    assert put(server, folder, {"web.origin": "https://x.example"}, listener="public")[0] == 403


def test_user_only_language(server, folder):
    (folder / "strings").mkdir()
    en = json.loads((WEB / "strings" / "en.json").read_text())
    a, b = list(en)[:2]
    (folder / "strings" / "de.json").write_text(json.dumps({a: "A", b: "B"}))
    assert get_look(server)[1]["languages"] == ["de", "en", "ru"]
    assert get_look(server, "?lang=de")[1]["language"] == "de"
    set_look(folder, 'language = "de"\n')
    server.daemon.reload()
    found = get_look(server)[1]
    assert found["language"] == "de" and found["strings"][a] == "A" and found["strings"][b] == "B"
    rest = [k for k in en if k not in (a, b)][0]
    assert found["strings"][rest] == en[rest]


def test_language_not_listed_refused(folder):
    set_look(folder, 'language = "fr"\n')
    with pytest.raises(settings.SettingsError, match="look.language"):
        settings.load(None, folder / "machine.toml", shipped=shipped.DIR)


def test_look_apply_in_node():
    done = subprocess.run(["node", str(Path(__file__).with_name("look_apply.js")), str(WEB)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    found = json.loads(done.stdout.strip().splitlines()[-1])
    assert found["primary"] == "#ff0000"
    assert found["dark_class"] is True and found["light_class"] is False
    assert found["asked"] == "/api/look?lang=ru"
    assert found["reread"] == 2
    assert found["reloads"] == 1 and found["mode"] == "ios"
    assert found["family"].startswith('"Inter"')
