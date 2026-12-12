"""The `languages` settings: the shipped values, a repository's override, an unknown tag refused, and `languages.names()`."""
from vataga import shipped
import pytest

from vataga.engine import settings


class Home:
    """A temporary machine: machine.toml naming a settings repository and the machine's engine.toml."""

    def __init__(self, root):
        self.root = root
        self.machine = root / "machine.toml"
        self.engine = root / "engine.toml"
        (root / "cfg" / "engine").mkdir(parents=True)
        self.machine.write_text(f'config_repo = "{root / "cfg"}"\n')

    def machine_layer(self, text):
        self.engine.write_text(text)
        return self.engine

    def load(self):
        return settings.load("demo", machine_file=self.machine, shipped=shipped.DIR)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("VATAGA_CONFIG", raising=False)
    return Home(tmp_path)


KEYS = ("code", "commits", "tracker", "pull_requests", "owner")


def test_shipped_values_are_english(home):
    loaded = home.load()
    for key in KEYS:
        assert loaded.repository_value("demo", f"languages.{key}") == "en"


def test_a_repository_overrides_one_key(home):
    home.machine_layer('[repositories.demo.languages]\nowner = "ru"\n')
    loaded = home.load()
    assert loaded.repository_value("demo", "languages.owner") == "ru"
    for key in ("code", "commits", "tracker", "pull_requests"):
        assert loaded.repository_value("demo", f"languages.{key}") == "en"


def test_an_unknown_tag_is_refused_naming_the_key(home):
    home.machine_layer('[repositories.demo.languages]\ntracker = "xx"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "languages.tracker" in str(error.value) and "'xx'" in str(error.value)


def test_an_unknown_tag_in_a_lower_layer_is_refused_naming_the_key(home):
    # The settings repository holds "xx"; the machine's engine.toml overrides it with "en". Every layer's value is
    # checked, so the overridden "xx" refuses the load too, and the error names the file that holds it, not the
    # overriding one.
    held = home.root / "cfg" / "engine" / "demo.toml"
    held.write_text('[repository_defaults.languages]\ntracker = "xx"\n')
    home.machine_layer('[repository_defaults.languages]\ntracker = "en"\n')
    with pytest.raises(settings.SettingsError) as error:
        home.load()
    assert "languages.tracker" in str(error.value) and "'xx'" in str(error.value)
    assert str(held) in str(error.value) and str(home.engine) not in str(error.value)


def test_empty_is_allowed(home):
    home.machine_layer('[repositories.demo.languages]\ncode = ""\ntracker = ""\n')
    loaded = home.load()
    assert loaded.repository_value("demo", "languages.code") == ""
    assert loaded.repository_value("demo", "languages.tracker") == ""


def test_names_has_english_and_russian():
    from vataga.engine import languages
    found = languages.names()
    assert found["en"] == "English" and found["ru"] == "Russian"

def test_prompt_line_uses_shipped_languages(home):
    from vataga.engine import languages
    assert languages.prompt_line(home.load(), None) == (
        "Write code, code comments and repository documentation in English; commit messages in English; "
        "tracker text (tasks, their comments, tasks you create) in English; "
        "pull request titles, bodies and review replies in English; questions and answers to the owner in English.\n"
    )


def test_prompt_line_uses_repository_override(home):
    from vataga.engine import languages
    home.machine_layer('[repositories.demo.languages]\nowner = "ru"\ncode = ""\n')
    line = languages.prompt_line(home.load(), "demo")
    assert "to the owner in Russian" in line
    assert "code comments" not in line
    assert line.startswith("Write commit messages in English;")


def test_prompt_line_without_repository_ignores_repository_named_none(home):
    from vataga.engine import languages
    home.machine_layer('[repository_defaults.languages]\nowner = "en"\n[repositories.None.languages]\nowner = "ru"\n')
    loaded = home.load()
    assert "to the owner in English" in languages.prompt_line(loaded, None)
    assert "to the owner in Russian" in languages.prompt_line(loaded, "None")


def test_prompt_line_omits_all_empty_values(home):
    from vataga.engine import languages
    home.machine_layer('[repository_defaults.languages]\n' + ''.join(f'{key} = ""\n' for key in KEYS))
    assert languages.prompt_line(home.load(), None) == ""
