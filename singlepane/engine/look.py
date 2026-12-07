"""The page's look: themes and language tables, the shipped ones (`singlepane/web`) and the machine's own
(`<machine folder>/themes/<name>.json`, `<machine folder>/strings/<lang>.json`)."""
import json
import logging
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
THEME_NAME = re.compile(r"[a-z0-9-]+")
LANGUAGE_NAME = re.compile(r"[a-z]{2,3}(-[a-z0-9]+)?")
FALLBACK = "en"
log = logging.getLogger(__name__)


def theme(name, folder):
    """`{name, light, dark}` of a shipped theme or of `<folder>/themes/<name>.json`; ValueError when there is none or it is not a theme."""
    if not THEME_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a theme name (letters a-z, digits and -)")
    for root in (WEB, Path(folder)):
        file = root / "themes" / f"{name}.json"
        if not file.is_file():
            continue
        try:
            found = json.loads(file.read_text())
        except (OSError, ValueError) as error:
            raise ValueError(f"{file} cannot be read as JSON ({error})") from None
        tokens = isinstance(found, dict) and all(isinstance(found.get(mode, {}), dict) for mode in ("light", "dark"))
        if not tokens or not all(isinstance(v, str) for mode in ("light", "dark") for v in found.get(mode, {}).values()):
            raise ValueError(f"{file} is not a theme: {{\"name\", \"light\": {{token: value}}, \"dark\": {{token: value}}}}")
        return {"name": name, "light": found.get("light", {}), "dark": found.get("dark", {})}
    raise ValueError(f"{name!r} is not a shipped theme and {Path(folder) / 'themes' / (name + '.json')} does not exist")


def table_file(file):
    """The table in a strings file: a dict, or None when it is absent, not JSON or not an object (one log line)."""
    if not file.is_file():
        return None
    try:
        found = json.loads(file.read_text())
        if not isinstance(found, dict):
            raise ValueError("not an object")
        return found
    except (OSError, ValueError) as error:
        log.warning("strings: %s is ignored: %s", file, error)
        return None


def tables(folder):
    """`{language: table}` of every language with a table, each read once: `en.json`, overlaid by the language's shipped table,
    overlaid by the machine's file; keys not in `en.json` and values that are not strings are dropped. A machine file that is
    not a JSON object is ignored, and a language with only such a file is not listed."""
    base = json.loads((WEB / "strings" / "en.json").read_text())
    found = {}
    for root in (WEB / "strings", Path(folder) / "strings"):
        for file in sorted(root.glob("*.json")) if root.is_dir() else ():
            if not LANGUAGE_NAME.fullmatch(file.stem):
                continue
            own = table_file(file)
            if own is not None:
                found.setdefault(file.stem, dict(base)).update({k: v for k, v in own.items() if k in base and isinstance(v, str)})
    found.setdefault(FALLBACK, dict(base))
    return dict(sorted(found.items()))


def languages(folder):
    return list(tables(folder))


def resolve(setting, asked, available):
    """`look.language` when set, else the client's language when listed (`ru-RU` counts as `ru`), else English."""
    if setting in available:
        return setting
    asked = (asked or "").lower()
    for candidate in (asked, asked.partition("-")[0]):
        if candidate in available:
            return candidate
    return FALLBACK
