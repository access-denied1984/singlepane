"""The settings the hub sends to its runners (C3): the non-own leaves of the hub's machine layer and of each repository layer."""
import hashlib
import json
import os
import tempfile
from pathlib import Path

from .. import machine_file, settings

FLEET_FILE = "fleet.toml"
FOLDER = "fleet"


def layer_text(loaded, layer):
    """The leaves `layer` set that are not own, as TOML dotted-key lines, sorted by path."""
    lines = []
    for path in sorted(loaded.history):
        segments = loaded.segments[path]
        if settings._is_own(segments):
            continue
        mine = [value for held, value in loaded.history[path] if held == layer]
        if mine:
            lines.append(f"{settings.toml_key(segments)} = {machine_file.toml_value(mine[-1])}")
    return "".join(line + "\n" for line in lines)


def render(loaded_by_repo) -> dict[str, str]:
    """`""` is the machine layer, each repository name its repository layer; `loaded_by_repo` maps a repository to its loaded settings."""
    if not loaded_by_repo:
        return {}
    found = {"": layer_text(next(iter(loaded_by_repo.values())), settings.MACHINE)}
    for repository, loaded in loaded_by_repo.items():
        if repository:
            found[repository] = layer_text(loaded, settings.REPOSITORY)
    return found


def sha(keys) -> str:
    return hashlib.sha256(json.dumps(keys, sort_keys=True).encode("utf-8")).hexdigest()


def file_of(machine_folder, name):
    root = Path(machine_folder)
    return root / FLEET_FILE if name == "" else root / FOLDER / f"{name}.toml"


def put(file, text):
    if file.is_file() and file.read_text(encoding="utf-8") == text:
        return False
    file.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, file)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return True


def write(machine_folder, keys) -> bool:
    """Write `fleet.toml` and `fleet/<repository>.toml` atomically and remove the files of repositories no longer sent;
    True when anything changed."""
    changed = False
    wanted = {file_of(machine_folder, name) for name in keys}
    for name, text in keys.items():
        changed = put(file_of(machine_folder, name), text) or changed
    root = Path(machine_folder) / FOLDER
    if root.is_dir():
        for file in sorted(root.rglob("*.toml")):
            if file not in wanted:
                file.unlink()
                changed = True
        for folder in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
            if not any(folder.iterdir()):
                folder.rmdir()
    return changed
