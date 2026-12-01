#!/usr/bin/env python3
"""Tests for ``harness hook board-done`` and ``harness install`` (CLI subcommands).

Covers:
* board_done returns ``{}`` and starts ``harness tick`` in the background
* board_done lock prevents a second sweep while the first is running
* install links the plugin ROOT (not a subfolder) into ``~/.hermes/plugins/``
  and every profile; existing real directories are renamed to ``*.pre-split``;
  existing symlinks are relinked; pip targets the correct clone dir.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKTREE = Path(__file__).resolve().parent.parent
HARNESS_MODULE = str(WORKTREE / "agent_harness")


class BoardDoneHook(unittest.TestCase):
    """``harness hook board-done`` → ``run_board_done()``: returns {}, starts sweep."""

    def setUp(self):
        log = Path(tempfile.mkdtemp(prefix="harness-hook-log-"))
        self.addCleanup(shutil.rmtree, log, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {"HARNESS_SWEEP_LOG": str(log / "sweep.log")})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("HARNESS_SWEEP", None)

    def test_board_done_returns_empty_json(self):
        """run_board_done returns 0 and prints {} to stdout."""
        tmp = Path(tempfile.mkdtemp(prefix="harness-hook-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        lock_path = tmp / "sweep.lock"
        with mock.patch("agent_harness.cli._sweep_lock_path", return_value=lock_path), \
                mock.patch("agent_harness.cli.subprocess.Popen"):
            from agent_harness.cli import run_board_done
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = run_board_done()
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(buf.getvalue().strip()), {})

    def test_board_done_starts_sweep(self):
        """The sweep child is ``harness tick --lock-fd <fd>`` via pass_fds."""
        tmp = Path(tempfile.mkdtemp(prefix="harness-hook-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        lock_path = tmp / "sweep.lock"
        with mock.patch("agent_harness.cli._sweep_lock_path", return_value=lock_path), \
                mock.patch("agent_harness.cli.subprocess.Popen") as Popen:
            from agent_harness.cli import run_board_done
            run_board_done()
            Popen.assert_called_once()
            argv = Popen.call_args.args[0]
            self.assertEqual(argv[:4],
                             [sys.executable, "-m", "agent_harness", "tick"][0:4])
            # --lock-fd must be present and point to the fd number.
            self.assertIn("--lock-fd", argv)
            # pass_fds must contain the lock fd number.
            self.assertIn("pass_fds", Popen.call_args.kwargs)
            fds = Popen.call_args.kwargs["pass_fds"]
            self.assertIsInstance(fds, tuple)
            self.assertTrue(len(fds) >= 1, "pass_fds must contain the lock fd")

    def test_existing_unlocked_file_starts_sweep(self):
        from agent_harness.cli import run_board_done

        with tempfile.TemporaryDirectory(prefix="harness-hook-test-") as tmp:
            lock_path = Path(tmp) / "sweep.lock"
            lock_path.touch()
            with mock.patch("agent_harness.cli._sweep_lock_path", return_value=lock_path), \
                    mock.patch("agent_harness.cli.subprocess.Popen") as popen:
                self.assertEqual(run_board_done(), 0)
                popen.assert_called_once()
                argv = popen.call_args.args[0]
                fds = popen.call_args.kwargs["pass_fds"]
                self.assertEqual(argv, [sys.executable, "-m", "agent_harness", "tick",
                                        "--lock-fd", str(fds[0])])
                self.assertEqual(len(fds), 1)

    def test_lock_path_is_fixed(self):
        """The lock is under ~/.local/state/harness/, not a temp dir."""
        # Import the real function directly (no patch).
        from agent_harness.cli import _sweep_lock_path
        lock = _sweep_lock_path()
        self.assertIn(".local", str(lock))
        self.assertIn("state", str(lock))
        self.assertIn("harness", str(lock))
        self.assertEqual(lock.name, "sweep.lock")


class BoardDoneLockContention(unittest.TestCase):
    """Real behavioural lock contention test."""

    def setUp(self):
        log = Path(tempfile.mkdtemp(prefix="harness-hook-log-"))
        self.addCleanup(shutil.rmtree, log, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {"HARNESS_SWEEP_LOG": str(log / "sweep.log")})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("HARNESS_SWEEP", None)

    def test_live_child_holds_lock_until_exit(self):
        from agent_harness.cli import run_board_done

        real_popen = subprocess.Popen
        with tempfile.TemporaryDirectory(prefix="harness-lock-test-") as tmp:
            lock_path = Path(tmp) / "sweep.lock"
            child = None

            def start_child(argv, **kwargs):
                nonlocal child
                fd, = kwargs["pass_fds"]
                self.assertEqual(argv, [sys.executable, "-m", "agent_harness", "tick",
                                        "--lock-fd", str(fd)])
                script = ("import fcntl, sys; "
                          "fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB); "
                          "print('ready', flush=True); sys.stdin.read()")
                child = real_popen([sys.executable, "-c", script, str(fd)],
                                   pass_fds=(fd,), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
                return child

            try:
                with mock.patch("agent_harness.cli._sweep_lock_path", return_value=lock_path), \
                        mock.patch("agent_harness.cli.subprocess.Popen", side_effect=start_child) as popen:
                    self.assertEqual(run_board_done(), 0)
                    self.assertEqual(child.stdout.readline().strip(), "ready")
                    self.assertEqual(run_board_done(), 0)
                    self.assertEqual(popen.call_count, 1)
                    child.stdin.close()
                    self.assertEqual(child.wait(timeout=10), 0)
                    child.stdout.close()
                    popen.reset_mock(side_effect=True)
                    self.assertEqual(run_board_done(), 0)
                    popen.assert_called_once()
            finally:
                if child and child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
                if child:
                    child.stdin.close()
                    child.stdout.close()

    def test_sweep_locks_on_passed_fd(self):
        """``tick --lock-fd`` acquires the flock; a second call
        that finds the fd locked starts nothing."""
        import fcntl
        tmp = Path(tempfile.mkdtemp(prefix="harness-lock-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        lock_file = tmp / "sweep.lock"
        # Create the file and lock it (simulating a live child).
        fd = os.open(str(lock_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Second call (via run_board_done) should find the lock and return {}.
        with mock.patch("agent_harness.cli._sweep_lock_path", return_value=lock_file), \
                mock.patch("agent_harness.cli.subprocess.Popen") as Popen:
            from agent_harness.cli import run_board_done
            run_board_done()
            Popen.assert_not_called()
        os.close(fd)


class InstallCommand(unittest.TestCase):
    """``harness install`` links plugins into ``~/.hermes/plugins/`` and every
    profile's ``plugins/``, renaming existing real dirs to ``*.pre-split``."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="harness-install-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Fake plugins dir
        self.plugins_dir = self.tmp / "plugins"
        self.plugins_dir.mkdir()
        for name in ("agent-harness", "agent-limits"):
            p = self.plugins_dir / name
            p.mkdir()
            (p / "plugin.yaml").write_text(f"name: {name}\n")
            (p / "dashboard").mkdir()
            (p / "desktop").mkdir()
        # Temp dirs for HERMES_PLUGINS, HERMES_PROFILES
        self.hermes_plugins = self.tmp / "hermes-plugins"
        self.hermes_plugins.mkdir()
        self.hermes_profiles = self.tmp / "hermes-profiles"
        self.hermes_profiles.mkdir()

    def _with_mock(self, fn):
        """Apply the two patches and call fn()."""
        from agent_harness import cli
        ctx = mock.patch.multiple(
            "agent_harness.cli",
            HERMES_PLUGINS=self.hermes_plugins,
            HERMES_PROFILES=self.hermes_profiles,
        )
        with ctx:
            return fn()

    def test_link_plugins_creates_global_and_profile_links(self):
        """link_plugins links into global and every profile."""
        # Create a fake profile
        (self.hermes_profiles / "profile-a" / "plugins").mkdir(parents=True)
        (self.hermes_profiles / "profile-b" / "plugins").mkdir(parents=True)

        def do_link():
            from agent_harness.cli import link_plugins
            return link_plugins(str(self.plugins_dir))

        result = self._with_mock(do_link)
        self.assertEqual(result, 0)
        # Global links point to plugin root (has plugin.yaml)
        for name in ("agent-harness", "agent-limits"):
            g = self.hermes_plugins / name
            self.assertTrue(g.is_symlink())
            self.assertIn(name, str(g.resolve()))
        # Profile links
        for prof in ("profile-a", "profile-b"):
            pt = self.hermes_profiles / prof / "plugins" / name
            self.assertTrue(pt.is_symlink())

    def test_link_plugins_skips_deleted_profile(self):
        from agent_harness.cli import link_plugins

        ordinary = self.hermes_profiles / "profile-a" / "plugins"
        deleted = self.hermes_profiles / ".deleted" / "plugins"
        ordinary.mkdir(parents=True)
        deleted.mkdir(parents=True)
        normal_b = self.hermes_profiles / "profile-b" / "plugins"
        normal_b.mkdir(parents=True)
        marker = deleted.parent / "sentinel"
        marker.write_text("untouched")
        self.assertEqual(self._with_mock(lambda: link_plugins(str(self.plugins_dir))), 0)
        for name in ("agent-harness", "agent-limits"):
            self.assertTrue((ordinary / name).is_symlink())
            self.assertTrue((normal_b / name).is_symlink())
            self.assertEqual(marker.read_text(), "untouched")
            self.assertFalse((deleted / name).is_symlink(), f"unexpected archived profile link: {name}")

    def test_link_gateway_hooks_skips_deleted_profile(self):
        from agent_harness.cli import link_gateway_hooks

        profiles = self.hermes_profiles
        (profiles / '.deleted').mkdir()
        (profiles / 'normal').mkdir()
        (profiles / 'other-normal').mkdir()
        marker = profiles / '.deleted' / 'sentinel'
        marker.write_text('untouched')
        source = self.tmp / 'hooks-src'
        (source / 'sample-hook').mkdir(parents=True)
        global_hooks = self.tmp / 'global-hooks'
        with mock.patch.multiple('agent_harness.cli', HERMES_PROFILES=profiles, HERMES_HOOKS=global_hooks):
            self.assertEqual(link_gateway_hooks(str(source)), 0)
        self.assertTrue((global_hooks / 'sample-hook').is_symlink())
        self.assertTrue((profiles / 'normal' / 'hooks' / 'sample-hook').is_symlink())
        self.assertTrue((profiles / 'other-normal' / 'hooks' / 'sample-hook').is_symlink())
        self.assertEqual(marker.read_text(), 'untouched')
        self.assertFalse((profiles / '.deleted' / 'hooks' / 'sample-hook').is_symlink(), 'unexpected archived gateway hook')

    def test_existing_real_dir_is_renamed(self):
        """A real directory at the link target is renamed to *.pre-split."""
        existing = self.hermes_plugins / "agent-harness"
        existing.mkdir(parents=True)
        (existing / "old-content.txt").write_text("old")

        def do_link():
            from agent_harness.cli import link_plugins
            link_plugins(str(self.plugins_dir))

        self._with_mock(do_link)
        # Original moved, new link created
        renamed = self.hermes_plugins / "agent-harness.pre-split"
        self.assertTrue(renamed.is_dir())
        self.assertEqual((renamed / "old-content.txt").read_text(), "old")
        link_target = self.hermes_plugins / "agent-harness"
        self.assertTrue(link_target.is_symlink())

    def test_link_target_is_plugin_root_not_dashboard(self):
        """The link points to the plugin ROOT (has plugin.yaml), not dashboard/."""

        def do_link():
            from agent_harness.cli import link_plugins
            link_plugins(str(self.plugins_dir))

        self._with_mock(do_link)
        target = self.hermes_plugins / "agent-harness"
        self.assertTrue(target.is_symlink())
        resolved = target.resolve()
        # The resolved path should contain plugin.yaml (plugin root), not just
        # dashboard
        self.assertTrue((resolved / "plugin.yaml").exists())

    def test_no_plugins_skips_links(self):
        """--no-plugins only installs; link_plugins is not called."""
        from agent_harness.cli import run_install
        args = argparse.Namespace(no_plugins=True, plugins_dir=None, from_worktree=True)
        # Mock pip so we don't actually install
        with mock.patch("agent_harness.cli.subprocess.run") as pip_mock, \
                mock.patch("agent_harness.cli.link_plugins") as link_mock:
            pip_mock.return_value = mock.Mock(returncode=0, stderr="")
            result = run_install(args)
        self.assertEqual(result, 0)
        link_mock.assert_not_called()

    def test_pip_target_path(self):
        """pip install --user -e targets the clone dir that holds
        ``agent_harness/``."""
        from agent_harness.cli import run_install
        args = argparse.Namespace(no_plugins=False, plugins_dir=None, from_worktree=True)
        with mock.patch("agent_harness.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("agent_harness.cli.subprocess.run") as pip_mock, \
                mock.patch("agent_harness.cli.link_plugins") as link_mock:
            pip_mock.return_value = mock.Mock(returncode=0, stderr="")
            run_install(args)
        pip_mock.assert_called_once()
        call = pip_mock.call_args
        argv = call.args[0]
        # argv ends with the clone directory
        target_dir = Path(argv[-1])
        self.assertTrue(target_dir.exists(), f"target dir {target_dir} does not exist")
        self.assertTrue((target_dir / "agent_harness").exists(),
                        f"target dir {target_dir} does not contain agent_harness/")

    def test_existing_symlink_is_relinked(self):
        """An existing symlink at the link target is replaced in-place."""
        existing = self.hermes_plugins / "agent-harness"
        os.symlink("/old/target", str(existing))

        def do_link():
            from agent_harness.cli import link_plugins
            link_plugins(str(self.plugins_dir))

        self._with_mock(do_link)
        # Symlink replaced; now points to the plugin path, not /old/target
        self.assertTrue(existing.is_symlink())
        self.assertNotEqual(str(existing.resolve()), "/old/target")
        self.assertIn("agent-harness", str(existing.resolve()))
