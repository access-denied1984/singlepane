"""The settings as the UI reads them (`GET /api/settings`): every leaf of the merge with its layer and the value it hides, the tables
the owner may add entries to, the state of each provider and the pick of each role. Nothing a secret key holds leaves this module:
`secret` says which values those are, `redact` takes any string that quotes one out of an answer."""
import hashlib
import json
import re
from datetime import datetime

from . import machine_file, providers, settings

LAYERS = (settings.SHIPPED, settings.REPOSITORY, settings.MACHINE)
REFERENCE = re.compile(r"\{(\w+|env:[^{}]+|file:[^{}]+)\}")      # `{word}`, `{env:NAME}`, `{file:PATH}`
SECRET_WORDS = ("token", "key", "secret", "password")
MASK = "***"


class UnknownRepository(LookupError):
    pass


class UnknownSection(LookupError):
    pass


def _segments(key):
    if isinstance(key, str):
        try:
            return settings.parse_key(key)
        except ValueError:
            return tuple(key.split("."))
    return tuple(key)


def matches(pattern, key):
    """Whether `pattern` (dot-separated segments, `*` for one whole segment) matches the start of `key` (TOML key text or segments)."""
    wanted, found = pattern.split("."), _segments(key)
    return len(wanted) <= len(found) and all(w in ("*", f) for w, f in zip(wanted, found))


def secret(key, value):
    """Whether `value` of the setting `key` (segments or TOML key text) is a secret. Under `agents.*.env` a value that is one
    reference is not, any other is (so is a `live_check.env` value); elsewhere a key naming a token, key, secret or password (not a `*_file`) is."""
    parts = _segments(key)
    if len(parts) >= 4 and (parts[0] == "agents" and parts[2] == "env" or parts[-3:-1] == ("live_check", "env")):
        return not (isinstance(value, str) and REFERENCE.fullmatch(value))
    last = parts[-1].lower() if parts else ""
    return any(word in last for word in SECRET_WORDS) and not last.endswith("_file")


def mask(key, value):
    """`value` as it may be shown: a secret becomes `{"secret": true, "set": bool}`."""
    return {"secret": True, "set": value is not None} if secret(key, value) else value


def _strings(value):
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _strings(item)]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    return []


def secrets(loaded_list, submitted=()):
    """Every string a secret key holds in any layer of any of the merges, and every string `submitted` (a `{key: value}`, or pairs)
    gives for a secret key."""
    found = set()
    for loaded in loaded_list:
        for path, layers in loaded.history.items():
            key = loaded.segments.get(path) or tuple(path.split("."))
            for _, value in layers:
                if secret(key, value):
                    found.update(_strings(value))
    pairs = submitted.items() if hasattr(submitted, "items") else submitted
    for key, value in pairs:
        if secret(key, value):
            found.update(_strings(value))
    return found


def redact(obj, hidden):
    """`obj` with every string that is or contains one of `hidden` replaced by `***`, recursively."""
    if isinstance(obj, str):
        return MASK if any(text in obj for text in hidden) else obj
    if isinstance(obj, list):
        return [redact(item, hidden) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact(item, hidden) for item in obj)
    if isinstance(obj, dict):
        return {key: redact(item, hidden) for key, item in obj.items()}
    return obj


WITHHELD = "the output is withheld: it still holds a value that must not leave"


def _forms(hidden):
    """Every way a hidden value can be written in a JSON text: raw, escaped with `\\uXXXX`, escaped with the characters kept; longest first."""
    found = set()
    for text in hidden:
        if text:
            found.update((text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]))
    return sorted(found, key=len, reverse=True)


def _mask_text(text, forms):
    for form in forms:
        text = text.replace(form, MASK)
    return text


def _mask_all(obj, forms):
    if isinstance(obj, str):
        return _mask_text(obj, forms)
    if isinstance(obj, (list, tuple)):
        return [_mask_all(item, forms) for item in obj]
    if isinstance(obj, dict):
        found = {}
        for key, item in obj.items():
            key = _mask_text(key, forms) if isinstance(key, str) else key
            while key in found:                    # two keys that were masked alike stay two keys
                key = f"{key}_"
            found[key] = _mask_all(item, forms)
        return found
    return obj


def redact_all(obj, hidden):
    """`obj` (JSON data or a text) with every form of every `hidden` value (raw and JSON-escaped) replaced by `***` in strings and dict keys.
    A form that is left when the result is serialized (a number, say) withholds the whole object: a dict becomes `{"reason": WITHHELD}`,
    anything else `***`."""
    forms = _forms(hidden)
    if not forms:
        return obj
    found = _mask_all(obj, forms)
    if isinstance(found, str):
        return found if not any(form in found for form in forms) else MASK
    for ascii_only in (True, False):
        text = json.dumps(found, ensure_ascii=ascii_only, default=str)
        if any(form in text for form in forms):
            return {"reason": WITHHELD} if isinstance(obj, dict) else MASK
    return found


class Refused(Exception):
    """A write `check_edit` refuses: `status` 400 or 403, `path` the TOML key it concerns (None: the whole request)."""

    def __init__(self, status, path, message):
        super().__init__(message)
        self.status, self.path = status, path


class Context:
    """What `check_edit` needs: the listener the request came in by and the merge without a repository (its `web.*` settings
    and the machine layer's keys)."""

    def __init__(self, listener, loaded):
        self.listener, self.loaded = listener, loaded


def _machine_leaves(loaded, prefix):
    """The segments of every leaf the machine layer sets at or under `prefix`."""
    return [found for path, found in loaded.segments.items()
            if found[:len(prefix)] == prefix and any(layer == settings.MACHINE for layer, _ in loaded.history.get(path, []))]


def check_edit(context, set, reset):
    """Raise `Refused` when the listener may not make this edit: `set` is `{key: value}`, `reset` a list of keys (TOML key text).
    400: a key that is no TOML key or no setting, a set of a table, of a value that is none, or of a secret; 403: the listener
    is not in `web.settings_edit`, or on the public listener an affected leaf matches a `web.public_readonly` pattern."""
    loaded = context.loaded
    if context.listener not in loaded.value("web.settings_edit"):
        raise Refused(403, None, f"settings are not edited from the {context.listener} listener")
    patterns = loaded.value("web.public_readonly")

    def parsed(key):
        try:
            return settings.parse_key(key)
        except ValueError:
            raise Refused(400, key, f"{key!r} is not a TOML key") from None

    def locked(key, found):
        if context.listener == "public" and any(matches(pattern, found) for pattern in patterns):
            raise Refused(403, key, f"{key} is read-only from the public listener")

    for key, value in set.items():
        found = parsed(key)
        if settings.leaf_of(found) is None:
            raise Refused(400, key, f"{key} is not a setting that holds a value" if settings.is_table(found) else f"unknown setting {key}")
        if value is None:
            raise Refused(400, key, f"{key} needs a value")
        if secret(found, value):
            raise Refused(400, key, "secrets are not set from the UI")
        locked(key, found)
    for key in reset:
        found = parsed(key)
        if settings.leaf_of(found) is not None:
            locked(key, found)
        elif settings.is_table(found):
            for leaf in _machine_leaves(loaded, found):
                locked(key, leaf)
        else:
            raise Refused(400, key, f"unknown setting {key}")


def _iso(moment):
    return moment.isoformat() if moment is not None else None


class Reads:
    """The given provider readers of one view, each reading made once whatever number of roles name the provider."""

    def __init__(self, readers):
        self.readers, self.cache = readers, {}

    def __getitem__(self, client):
        def read(*args):
            key = (client, tuple(repr(arg) for arg in args))
            if key not in self.cache:
                try:
                    self.cache[key] = (True, self.readers[client](*args))
                except Exception as error:                # a failing reader is judged by the caller, once
                    self.cache[key] = (False, error)
            ok, found = self.cache[key]
            if not ok:
                raise found
            return found
        return read


def _node(schema, segments):
    for segment in segments:
        properties = schema.get("properties", {})
        schema = properties[segment] if segment in properties else schema["additionalProperties"]
    return schema


def _present(loaded, prefix):
    """The names under the `Each` at `prefix`, in first-seen order."""
    names = []
    for found in loaded.segments.values():
        if found[:len(prefix)] == prefix and len(found) > len(prefix) and found[len(prefix)] not in names:
            names.append(found[len(prefix)])
    return names


def _walk(loaded, node, prefix, leaves, tables):
    if isinstance(node, settings.Leaf):
        leaves.append(prefix)
    elif isinstance(node, settings.Table):
        for name, sub in node.keys.items():
            _walk(loaded, sub, (*prefix, name), leaves, tables)
    else:
        names = _present(loaded, prefix)
        tables.append((prefix, node, names))
        for name in names:
            _walk(loaded, node.value, (*prefix, name), leaves, tables)


def _readonly(key, value, listener, edit, public_readonly):
    return (secret(key, value) or listener not in edit
            or (listener == "public" and any(matches(pattern, key) for pattern in public_readonly)))


def _sections(loaded, leaves, schema, listener):
    edit, patterns = loaded.value("web.settings_edit"), loaded.value("web.public_readonly")
    found = []
    for segments in leaves:
        path, leaf = ".".join(segments), settings.leaf_of(segments)
        value, layer = loaded.values.get(path, (None, None))
        shown = settings.toml_key(segments)
        lower = loaded.history.get(path, [])[:-1]
        below = {"value": mask(segments, lower[-1][1]), "layer": lower[-1][0]} if lower else None
        found.append({"path": shown, "segments": list(segments), "value": mask(segments, value), "layer": layer, "below": below,
                      "schema": _node(schema, segments), "machine_only": leaf.machine, "secret": secret(segments, value),
                      "readonly": _readonly(segments, value, listener, edit, patterns)})
    return found


def _providers(loaded, merges, now_, reads, stored):
    used = {}
    for merge in merges:
        for role in merge.names("roles"):
            for model in merge.value(f"roles.{role}.models", []):
                users = used.setdefault(model.partition(":")[0], [])
                if role not in users:
                    users.append(role)
    found = []
    for name in loaded.names("providers"):
        layers = {layer for path, held in loaded.history.items() if loaded.segments[path][:2] == ("providers", name)
                  for layer, _ in held}
        layers = [layer for layer in LAYERS if layer in layers]
        verdict = providers.provider_status(loaded, name, now_, reads, stored)
        found.append({"name": name, "kind": loaded.value(f"providers.{name}.kind"),
                      "models": loaded.value(f"providers.{name}.models", []), "layers": layers,
                      "state": "open" if verdict.open else "closed", "reason": verdict.reason, "reopens": _iso(verdict.reopens),
                      "used_by": used.get(name, []), "removable": layers == [settings.MACHINE] and not used.get(name)})
    return found


def _roles(loaded, now_, reads, stored):
    found = []
    for name in loaded.names("roles"):
        entry = {"name": name, "models": [], "picks": None, "waits_until": None, "error": None}
        try:
            entry["models"] = [{"model": v.model, "open": v.open, "reason": v.reason}
                               for v in providers.status(name, loaded, now_, reads, stored=stored)]
            result = providers.choose(name, loaded, now_, reads, stored=stored)
            if isinstance(result, providers.Pick):
                entry["picks"] = result.model
            else:
                entry["waits_until"] = _iso(result.until)
        except settings.SettingsError as error:
            entry["models"] = [{"model": model, "open": False, "reason": ""} for model in loaded.value(f"roles.{name}.models", [])]
            entry["error"] = str(error)
        found.append(entry)
    return found


def _merges(base, names, machine_path, text):
    """`{repository: its merge}`; a repository without a file of its own in the settings repository has the layers of `base`,
    which is not merged again for it."""
    own = None if base.repo is None else base.repo / settings.REPOSITORY_FOLDER
    return {name: settings.load(name, machine_path, text) if own is not None and (own / f"{name}.toml").is_file() else base
            for name in names}


def index(machine_path):
    """The `GET /api/settings` answer: the sections there are to read, by title only, and the version of engine.toml."""
    version = machine_file.read(settings.engine_file(machine_path))[1]
    return {"version": version,
            "sections": [{"path": name, "title": name.replace("_", " ").capitalize()} for name in settings.SPEC.keys]}


def view(machine_path, repository, listener, now_=None, readers=None, section=None, state=None):
    """The settings of `repository` (None: the merge without one) as seen from `listener`: all of them, or with `section` (the
    first segment of the keys) that section's leaves and tables, with `providers` for the providers and roles sections and
    `roles` for the roles one. Providers and roles are judged by the readings stored in `state`, no probe runs (`readers`
    replaces them). Every string that quotes a secret is already `***`. `UnknownRepository` when the machine's settings list no
    such repository, `UnknownSection` when there is no such section."""
    if section is not None and section not in settings.SPEC.keys:
        raise UnknownSection(f"unknown section {section!r}")
    now_ = now_ or providers.now()
    text, version = machine_file.read(settings.engine_file(machine_path))
    base = settings.load(None, machine_path, text)
    names = base.names("repositories")
    if repository is not None and repository not in names:
        raise UnknownRepository(f"unknown repository {repository!r}")
    merges = _merges(base, names, machine_path, text)
    loaded = merges[repository] if repository is not None else base
    leaves, tables = [], []
    _walk(loaded, settings.SPEC, (), leaves, tables)
    if section is not None:
        leaves = [segments for segments in leaves if segments[0] == section]
        tables = [table for table in tables if table[0][0] == section]
    schema = settings.schema()
    body = {"version": version, "repository": repository, "listener": listener,
            "editable": listener in loaded.value("web.settings_edit"),
            "sections": _sections(loaded, leaves, schema, listener),
            "tables": [{"path": settings.toml_key(prefix), "entry": _node(schema, prefix)["additionalProperties"],
                        "names": names_} for prefix, _, names_ in tables]}
    if section is not None:
        body["section"] = section
    reads = None if readers is None else Reads(readers)
    stored = providers.stored_readings(state, now_) if readers is None else None
    if section in (None, "providers", "roles"):
        body["providers"] = _providers(loaded, [base, *merges.values()], now_, reads, stored)
    if section in (None, "roles"):
        body["roles"] = _roles(loaded, now_, reads, stored)
    return redact(body, secrets([base, *merges.values()]))
