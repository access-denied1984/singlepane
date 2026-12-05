"""`singlepane install`: the clone's HEAD as an installed version (core/versions.py), with and without pip, and the .pth
file that makes `import singlepane` work from anywhere."""
import argparse
import io
import os
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import pathinstall, versions  # noqa: E402

ID = ["-c", "user.name=t", "-c", "user.email=t@example.test"]


def git(cwd, *args):
    return subprocess.run(["git", *ID, "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class Home:
    """A clone, and every place `install` writes to, inside one temporary directory."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.clone, self.root, self.bin = tmp_path / "clone", tmp_path / "share", tmp_path / "bin"
        self.site, self.stale = tmp_path / "site", tmp_path / "stale"
        git(tmp_path, "init", "-q", "-b", "master", str(self.clone))
        (self.clone / "singlepane").mkdir()
        (self.clone / "singlepane" / "__init__.py").write_text("VERSION = 1\n")
        (self.clone / "singlepane" / "__main__.py").write_text("from . import VERSION\nprint('version', VERSION)\n")
        (self.clone / "plugins").mkdir()
        (self.clone / "gateway_hooks").mkdir()
        self.commit("one")
        monkeypatch.setattr(cli, "CLONE_DIR", self.clone)
        monkeypatch.setattr(versions, "default_root", lambda: self.root)
        monkeypatch.setattr(pathinstall, "user_bin", lambda: self.bin)
        monkeypatch.setattr(pathinstall, "site_dirs", lambda: (self.site, self.stale))
        monkeypatch.setattr(cli.command_names, "invoked", lambda *a, **k: "singlepane")

    def commit(self, text):
        (self.clone / "singlepane" / "__init__.py").write_text(f"VERSION = {len(text)}\n")
        git(self.clone, "add", "singlepane")
        git(self.clone, "commit", "-q", "--allow-empty", "-m", text)
        return git(self.clone, "rev-parse", "HEAD")

    def args(self, **given):
        return argparse.Namespace(**{"no_plugins": True, "plugins_dir": None, "from_worktree": True, **given})

    def run(self, **given):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.run_install(self.args(**given))
        return code, out.getvalue()


@pytest.fixture
def home(tmp_path, monkeypatch):
    return Home(tmp_path, monkeypatch)


def pip_calls(monkeypatch, record):
    """`subprocess.run` that records the pip calls and answers them with success; any other call really runs."""
    real = subprocess.run

    def run(argv, *args, **kwargs):
        if list(argv[1:3]) == ["-m", "pip"]:
            record.append(list(argv[3:]))
            return mock.Mock(returncode=0, stderr="", stdout="")
        return real(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)


def test_without_pip_the_first_install_makes_a_version_the_command_and_the_pth(home):
    with mock.patch.object(pathinstall, "have_pip", return_value=False):
        code, out = home.run()
    commit = git(home.clone, "rev-parse", "HEAD")
    assert code == 0 and "installed version" in out
    assert versions.current(home.root) == commit and versions.layout(home.root)["source"] == str(home.clone.resolve())
    assert (home.bin / "singlepane").resolve().parent.parent == (home.root / "versions" / commit).resolve()
    assert (home.site / pathinstall.PTH_NAME).read_text().strip() == str(home.root / "current" / "src")
    done = subprocess.run([str(home.bin / "singlepane")], capture_output=True, text=True, cwd=home.tmp)
    assert done.stdout.strip() == "version 3", done.stderr


def test_with_pip_it_removes_what_would_shadow_the_version_and_installs_nothing_editable(home, monkeypatch):
    calls = []
    pip_calls(monkeypatch, calls)
    with mock.patch.object(pathinstall, "have_pip", return_value=True), \
            mock.patch.object(pathinstall, "old_distribution_installed", return_value=True), \
            mock.patch.object(pathinstall, "installed_from", return_value=True):
        code, out = home.run()
    assert code == 0 and "installed version" in out
    assert calls == [["uninstall", "-y", pathinstall.OLD_DISTRIBUTION], ["uninstall", "-y", pathinstall.DISTRIBUTION]]
    assert versions.current(home.root) and (home.bin / "singlepane").is_symlink()
    assert (home.site / pathinstall.PTH_NAME).read_text().strip() == str(home.root / "current" / "src")


def test_with_pip_and_nothing_to_remove_it_runs_no_pip_at_all(home, monkeypatch):
    calls = []
    pip_calls(monkeypatch, calls)
    with mock.patch.object(pathinstall, "have_pip", return_value=True), \
            mock.patch.object(pathinstall, "old_distribution_installed", return_value=False), \
            mock.patch.object(pathinstall, "installed_from", return_value=False):
        assert home.run()[0] == 0
    assert calls == [] and versions.current(home.root)


def test_a_pip_uninstall_that_fails_stops_the_install(home, monkeypatch, capsys):
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **k: mock.Mock(returncode=1, stderr="boom", stdout="")
                        if list(argv[1:3]) == ["-m", "pip"] else real(argv, *a, **k))
    with mock.patch.object(pathinstall, "have_pip", return_value=True), \
            mock.patch.object(pathinstall, "old_distribution_installed", return_value=True):
        assert home.run()[0] == 1
    assert versions.current(home.root) is None and "boom" in capsys.readouterr().err


def test_a_second_run_changes_nothing(home):
    with mock.patch.object(pathinstall, "have_pip", return_value=False):
        home.run()
        before = {p: p.stat().st_mtime_ns for p in (home.site / pathinstall.PTH_NAME, home.root / "layout.json")}
        code, out = home.run()
    assert code == 0 and "unchanged" in out
    assert versions.pending(home.root) is None
    assert before[home.site / pathinstall.PTH_NAME] == (home.site / pathinstall.PTH_NAME).stat().st_mtime_ns


def test_a_later_run_installs_the_next_version_and_leaves_the_command_alone(home):
    with mock.patch.object(pathinstall, "have_pip", return_value=False):
        home.run()
        first = versions.current(home.root)
        later = home.commit("a later commit")
        code, out = home.run()
    assert code == 0 and versions.current(home.root) == first and versions.pending(home.root) == later
    assert "until singlepane is idle" in out and (home.root / "versions" / later).is_dir()


def test_the_plugins_and_hooks_are_linked_through_current(home):
    linked = []
    with mock.patch.object(pathinstall, "have_pip", return_value=False), \
            mock.patch.object(cli, "link_plugins", side_effect=lambda path: linked.append(("plugins", path)) or 0), \
            mock.patch.object(cli, "link_gateway_hooks", side_effect=lambda path: linked.append(("hooks", path)) or 0), \
            mock.patch.object(cli, "run_engine_setup", return_value=0):
        assert home.run(no_plugins=False)[0] == 0
    assert linked == [("plugins", str(home.root / "current" / "src" / "plugins")),
                      ("hooks", str(home.root / "current" / "src" / "gateway_hooks"))]


def test_no_plugins_links_nothing(home):
    with mock.patch.object(pathinstall, "have_pip", return_value=False), \
            mock.patch.object(cli, "link_plugins") as plugins:
        assert home.run(no_plugins=True)[0] == 0
    plugins.assert_not_called()


def test_a_python_installed_beside_a_stale_site_loses_the_old_pth(home):
    home.stale.mkdir()
    (home.stale / pathinstall.PTH_NAME).write_text("stale\n")
    with mock.patch.object(pathinstall, "have_pip", return_value=False):
        assert home.run()[0] == 0
    assert not (home.stale / pathinstall.PTH_NAME).exists()


def test_the_pth_makes_the_package_importable_outside_the_clone(home):
    with mock.patch.object(pathinstall, "have_pip", return_value=False):
        home.run()
    site = home.root / "usersite"
    site.mkdir()
    (site / pathinstall.PTH_NAME).write_text((home.site / pathinstall.PTH_NAME).read_text())
    done = subprocess.run([sys.executable, "-I", "-S", "-c", f"import site; site.addsitedir({str(site)!r}); import singlepane; print(singlepane.__file__)"],
                          capture_output=True, text=True, cwd=home.tmp)
    assert done.returncode == 0, done.stderr
    assert Path(done.stdout.strip()).resolve().is_relative_to((home.root / "current" / "src").resolve()), done.stdout


def test_a_worktree_is_refused_without_the_flag(home, capsys):
    tree = home.tmp / "repo" / ".worktrees" / "x"
    tree.mkdir(parents=True)
    (tree / ".git").write_text("gitdir: /nowhere\n")
    with mock.patch.object(cli, "CLONE_DIR", tree):
        assert cli.run_install(home.args(from_worktree=False)) == 1
    assert "main clone" in capsys.readouterr().err and versions.current(home.root) is None


def test_have_pip_asks_the_python():
    with mock.patch("singlepane.core.pathinstall.subprocess.run", return_value=mock.Mock(returncode=1)):
        assert pathinstall.have_pip("python3") is False
    with mock.patch("singlepane.core.pathinstall.subprocess.run", return_value=mock.Mock(returncode=0)):
        assert pathinstall.have_pip("python3") is True


def test_the_user_site_is_chosen_and_the_old_purelib_entry_removed(tmp_path):
    user, purelib = tmp_path / "user", tmp_path / "purelib"
    purelib.mkdir()
    (purelib / pathinstall.PTH_NAME).write_text("stale\n")
    changed = pathinstall.write_pth(tmp_path / "current" / "src", user, purelib)
    assert (user / pathinstall.PTH_NAME).read_text().strip() == str(tmp_path / "current" / "src")
    assert not (purelib / pathinstall.PTH_NAME).exists() and len(changed) == 2
    assert pathinstall.write_pth(tmp_path / "current" / "src", user, purelib) == []
