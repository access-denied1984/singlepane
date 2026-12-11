"""The harness command line."""
from . import shipped
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .common import versions, pathinstall
from .client import hooks as client_hooks, run_until
from .settings import names as command_names
from .ports import tracker


# ─── hooks ────────────────────────────────────────────────────────────────────
# Each hook is a module `vataga.common.<name>` that reads JSON from stdin
# and writes JSON to stdout.  `vataga hook board-done` runs a delivery sweep in
# the background (the sweep may take minutes, the hook must return at once).

HOOK_MODULES = tuple(client_hooks.HOOKS)


def run_hook(args):
    """Fire a client hook."""
    name = args.name
    if name not in HOOK_MODULES:
        print(f"harness: unknown hook {name!r}; known: {', '.join(HOOK_MODULES)}", file=sys.stderr)
        return 2
    return client_hooks.HOOKS[name](args.hook_args)


CLONE_DIR = Path(__file__).resolve().parent.parent
CLONE_PATHS = ("skills", "defaults", "plugins", "schemas", "docs")   # what `vataga path <name>` prints


def run_path(name):
    """The folder of the harness clone that holds `name` (skills, defaults, ...), so nothing outside hard-codes where
    the clone lives."""
    if name not in CLONE_PATHS:
        print(f"harness: no path {name!r}; known: {', '.join(CLONE_PATHS)}", file=sys.stderr)
        return 2
    print(CLONE_DIR / name)
    return 0


HERMES_PLUGINS = Path.home() / ".hermes" / "plugins"
HERMES_PROFILES = Path.home() / ".hermes" / "profiles"


def install_version(source, command, config=None):
    """Installs the HEAD of `source` as a version of vataga (`core/versions.py`). Nothing runs from an older
    version on the first install, so the new one becomes current at once; later it waits for the tick (or `update`).
    The command, the `.pth` file naming `current` and the paths that follow it are put in place. Returns
    `(commit, switched, first)`."""
    root = versions.default_root()
    first = versions.current(root) is None
    commit = versions.install(source, root, pathinstall.user_bin(), command, config=config)
    if first:
        versions.switch(root, commit, pathinstall.user_bin(), command)
    if versions.current(root):
        target, stale = pathinstall.site_dirs()
        pathinstall.write_pth(root / "current" / "src", target, stale)
    return commit, first, root


def run_install(args):
    """Install vataga as a version (`install_version`): the tree of the clone's HEAD with its own venv, the command
    a link through `current`, and the `.pth` file naming `current`. With pip, the distributions that would shadow it
    (the old `agent-harness`, an editable `vataga` of the clone) are removed first. Then link plugins."""
    clone_dir = CLONE_DIR
    if clone_dir.parent.name == ".worktrees" and (clone_dir / ".git").is_file() and not getattr(args, "from_worktree", False):
        print(f"harness: install from the main clone {clone_dir.parent.parent}, or pass --from-worktree", file=sys.stderr)
        return 1
    command = command_names.invoked()
    source = versions.source_of() if versions.own_version() else clone_dir      # run from a version: its clone
    if source is None or not (Path(source) / ".git").exists():
        print(f"{command}: no clone to install from (installed from {source or clone_dir}): run `{command} install` in the clone", file=sys.stderr)
        return 1
    if pathinstall.have_pip(sys.executable):
        stale = [name for name, present in ((pathinstall.OLD_DISTRIBUTION, pathinstall.old_distribution_installed()),
                                            (pathinstall.DISTRIBUTION, pathinstall.installed_from(source)))
                 if present]
        for name in stale:
            gone = subprocess.run([sys.executable, "-m", "pip", "uninstall", "-y", name],
                                  capture_output=True, text=True, timeout=120)
            if gone.returncode:
                print(f"{command}: pip uninstall {name} failed:\n{gone.stderr[-500:]}", file=sys.stderr)
                return 1
    try:
        commit, first, root = install_version(source, command, getattr(args, "config", None))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"{command}: version not installed: {getattr(error, 'stderr', None) or error}", file=sys.stderr)
        return 1
    if first:
        print(f"{command}: installed version {commit[:12]}")
    elif versions.pending(root):
        print(f"{command}: version {commit[:12]} installed; the command still runs {(versions.current(root) or '')[:12]} "
              "until `vataga update` switches it")
    else:
        print(f"{command}: version {commit[:12]} already installed, unchanged")
    if args.no_plugins:
        print("harness: skipping plugins (--no-plugins)")
        return 0
    # link plugins and hooks through `current`: they follow the version that runs, not a tree that is pruned later
    followed = root / "current" / "src" if versions.current(root) else None
    plugins = args.plugins_dir or str((followed or clone_dir) / "plugins")
    return (link_plugins(plugins)
            or run_engine_setup(argparse.Namespace(config=getattr(args, "config", str(command_names.default_path())), host="hermes")))


def run_update(args):
    """`vataga update`: installs the clone's HEAD as a version beside the running ones and makes it the one the command
    runs. A running daemon keeps the version it started from until it is restarted."""
    clone = Path(args.clone) if args.clone else versions.source_of() or Path(__file__).resolve().parent.parent
    if clone.parent.name == ".worktrees" and (clone / ".git").is_file():
        print(f"{command_names.invoked()}: update from the main clone {clone.parent.parent}, not from a worktree", file=sys.stderr)
        return 1
    command = command_names.invoked()
    try:
        commit, first, root = install_version(clone, command, getattr(args, "config", None))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"{command}: version not installed: {getattr(error, 'stderr', None) or error}", file=sys.stderr)
        return 1
    print(f"{command}: version {commit[:12]} installed")
    if versions.pending(root):
        versions.switch(root, commit, pathinstall.user_bin(), command)
        target, stale = pathinstall.site_dirs()
        pathinstall.write_pth(root / "current" / "src", target, stale)
        print(f"{command}: now runs version {commit[:12]}; restart the daemon to run it there too")
    return 0


def _link_or_rename(target, source):
    """Create a symlink at ``target`` → ``source``. If target exists as a real
    directory, rename it to ``<target>.pre-split`` first.  Existing symlinks are
    replaced in-place."""
    if target.is_dir() and not target.is_symlink():
        renamed = target.parent / (target.name + ".pre-split")
        target.rename(renamed)
    if target.exists() or target.is_symlink():
        target.unlink()
    os.symlink(str(source.resolve()), str(target))


def link_plugins(plugins_dir):
    """Link each plugin into ``~/.hermes/plugins/<name>/`` (plugin root) and every
    profile's ``~/.hermes/profiles/<name>/plugins/<name>/``.  Existing real
    directories are renamed to ``*.pre-split``."""
    src = Path(plugins_dir)
    if not src.is_dir():
        print(f"harness: plugins dir not found: {plugins_dir}", file=sys.stderr)
        return 1
    HERMES_PLUGINS.mkdir(parents=True, exist_ok=True)
    for plugin_name in sorted(os.listdir(src)):
        plugin_path = src / plugin_name
        if not plugin_path.is_dir():
            continue
        # Global link → plugin root (has plugin.yaml)
        target = HERMES_PLUGINS / plugin_name
        if plugin_path.is_dir():
            _link_or_rename(target, plugin_path)
            print(f"linked: {plugin_name} → {target}")
        # Profile links
        if HERMES_PROFILES.is_dir():
            for profile_dir in sorted(HERMES_PROFILES.iterdir()):
                if not profile_dir.is_dir():
                    continue
                if profile_dir.name.startswith("."):
                    continue
                profile_plugins = profile_dir / "plugins"
                profile_plugins.mkdir(parents=True, exist_ok=True)
                profile_target = profile_plugins / plugin_name
                _link_or_rename(profile_target, plugin_path)
                print(f"linked: {plugin_name} → {profile_target}")
    return 0


def main(argv=None):
    return run(argv)


def reference_of(args):
    """`(loaded settings, Ref)` of `args.reference` (`<repository>#<reference>`); `(None, None)` after saying why it is none."""
    from .engine import refs, settings
    repository = args.reference.rpartition("#")[0]
    try:
        loaded = settings.load(repository, args.config, shipped=shipped.DIR)
        return loaded, refs.parse(loaded, args.reference)
    except (settings.SettingsError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return None, None


def run_engine_facts(args):
    """`engine facts <repository>#<task> [--branch B]`: the facts the engine reads before a decision (read-only)."""
    from .engine import ports, settings
    from .ports.tracker import TrackerError
    from .engine import trackers
    loaded, ref = reference_of(args)
    if ref is None:
        return 2
    repository, number = ref.repository, int(ref.id)
    try:
        tracker, host = trackers.connect(loaded, repository)
        facts = ports.read_facts(tracker, host, number, args.branch, loaded.value(f"repositories.{repository}.base"))
        blockers = tracker.blockers(number)
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    task = facts.task
    print(f"task: #{task.number} {task.title} ({task.state}, status {task.status or 'none'})")
    print(f"blockers: {', '.join(f'#{n}' for n in blockers) or 'none'}")
    for key in ("head", "base", "pr", "checks", "closed"):
        value = getattr(facts, key)
        print(f"{key}: {'none' if value is None else value}")
    return 0


def run_engine_tracker(args):
    """`engine tracker <repository>#<task>`: the task list, the task and its blockers from the repository's tracker (read-only)."""
    from .engine import settings, trackers
    from .ports.tracker import TrackerError
    loaded, ref = reference_of(args)
    if ref is None:
        return 2
    repository, number = ref.repository, int(ref.id)
    try:
        found = trackers.probe(loaded, repository, number)
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    task = found.task
    entries = [(f"#{e.task.number} {e.task.title}" if e.kind == "task" else f"epic {e.epic.id} {e.epic.title}") for e in found.queue]
    print(f"queue: {', '.join(entries) or 'none'}")
    print(f"task: #{task.number} {task.title} ({task.state}, status {task.status or 'none'})")
    print(f"blockers: {', '.join(f'#{n}' for n in found.blockers) or 'none'}")
    return 0


def run_engine_step(args):
    """`engine step <repository>#<task>`: one step of the task's workflow, recorded in its journal."""
    from .engine import run as engine_run, settings
    from .ports.tracker import TrackerError
    loaded, ref = reference_of(args)
    if ref is None:
        return 2
    repository, number = ref.repository, int(ref.id)
    try:
        engine = engine_run.connect(loaded, repository)
        print(engine_run.render(engine_run.step(engine, ref)))
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def engine_of(args):
    """The engine of the reference `args.reference` (`<repository>#<reference>`) and its `Ref`; None and None on a bad one."""
    from .engine import run as engine_run
    loaded, ref = reference_of(args)
    if ref is None:
        return None, None
    return engine_run.connect(loaded, ref.repository), ref


def run_engine_answer(args):
    """`engine answer <reference> <option> [text]`: the owner's answer to the question of the reference, then one step."""
    from .engine import inbox, run as engine_run, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        from .engine import daemon
        if daemon.running(engine.state):        # the daemon moves the task on, under its queue
            qid = inbox.sole_qid(ref.text(), inbox.journal_of(engine, ref).read())
            if qid is None:
                raise inbox.AnswerError(f"nothing is asked of the owner on {args.reference}")
            inbox.answer_qid(engine, qid, args.option, args.text)
            print(f"answered {args.reference}: the daemon moves it on")
        else:
            print(engine_run.render(inbox.answer(engine, ref, args.option, args.text)))
    except inbox.AnswerError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_finding(args):
    """`engine finding add <repository> <file:line> --seen T --why T`: enter a finding once; the daemon starts its workflow."""
    from .engine import findings, run as engine_run, settings
    from .ports.tracker import TrackerError
    try:
        loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
        finding = findings.make(args.location, args.seen, args.why)
        findings.workflow_of(loaded, args.repository)      # refused before anything is connected
        ref, entered = findings.enter(engine_run.connect(loaded, args.repository), finding)
    except ValueError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print(f"{'entered' if entered else 'already entered'} {ref.text()}")
    return 0


def run_engine_repin(args):
    """`engine repin <reference>`: move a task that is asking to the scheme the settings hold now (refused when its recorded path does not hold)."""
    from .engine import inbox, repin, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        found = repin.repin(engine, ref)
        print(f"repinned {args.reference} to {found['hash']}" if found["differs"] else f"{args.reference} is already on {found['hash']}")
    except inbox.AnswerError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_chat(args):
    """`engine chat <reference>`: the agent session of the reference's last role, in the chosen adapter's CLI."""
    from .engine import inbox, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        argv, env, folder = inbox.chat_command(engine, ref)
    except inbox.AnswerError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    except (settings.SettingsError, TrackerError, OSError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return subprocess.run(argv, env={**os.environ, **env}, cwd=folder if folder and os.path.isdir(folder) else None).returncode


def engines_of(args):
    """`(loaded settings, state folder, {repository: engine})` of the machine's served repositories."""
    from .engine import daemon, journal
    found = daemon.Daemon(args.config, log=lambda text: print(text, file=sys.stderr))
    return found.loaded, found.state if found.state is not None else journal.state_root(), found.engines()


def running_refs(loaded, state, engines):
    """The references with a started process (agent or check) not finished, whose round runs and has no stop recorded, in journal order."""
    from .engine import refs, run
    from .engine.inbox import last_ended
    from .engine.journal import Journal
    found = []
    for repository, name in Journal.all(state):
        engine = engines.get(repository)
        if engine is None:
            continue
        try:
            ref = refs.of_name(loaded, repository, name)
        except ValueError:
            continue
        entries = Journal(repository, name, state).read()
        live = entries[last_ended(entries) + 1:]
        if run.runs_something(engine, ref) and run.running_handles(live) and not run.stopping_of(entries):
            found.append(ref)
    return found


def owner_action(engine, ref, path, direct, doing):
    """An owner's action on a task: `POST path` to the running daemon's local listener, else `direct(engine, ref)` on the state."""
    from .engine import api, daemon
    if daemon.running(engine.state):
        try:
            api.ask_local(engine.loaded, path, {"ref": ref.text()})
            return
        except api.LocalRefused:
            raise
        except OSError as error:
            print(f"engine: the daemon is running but does not answer ({error}): {doing} {ref.text()} on the state", file=sys.stderr)
    direct(engine, ref)


def run_engine_restart(args):
    """`engine restart <reference>`: the owner starts a task that ended by their stop again, through the running daemon's local listener,
    else `inbox.restart_task` on the state. Exit 1 naming the reference when its last round did not end by the stop."""
    from .engine import api, inbox, settings
    from .ports.tracker import TrackerError
    try:
        engine, ref = engine_of(args)
        if engine is None:
            return 2
        try:
            owner_action(engine, ref, "/api/task/restart", inbox.restart_task, "restarting")
        except (inbox.AnswerError, api.LocalRefused) as error:
            print(f"engine: {ref.text()}: {error}", file=sys.stderr)
            return 1
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print(f"restarted {ref.text()}")
    return 0


def run_engine_stop(args):
    """`engine stop <reference>` / `engine stop --all`: the owner's stop of a running task, through the running daemon's local listener, else
    `inbox.stop_task` on the state. One line per stopped reference; exit 1 naming the reference on a refusal."""
    from .engine import api, inbox, settings
    from .ports.tracker import TrackerError
    if bool(args.reference) == bool(args.all):
        print("engine: name one reference, or --all", file=sys.stderr)
        return 2
    code = 0
    try:
        if args.all:
            loaded, state, engines = engines_of(args)
            wanted = [(engines[ref.repository], ref) for ref in running_refs(loaded, state, engines)]
        else:
            engine, ref = engine_of(args)
            if engine is None:
                return 2
            wanted = [(engine, ref)]
        for engine, ref in wanted:
            try:
                owner_action(engine, ref, "/api/task/stop", inbox.stop_task, "stopping")
            except (inbox.AnswerError, api.LocalRefused) as error:
                print(f"engine: {ref.text()}: {error}", file=sys.stderr)
                code = 1
                continue
            print(f"stopped {ref.text()}")
    except (settings.SettingsError, TrackerError, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return code


def run_engine_daemon(args):
    """`engine daemon`: keep the queue, notice changes and move workflows on, in the foreground until stopped."""
    from .engine import daemon, settings
    from .ports.tracker import TrackerError
    try:
        return daemon.run_daemon(args.config)
    except daemon.AlreadyRunning as error:
        print(error, file=sys.stderr)
        return 1
    except (settings.SettingsError, TrackerError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_funnel(args):
    """`engine funnel on|off|status`: the Tailscale Funnel in front of the public listener."""
    from .engine import funnel, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        command = funnel.argv(args.funnel_action, loaded)
        done = funnel.execute(command)
    except (settings.SettingsError, OSError, subprocess.SubprocessError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print((done.stdout or "").rstrip())
    if done.returncode:
        print((done.stderr or "").rstrip(), file=sys.stderr)
        return done.returncode
    if args.funnel_action != "status" and loaded.value("funnel.enabled") != (args.funnel_action == "on"):
        print(f"note: the daemon sets the Funnel from funnel.enabled at its start; set funnel.enabled = "
              f"{str(args.funnel_action == 'on').lower()} in {loaded.files[settings.MACHINE]} to keep this", file=sys.stderr)
    return 0


def run_engine_adapter(args):
    """`engine adapter check <name> --repository <r>`: every method of the ports the adapter serves, one line each (exit 1 on a failure)."""
    from .engine import adapter_check, settings
    try:
        loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
        lines = adapter_check.check(loaded, args.name, args.repository, args.task, args.pr, args.write)
    except adapter_check.Refused as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    for one in lines:
        print(f"{one.port}.{one.method}: {one.outcome}" + (f" ({one.detail})" if one.detail else ""))
    return 1 if any(one.outcome == adapter_check.FAILED for one in lines) else 0


def run_engine_tools(args):
    """`engine tools check`: one line per adapter and tool, `ready` or `not ready: <install>` (exit 1 when one is not ready)."""
    from .engine import journal, settings, tools
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
    except settings.SettingsError as error:
        print(f"engine: {error}", file=sys.stderr)
        return 2
    state, code = journal.state_root(), 0
    for adapter, tool in tools.configured(loaded):
        if tools.ready(loaded, adapter, tool, time.time(), state):
            print(f"{adapter}/{tool}: ready")
        else:
            code = 1
            print(f"{adapter}/{tool}: not ready: {tools.install(loaded, adapter, tool)}")
    return code


def run_engine_webhook(args):
    """`engine webhook on|off|status <repository>`: the repository's webhook on its code host (the owner's command; the daemon never runs it).
    `on` also sets `repositories.<name>.webhooks.<provider>` in the machine's engine.toml, `off` resets it."""
    from .engine import machine_file, settings, webhooks
    from .engine.adapters import github
    try:
        loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
        provider = webhooks.provider_of(loaded, args.repository)
        if provider is None:
            print(f"engine: repositories.{args.repository}.code_host is {loaded.repository_value(args.repository, 'code_host')!r}, which has no webhooks",
                  file=sys.stderr)
            return 1
        url = webhooks.url_of(loaded, provider)
        if url is None:
            print("engine: web.api_url (the Funnel URL, machine layer) is not set: the host has nowhere to deliver", file=sys.stderr)
            return 1
        http, slug = webhooks.connect(loaded, args.repository), webhooks.PROVIDERS[provider].slug_of(loaded, args.repository)
        key = f"webhooks.{provider}"
        if args.webhook_action == "status":
            found = webhooks.status(http, slug, url, provider)
            print(f"{slug}: " + ("no webhook to " + url if found is None else
                                f"webhook {found['id']} to {url}, {'active' if found['active'] else 'inactive'}, "
                                f"{'events as shipped' if found['current'] else 'events or settings differ: run `on`'} ({', '.join(found['events'])})"))
            print(f"repositories.{args.repository}.{key} = {str(loaded.repository_value(args.repository, key)).lower()}")
            return 0
        if args.webhook_action == "on":
            print(f"{slug}: webhook {webhooks.on(http, slug, url, webhooks.secret(loaded), provider)} ({url})")
        else:
            print(f"{slug}: webhook {webhooks.off(http, slug, url, provider)} ({url})")
        wanted = args.webhook_action == "on"
        if loaded.repository_value(args.repository, key) != wanted:
            file = settings.engine_file(loaded.files[settings.MACHINE])
            keys = ("repositories", args.repository, "webhooks", provider)
            machine_file.transaction(file, machine_file.read(file)[1], lambda text: machine_file.apply(text, [machine_file.Change(keys, wanted)]))
            print(f"set repositories.{args.repository}.{key} = {str(wanted).lower()} in {file}")
    except (settings.SettingsError, machine_file.Stale, machine_file.Unsupported, OSError, github.GitHubError, tracker.TrackerError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    return 0


def run_machine_join(args):
    """`machine join <hub_url> <code> [--name N]`: trade the hub's one-time code for this machine's token (written 0600 to `hub.token_file`;
    a token file that exists is never replaced) and set `hub.url` and `machine.name` in the machine's engine.toml."""
    import urllib.error
    import urllib.request
    from .engine import machine_file, settings
    url = args.hub_url.rstrip("/")
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        if loaded.value("hub.url"):
            print(f"machine: this machine already joined {loaded.value('hub.url')}: remove hub.url from its engine.toml first", file=sys.stderr)
            return 1
        name = args.name or settings.machine_name(loaded)
        settings.load(None, args.config, machine_text=machine_file.apply("", [machine_file.Change(("hub", "url"), url), machine_file.Change(("machine", "name"), name)]), shipped=shipped.DIR)
    except (settings.SettingsError, machine_file.Unsupported, OSError) as error:
        print(f"machine: {error}", file=sys.stderr)
        return 1
    token_file, file = settings.path_of(loaded, "hub.token_file", args.config), settings.engine_file(args.config)
    if token_file.exists() and token_file.read_text().strip():
        print(f"machine: {token_file} already holds a token; the hub's new one would not replace it (remove the file to join again)", file=sys.stderr)
        return 1
    request = urllib.request.Request(f"{url}/api/hub/join", data=json.dumps({"code": args.code, "machine": name}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            token = json.loads(answer.read())["token"]
    except urllib.error.HTTPError as error:
        try:
            why = json.loads(error.read()).get("error", "")
        except ValueError:
            why = ""
        print(f"machine: the hub refused ({error.code}{': ' + why if why else ''})", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as error:
        print(f"machine: the hub did not answer: {error}", file=sys.stderr)
        return 1
    try:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(token + "\n")
    except OSError as error:
        print(f"machine: the hub issued a token but {token_file} cannot be written ({error}); revoke {name} on the hub and join again", file=sys.stderr)
        return 1
    try:
        machine_file.transaction(file, machine_file.read(file)[1], lambda text: machine_file.apply(
            text, [machine_file.Change(("hub", "url"), url), machine_file.Change(("machine", "name"), name)]))
    except (machine_file.Stale, machine_file.Unsupported, OSError) as error:
        print(f"machine: joined as {name}, token in {token_file}, but {file} was not changed ({error}): set hub.url = \"{url}\" and machine.name = \"{name}\" there", file=sys.stderr)
        return 1
    print(f"joined {url} as {name}; token in {token_file}; hub.url and machine.name set in {file}")
    return 0


def run_machine_list(args):
    """`machine list`: the machines the local daemon (a hub) knows, from its local API."""
    from .engine import api, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        rows = api.ask_local(loaded, "/api/machines")
    except (settings.SettingsError, OSError) as error:
        print(f"machine: {error}", file=sys.stderr)
        return 1
    for row in rows:
        print(f"{row['name']}{' (hub)' if row['hub'] else ''}\t{'online' if row['online'] else 'offline'}\t"
              f"slots {row['slots']['free']}/{row['slots']['total']}\t{len(row['leases'])} tasks\t{row['last_seen'] or 'never seen'}")
    return 0


def run_engine_open(args):
    """`engine open`: the standalone window, the default browser at the local listener with the token in the fragment."""
    from .engine import api, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        url = f"http://{api.HOST}:{loaded.value('api.port')}/#auth={api.token(loaded)}"
    except (settings.SettingsError, OSError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.run([opener, url], check=True)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"engine: could not run {opener}: {error}", file=sys.stderr)
        return 1
    return 0


def run_engine_endpoint(args):
    """`engine endpoint --json`: where the local API is and which file holds its token (never the token itself)."""
    from .engine import settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        print(json.dumps({"api": f"http://127.0.0.1:{loaded.value('api.port')}",
                          "token_file": str(Path(loaded.value("api.token_file")).expanduser()),
                          "answer_wait": loaded.value("inbox.answer_wait")}))      # how long the API may hold an answer
    except (settings.SettingsError, OSError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


def run_engine_install(args):
    """`engine install`: write the user systemd unit `vataga-engine.service`; nothing is enabled or started."""
    from .engine import daemon
    file = daemon.install(args.config, args.unit_dir)
    print(f"wrote {file}\nstart it with: systemctl --user daemon-reload && systemctl --user enable --now {daemon.UNIT}")
    return 0


def run_engine_setup(args):
    """`engine setup --host hermes`: `telegram.via = "hermes"` into the machine's engine.toml, only when the file does not set
    `telegram.via` yet; an explicit value is never overwritten."""
    import tomllib
    from .engine import machine_file, settings
    try:
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
        file = settings.engine_file(args.config)
        try:
            present = "via" in tomllib.loads(file.read_text()).get("telegram", {})
        except FileNotFoundError:
            present = False
        if present:
            print(f"engine: telegram.via is set in {file}: left as it is")
            return 0
        machine_file.set_values(file, {"via": args.host}, loaded.value("api.edit_retries"), table="telegram")
    except (settings.SettingsError, machine_file.Busy, machine_file.Unsupported, OSError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print(f"engine: telegram.via = {args.host!r} written to {file}")
    return 0


def run_engine_lists(args):
    """`engine tasks|queue|inbox|report`: the running daemon's local API answers; with none (or none that answers), the lists are built
    from the journals and `<state>/daemon/facts.json` (with the time of the last read). Neither asks the tracker or the code host."""
    from .engine import api, daemon, inbox, journal, settings, store, take
    from .engine import run as engine_run
    from .engine.daemon import Row
    from .ports.tracker import TrackerError
    try:
        found = daemon.Daemon(args.config, log=lambda text: print(text, file=sys.stderr))
        asked = None
        if daemon.running(found.state):
            path = {"tasks": "/api/tasks", "queue": "/api/queue", "inbox": "/api/inbox",
                    "report": "/api/report" + (f"?week={week}" if (week := getattr(args, "week", None)) else "")}[args.action]
            try:
                asked = api.ask_local(found.loaded, path)
            except OSError as error:
                print(f"engine: the daemon is running but does not answer ({error}): listing from the files", file=sys.stderr)
        if asked is not None:
            tasks = lambda rows: [Row(r["ref"], r["title"], r["step"], r["state"], r["since"] or "", r["last_output"] or "", r["pr"] or "none",
                                      r["workflow"], r["id"], r["number"]) for r in rows]
            if args.action == "tasks":
                lines = daemon.render_tasks(tasks(asked))
            elif args.action == "queue":
                lines = daemon.render_queue(found.loaded, tasks(asked["tasks"]), asked)
            elif args.action == "inbox":
                lines = inbox.render([inbox.Item(i["ref"], i["id"], i["title"], i["step"], i["options"], i["pr"], i["output"] or "", i["head"],
                                                 i["workflow"], i["number"], branch=i["branch"] or "", qid=i["qid"]) for i in asked]) or ["the inbox is empty"]
            else:
                lines = json.dumps(asked, indent=2).splitlines()
        else:
            state = found.state if found.state is not None else journal.state_root()
            facts = store.load(state).references
            lines = [f"last read: {store.read_time(facts)} (from {store.path_of(state)}; no daemon answers)"]
            if args.action in ("tasks", "queue"):
                rows = daemon.task_rows(found.loaded, found.engines(), state, facts)
                lines += (daemon.render_queue(found.loaded, rows, take.report(found.loaded, found.engines(), store.load(state).queues))
                          if args.action == "queue" else daemon.render_tasks(rows))
            elif args.action == "inbox":
                engines = {}

                def engine_of_repository(repository):
                    if repository not in engines:
                        try:
                            engines[repository] = engine_run.connect(settings.load(repository, args.config, shipped=shipped.DIR), repository)
                        except (settings.SettingsError, TrackerError, OSError, ValueError) as error:
                            print(f"engine: {repository}: {error}", file=sys.stderr)
                            engines[repository] = None
                    return engines[repository]
                lines += inbox.render(inbox.listing(state, engine_of_repository, facts.get)) or ["the inbox is empty"]
            else:
                status, body = api.weekly(found.loaded, state, facts, getattr(args, "week", None))
                if status != 200:
                    print(f"engine: {body['error']}", file=sys.stderr)
                    return 1
                lines += json.dumps(body, indent=2).splitlines()
    except (settings.SettingsError, TrackerError, OSError, ValueError) as error:
        print(f"engine: {error}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def run_engine_command(args):
    """`engine role-probe`, `engine settings show`, `engine facts` and `engine step`: all read the engine's layered settings."""
    from .engine import probe, settings
    try:
        if args.action == "facts":
            return run_engine_facts(args)
        if args.action == "tracker":
            return run_engine_tracker(args)
        if args.action == "step":
            return run_engine_step(args)
        if args.action == "daemon":
            return run_engine_daemon(args)
        if args.action == "install":
            return run_engine_install(args)
        if args.action == "open":
            return run_engine_open(args)
        if args.action == "endpoint":
            return run_engine_endpoint(args)
        if args.action == "funnel":
            return run_engine_funnel(args)
        if args.action == "webhook":
            return run_engine_webhook(args)
        if args.action == "adapter":
            return run_engine_adapter(args)
        if args.action == "tools":
            return run_engine_tools(args)
        if args.action == "setup":
            return run_engine_setup(args)
        if args.action in ("queue", "tasks", "inbox", "report"):
            return run_engine_lists(args)
        if args.action == "answer":
            return run_engine_answer(args)
        if args.action == "repin":
            return run_engine_repin(args)
        if args.action == "stop":
            return run_engine_stop(args)
        if args.action == "restart":
            return run_engine_restart(args)
        if args.action == "finding":
            return run_engine_finding(args)
        if args.action == "chat":
            return run_engine_chat(args)
        if args.action == "providers":
            from .engine import providers
            loaded = settings.load(args.repository, args.config, shipped=shipped.DIR)
            from .engine.journal import state_root
            return providers.report([args.role] if args.role else loaded.names("roles"), loaded, state=state_root())
        if args.action == "settings":
            print("\n".join(settings.load(args.repository, args.config, shipped=shipped.DIR).lines()))
            return 0
        if args.action == "scheme":
            from .engine import scheme_cli
            loaded_for = lambda repository: settings.load(repository, args.config, shipped=shipped.DIR)
            if args.scheme_action == "check":
                return scheme_cli.check(loaded_for, args.repository, sys.stdout)
            return scheme_cli.show(loaded_for, args.repository, args.workflow, sys.stdout)
        loaded = settings.load(None, args.config, shipped=shipped.DIR)
    except settings.SettingsError as error:
        print(f"engine: {error}", file=sys.stderr)
        if args.action == "scheme":
            print(f"path={error.path} key={error.key} repository={error.repository or args.repository}", file=sys.stderr)
        return 2
    provider, _, name = args.model.partition(":")
    if not name:
        print(f"engine: --model is provider:model, not {args.model!r}", file=sys.stderr)
        return 2
    if args.role not in loaded.names("roles"):
        print(f"engine: no role {args.role!r} in the settings (known: {', '.join(loaded.names('roles'))})", file=sys.stderr)
        return 2
    if provider not in loaded.names("providers"):
        print(f"engine: no provider {provider!r} in the settings (known: {', '.join(loaded.names('providers'))})", file=sys.stderr)
        return 2
    return probe.run(args.role, args.model, args.folder, loaded, effort=args.effort)


def run(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["run-until"]:
        return run_until.main(argv[1:])   # its own options, a command after `--`
    if argv[:1] == ["hook"] and len(argv) > 1 and not argv[1].startswith("-"):
        name = argv[1]
        if name not in HOOK_MODULES:
            print(f"harness: unknown hook {name!r}; known: {', '.join(HOOK_MODULES)}", file=sys.stderr)
            return 2
        if name in client_hooks.HOOKS:
            return client_hooks.HOOKS[name](argv[2:])   # a hook needs no machine config
    parser = argparse.ArgumentParser(prog=command_names.invoked(), description="Runs tracker tasks as agent roles under the subscription limits.")
    parser.add_argument("--config", default=str(command_names.default_path()), help="machine config (TOML)")
    commands = parser.add_subparsers(dest="command", required=True)
    path = commands.add_parser("path", help="print the folder of the harness clone that holds the named files")
    path.add_argument("name", help=f"one of: {', '.join(CLONE_PATHS)}")
    eng = commands.add_parser("engine", help="the engine's own commands")
    eng_actions = eng.add_subparsers(dest="action", required=True)
    probe = eng_actions.add_parser("role-probe", help="run one role once as an agent in a folder and print its verdict and session")
    probe.add_argument("--role", required=True)
    probe.add_argument("--model", required=True, metavar="PROVIDER:MODEL")
    probe.add_argument("--folder", required=True)
    probe.add_argument("--effort", default=None, help="reasoning effort (default: the role's setting, else medium)")
    eng_facts = eng_actions.add_parser("facts", help="read the facts of a task and its PR from GitHub (read-only)")
    eng_facts.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_facts.add_argument("--branch", default=None, help="the task's branch: its PR, head and checks are read too")
    eng_tracker = eng_actions.add_parser("tracker", help="read the task list, a task and its blockers from the repository's tracker, a plugin's too (read-only)")
    eng_tracker.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_step = eng_actions.add_parser("step", help="read the facts and the journal, decide, do one step of the task and record it")
    eng_step.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_actions.add_parser("daemon", help="keep the queue, notice changes and move workflows on (foreground; the unit runs this)")
    eng_funnel = eng_actions.add_parser("funnel", help="the Tailscale Funnel in front of the public listener: on, off or status")
    eng_funnel.add_argument("funnel_action", choices=["on", "off", "status"])
    eng_adapter = eng_actions.add_parser("adapter", help="an adapter program (adapters.<name>) against the ports it serves")
    eng_adapter.add_argument("adapter_action", choices=["check"])
    eng_adapter.add_argument("name")
    eng_adapter.add_argument("--repository", required=True)
    eng_adapter.add_argument("--task", type=int, default=None, help="the task the reads use (default: the first of the queue)")
    eng_adapter.add_argument("--pr", type=int, default=None, help="the pull request the reads use (default: the first open one)")
    eng_adapter.add_argument("--write", action="store_true", help="in a sandbox repository: split the task, set the child's status, close it")
    eng_tools = eng_actions.add_parser("tools", help="the tools the agent adapters give a role (agents.<a>.tools)")
    eng_tools.add_argument("tools_action", choices=["check"])
    eng_webhook = eng_actions.add_parser("webhook", help="the repository's webhook on its code host that wakes the daemon: on, off or status")
    eng_webhook.add_argument("webhook_action", choices=["on", "off", "status"])
    eng_webhook.add_argument("repository")
    eng_setup = eng_actions.add_parser("setup", help="set up the engine for the agent host that runs it: telegram.via in the machine's engine.toml, only when it is not set there")
    eng_setup.add_argument("--host", required=True, choices=["hermes"])
    eng_endpoint = eng_actions.add_parser("endpoint", help="print where the local API is and the token file's path, as JSON (never the token)")
    eng_endpoint.add_argument("--json", action="store_true", help="accepted for symmetry: the output is always JSON")
    eng_actions.add_parser("open", help="open the page in the default browser, signed in to the local daemon")
    eng_install = eng_actions.add_parser("install", help="write the user systemd unit vataga-engine.service (nothing is started)")
    eng_install.add_argument("--unit-dir", default=None, help="where to write it (default: ~/.config/systemd/user)")
    eng_actions.add_parser("queue", help="the queue: mode, parallel and the tasks in the owner's order")
    eng_actions.add_parser("tasks", help="each task: its step, since when, the last agent output, its PR")
    eng_actions.add_parser("inbox", help="what the engine asks of the owner: task, step, question, options, PR, last output")
    eng_actions.add_parser("report", help="the week's merges, ends, rounds and owner answers").add_argument("--week", default=None, help="YYYY-Www (default: this week)")
    eng_answer = eng_actions.add_parser("answer", help="answer a task's question, then run one step of it")
    eng_answer.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_answer.add_argument("option")
    eng_answer.add_argument("text", nargs="?", default=None, help="a text for the worker or the record")
    eng_repin = eng_actions.add_parser("repin", help="move a task that is asking to the scheme the settings hold now")
    eng_repin.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_stop = eng_actions.add_parser("stop", help="stop a task's running agent or check (or every running one with --all)")
    eng_stop.add_argument("reference", nargs="?", default=None, metavar="REPOSITORY#TASK")
    eng_stop.add_argument("--all", action="store_true", help="every reference with a running agent or check")
    eng_restart = eng_actions.add_parser("restart", help="start a task that ended by the owner's stop again, from its first node")
    eng_restart.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_finding = eng_actions.add_parser("finding", help="findings: add one (`finding add`), entered once; the workflow of the settings starts on it")
    eng_finding.add_argument("finding_action", choices=["add"])
    eng_finding.add_argument("repository")
    eng_finding.add_argument("location", metavar="FILE:LINE")
    eng_finding.add_argument("--seen", required=True, help="what was seen")
    eng_finding.add_argument("--why", required=True, help="why it looks wrong")
    eng_chat = eng_actions.add_parser("chat", help="open the agent session of a task in Hermes")
    eng_chat.add_argument("reference", metavar="REPOSITORY#TASK")
    eng_providers = eng_actions.add_parser("providers", help="for each role, which model is within its provider's limits (read-only)")
    eng_providers.add_argument("--role", default=None, help="one role (default: every role)")
    eng_providers.add_argument("--repository", default=None, help="the settings repository's layer to read too")
    eng_settings = eng_actions.add_parser("settings", help="the engine's settings")
    eng_settings.add_argument("settings_action", choices=["show"], help="show: every value with its layer")
    eng_settings.add_argument("repository")
    eng_scheme = eng_actions.add_parser("scheme", help="the schemes of a repository's workflows: check (counts, facts, host needs, warnings) or show (edges with their layer)")
    eng_scheme.add_argument("scheme_action", choices=["check", "show"])
    eng_scheme.add_argument("repository")
    eng_scheme.add_argument("workflow", nargs="?", default=None, help="show: the workflow")
    hook = commands.add_parser("hook", help="fire a client or board hook (JSON on stdin)")
    hook.add_argument("name", help="the hook: board-done, " + ", ".join(client_hooks.HOOKS))
    hook.add_argument("hook_args", nargs="*", help="the hook's own arguments")
    commands.add_parser("run-until", help="run a long action until its first decisive outcome", add_help=False)
    install = commands.add_parser("install", help="install the harness package and link plugins into ~/.hermes/plugins/ and every profile")
    install.add_argument("--no-plugins", action="store_true",
                         help="only install the harness package, skip plugin linking")
    install.add_argument("--from-worktree", action="store_true",
                         help="allow installation from a worktree instead of the main clone")
    install.add_argument("--plugins-dir", default=None,
                         help="path to the plugins source directory (default: ../plugins in the harness clone)")
    machine = commands.add_parser("machine", help="the fleet: join a hub, list the machines of this hub")
    machine_actions = machine.add_subparsers(dest="machine_action", required=True)
    machine_join = machine_actions.add_parser("join", help="join a hub with its one-time code: the token, hub.url and machine.name are written here")
    machine_join.add_argument("hub_url")
    machine_join.add_argument("code")
    machine_join.add_argument("--name", default=None, help="this machine's name (default: machine.name, else the host name)")
    machine_actions.add_parser("list", help="the machines of this hub (the local daemon answers)")
    update = commands.add_parser("update", help="install the clone's HEAD as a version of vataga beside the running ones and switch to it")
    update.add_argument("--clone", default=None, help="the clone to install from (default: the one the installed versions came from)")
    args = parser.parse_args(argv)
    if args.command == "engine":
        return run_engine_command(args)
    if args.command == "machine":
        return run_machine_join(args) if args.machine_action == "join" else run_machine_list(args)
    if args.command == "hook":
        return run_hook(args)
    if args.command == "path":
        return run_path(args.name)
    if args.command == "install":
        return run_install(args)
    if args.command == "update":
        return run_update(args)
    return 0
