"""`harness install` on a python without pip: a wrapper in ~/.local/bin and a .pth file in the user site."""
import argparse
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import doctor, pathinstall  # noqa: E402

CLONE = Path(__file__).resolve().parent.parent


class NoPipInstall(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="harness-nopip-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.base = self.home / ".local"
        self.bin = self.base / "bin"
        self.site = self.base / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"

    def install(self):
        return pathinstall.install_without_pip(CLONE, sys.executable, self.bin, self.site)

    def test_writes_wrapper_and_pth(self):
        self.install()
        wrapper = self.bin / "singlepane"
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertIn(str(CLONE), wrapper.read_text())
        self.assertIn("-P -m singlepane", wrapper.read_text())
        self.assertEqual((self.site / pathinstall.PTH_NAME).read_text().strip(), str(CLONE))

    def test_the_wrapper_runs_the_harness(self):
        self.install()
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        done = subprocess.run([str(self.bin / "singlepane"), "--config", str(self.home / "none.toml"), "status"],
                              capture_output=True, text=True, cwd=self.home, env=env)
        self.assertNotIn("No module named", done.stderr)
        self.assertIn("none.toml", done.stdout + done.stderr)   # the harness's own answer about the config

    def test_the_pth_makes_the_package_importable_outside_the_clone(self):
        self.install()
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONUSERBASE": str(self.base)}
        done = subprocess.run([sys._base_executable, "-c", "import singlepane.api"], capture_output=True, text=True,
                              cwd=self.home, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_second_run_changes_nothing(self):
        first = self.install()
        stamps = {p: p.stat().st_mtime_ns for p in (self.bin / "singlepane", self.site / pathinstall.PTH_NAME)}
        second = self.install()
        self.assertEqual(stamps, {p: p.stat().st_mtime_ns for p in stamps})
        self.assertEqual(len(first), 2)
        self.assertEqual(second, [])

    def test_a_changed_file_is_rewritten(self):
        self.install()
        (self.bin / "singlepane").write_text("old")
        self.assertEqual(len(self.install()), 1)
        self.assertIn(str(CLONE), (self.bin / "singlepane").read_text())

    def test_a_path_with_a_space_is_quoted(self):
        clone = self.home / "my clone"
        pathinstall.install_without_pip(clone, sys.executable, self.bin, self.site)
        self.assertIn("'" + str(clone) + "'", (self.bin / "singlepane").read_text())


class RunInstall(unittest.TestCase):
    def args(self):
        return argparse.Namespace(no_plugins=True, plugins_dir=None, from_worktree=True)

    def test_without_pip_it_takes_the_wrapper_way_and_says_so(self):
        out = io.StringIO()
        with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=False), \
                mock.patch("singlepane.cli.pathinstall.install_without_pip", return_value=["a", "b"]) as plain, \
                mock.patch("singlepane.cli.subprocess.run") as run, redirect_stdout(out):
            self.assertEqual(cli.run_install(self.args()), 0)
        plain.assert_called_once()
        run.assert_not_called()
        self.assertIn("without pip", out.getvalue())

    def test_a_second_run_says_nothing_changed(self):
        out = io.StringIO()
        with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=False), \
                mock.patch("singlepane.cli.pathinstall.install_without_pip", return_value=[]), redirect_stdout(out):
            self.assertEqual(cli.run_install(self.args()), 0)
        self.assertIn("unchanged", out.getvalue())

    def test_with_pip_it_runs_pip_and_says_so(self):
        out = io.StringIO()
        with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=True), \
                mock.patch("singlepane.cli.pathinstall.old_distribution_installed", return_value=False), \
                mock.patch("singlepane.cli.pathinstall.install_without_pip") as plain, \
                mock.patch("singlepane.cli.subprocess.run", return_value=mock.Mock(returncode=0, stderr="")) as run, \
                redirect_stdout(out):
            self.assertEqual(cli.run_install(self.args()), 0)
        plain.assert_not_called()
        self.assertIn("pip", run.call_args.args[0])
        self.assertIn("with pip", out.getvalue())

    def test_have_pip_asks_the_python(self):
        with mock.patch("singlepane.core.pathinstall.subprocess.run", return_value=mock.Mock(returncode=1)):
            self.assertFalse(pathinstall.have_pip("python3"))
        with mock.patch("singlepane.core.pathinstall.subprocess.run", return_value=mock.Mock(returncode=0)):
            self.assertTrue(pathinstall.have_pip("python3"))

    def test_enabled_user_site_is_chosen_and_old_purelib_entry_removed(self):
        with tempfile.TemporaryDirectory(prefix="harness-sites-") as temp:
            root = Path(temp)
            user, purelib = root / "user", root / "purelib"
            purelib.mkdir()
            (purelib / pathinstall.PTH_NAME).write_text("stale\n")
            args = self.args()
            args.from_worktree = True
            with mock.patch("singlepane.cli.pathinstall.have_pip", return_value=False), \
                    mock.patch("singlepane.core.pathinstall.site.ENABLE_USER_SITE", True), \
                    mock.patch("singlepane.core.pathinstall.site.getusersitepackages", return_value=str(user)), \
                    mock.patch("sysconfig.get_paths", return_value={"purelib": str(purelib)}), \
                    mock.patch("singlepane.cli.pathinstall.user_bin", return_value=root / "bin"), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(cli.run_install(args), 0)
            self.assertEqual((user / pathinstall.PTH_NAME).read_text().strip(), str(CLONE))
            self.assertFalse((purelib / pathinstall.PTH_NAME).exists())


class InstallIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="harness-install-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"],
                    "PYTHONUSERBASE": str(self.home / "userbase"), "PYTHONPATH": str(CLONE)}

    def run_python(self, python, *args, env=None):
        return subprocess.run([str(python), *args], cwd=self.home, env=env or self.env,
                              capture_output=True, text=True)

    def test_venv_install_imports_and_removes_stale_user_pth(self):
        venv = self.home / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        python = venv / "bin" / "python"
        info = self.run_python(python, "-c", "import site,sysconfig; print(site.getusersitepackages()); print(sysconfig.get_paths()['purelib'])")
        self.assertEqual(info.returncode, 0, info.stderr)
        user_site, purelib = map(Path, info.stdout.splitlines())
        user_site.mkdir(parents=True)
        (user_site / pathinstall.PTH_NAME).write_text("stale\n")
        install = self.run_python(python, "-m", "singlepane", "install", "--no-plugins", "--from-worktree")
        self.assertEqual(install.returncode, 0, install.stderr)
        pth = purelib / pathinstall.PTH_NAME
        self.assertEqual(pth.read_text().strip(), str(CLONE))
        self.assertFalse((user_site / pathinstall.PTH_NAME).exists())
        clean_env = {k: v for k, v in self.env.items() if k != "PYTHONPATH"}
        imported = self.run_python(python, "-c", "import singlepane.api", env=clean_env)
        self.assertEqual(imported.returncode, 0, imported.stderr)
        stamp = pth.stat().st_mtime_ns
        again = self.run_python(python, "-m", "singlepane", "install", "--no-plugins", "--from-worktree")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("unchanged", again.stdout)
        self.assertEqual(pth.stat().st_mtime_ns, stamp)

    def test_install_from_worktree_is_refused_before_any_writes(self):
        repo = self.home / "clone"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "initial"], check=True)
        worktree = repo / ".worktrees" / "task"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree)], check=True)
        shutil.copytree(CLONE / "singlepane", worktree / "singlepane")
        env = dict(self.env, PYTHONPATH=str(worktree))
        result = self.run_python(sys.executable, "-m", "singlepane", "install", "--no-plugins", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(repo), result.stderr)
        self.assertIn("--from-worktree", result.stderr)
        self.assertFalse((self.home / ".local").exists())


class DoctorChecks(unittest.TestCase):
    def test_both_checks_are_in_the_doctor_list(self):
        names = [name for name, _, _ in doctor.checks(mock.Mock(pools={}, projects={}, owner_channel=None))]
        self.assertIn("singlepane command", names)
        self.assertIn("singlepane import", names)

    def test_harness_missing_from_path_fails(self):
        with mock.patch("singlepane.core.doctor.shutil.which", return_value=None):
            ok, detail = doctor.harness_command()
        self.assertFalse(ok)
        self.assertIn("PATH", detail)

    def test_harness_command_that_runs_passes(self):
        with mock.patch("singlepane.core.doctor.shutil.which", return_value="/x/singlepane"), \
                mock.patch("singlepane.core.doctor.sh", return_value=(0, "usage")) as sh:
            self.assertEqual(doctor.harness_command(), (True, ""))
        self.assertEqual(sh.call_args.args[0], "/x/singlepane")

    def test_harness_command_that_fails_reports_its_output(self):
        with mock.patch("singlepane.core.doctor.shutil.which", return_value="/x/singlepane"), \
                mock.patch("singlepane.core.doctor.sh", return_value=(1, "No module named singlepane")):
            ok, detail = doctor.harness_command()
        self.assertFalse(ok)
        self.assertIn("No module named", detail)

    def test_import_is_tried_outside_the_clone(self):
        with mock.patch("singlepane.core.doctor.sh", return_value=(0, "")) as sh:
            self.assertEqual(doctor.harness_import(), (True, ""))
        self.assertNotEqual(Path(sh.call_args.kwargs["cwd"]).resolve(), CLONE)
        self.assertIn("import singlepane.api", sh.call_args.args)

    def test_import_failure_is_reported(self):
        with mock.patch("singlepane.core.doctor.sh", return_value=(1, "ModuleNotFoundError")):
            ok, detail = doctor.harness_import()
        self.assertFalse(ok)
        self.assertIn("ModuleNotFoundError", detail)

    def test_pythonpath_does_not_reach_the_import(self):
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/some/clone"}), \
                mock.patch("singlepane.core.doctor.sh", return_value=(0, "")) as sh:
            doctor.harness_import()
        self.assertNotIn("PYTHONPATH", sh.call_args.kwargs["env"])

    def test_import_ignores_pythonpath_in_a_real_subprocess(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        found = subprocess.run([sys.executable, "-c", "import singlepane.api"], cwd=tempfile.gettempdir(),
                               env=env, capture_output=True).returncode == 0
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(CLONE)}):
            ok, _ = doctor.harness_import()
        self.assertEqual(ok, found)


if __name__ == "__main__":
    unittest.main()
