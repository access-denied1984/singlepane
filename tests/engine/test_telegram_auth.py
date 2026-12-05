"""The Mini App's initData check (C4.3), against data built the way Telegram builds it with a test token."""
import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest

from singlepane.engine import settings, telegram_auth

TOKEN = "123:TEST"
NOW = 1_800_000_000


def sign(token=TOKEN, user=42, auth_date=NOW, **extra):
    """initData as the Mini App holds it: query string, `hash` over the sorted `k=v` lines."""
    fields = {"auth_date": str(auth_date), "query_id": "AAH", "user": json.dumps({"id": user, "first_name": "T"}), **extra}
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    text = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    return urlencode({**fields, "hash": hmac.new(secret, text.encode(), hashlib.sha256).hexdigest()})


def test_valid_init_data_gives_the_owner_id():
    assert telegram_auth.check(sign(), TOKEN, [42], 86400, NOW + 10) == 42


def test_wrong_hash_is_refused():
    with pytest.raises(telegram_auth.Refused, match="hash"):
        telegram_auth.check(sign(token="123:OTHER"), TOKEN, [42], 86400, NOW)
    with pytest.raises(telegram_auth.Refused, match="hash"):
        telegram_auth.check(sign().replace("AAH", "BBB"), TOKEN, [42], 86400, NOW)
    with pytest.raises(telegram_auth.Refused, match="no hash"):
        telegram_auth.check("auth_date=1", TOKEN, [42], 86400, NOW)


def test_old_auth_date_is_refused():
    assert telegram_auth.check(sign(), TOKEN, [42], 100, NOW + 100) == 42
    with pytest.raises(telegram_auth.Refused, match="too old"):
        telegram_auth.check(sign(), TOKEN, [42], 100, NOW + 101)


def test_non_owner_is_refused():
    with pytest.raises(telegram_auth.Refused, match="not an owner"):
        telegram_auth.check(sign(user=7), TOKEN, [42], 86400, NOW)
    with pytest.raises(telegram_auth.Refused, match="not an owner"):
        telegram_auth.check(sign(), TOKEN, [], 86400, NOW)


def test_data_without_a_user_is_refused():
    fields = {"auth_date": str(NOW)}
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    given = hmac.new(secret, f"auth_date={NOW}".encode(), hashlib.sha256).hexdigest()
    with pytest.raises(telegram_auth.Refused, match="no user"):
        telegram_auth.check(urlencode({**fields, "hash": given}), TOKEN, [42], 86400, NOW)


def load(tmp_path, text):
    (tmp_path / "engine.toml").write_text(text)
    return settings.load(None, machine_file=tmp_path / "machine.toml")


def test_the_token_comes_from_the_token_file(tmp_path):
    (tmp_path / "bot.token").write_text(TOKEN + "\n")
    loaded = load(tmp_path, f'[telegram]\ntoken_file = "{tmp_path / "bot.token"}"\nowners = [42]\n')
    assert telegram_auth.token_of(loaded) == TOKEN
    assert loaded.value("telegram.owners") == [42]
    assert telegram_auth.token_of(load(tmp_path, "")) is None


def test_the_owners_are_whole_numbers(tmp_path):
    with pytest.raises(settings.SettingsError, match="telegram.owners"):
        load(tmp_path, '[telegram]\nowners = ["42"]\n')


def test_the_hermes_token_is_read_by_name_from_its_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nTELEGRAM_BOT_TOKEN='123:TEST'\n")

    class Loaded:
        def value(self, key, default=None):
            return {"telegram.via": "hermes"}.get(key, default)

    assert telegram_auth.token_of(Loaded(), env) == TOKEN
    assert telegram_auth.token_of(Loaded(), tmp_path / "missing") is None
