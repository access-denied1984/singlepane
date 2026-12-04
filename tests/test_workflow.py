"""The workflow document: a shipped preset, the machine's `[defaults.workflow]` and the project's `[workflow]`, loaded in
layers, validated, shown by `workflow show`, and the numbers it holds read by the code that used to hold them."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from singlepane import cli
from singlepane.settings import config, workflow

POOL = '[pools.c]\nclient = "claude"\n'


class Loaded(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="workflow-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "projects").mkdir()

    def load(self, machine="", **project_files):
        for name, text in project_files.items():
            (self.dir / "projects" / f"{name}.toml").write_text(text)
        path = self.dir / "machine.toml"
        names = sorted(set(project_files) | {"a", "b"})
        path.write_text(POOL + machine + "".join(
            f'[projects.{n}]\nrepo = "/r/{n}"\nkey = "{n.upper()}"\n' for n in names))
        return config.load(shared=None, projects_dir=self.dir / "projects", path=path)

    def test_alarm_after_comes_from_the_project_file(self):
        document = self.load(a='[workflow.limits.events]\nalarm_after = 3\n').projects["a"].workflow
        self.assertEqual((document.limits.events.alarm_after, document.layer("limits.events.alarm_after")), (3, "project a"))

    def test_the_shipped_preset_has_today_s_numbers(self):
        document = self.load().projects["a"].workflow
        limits = document.limits
        self.assertEqual(list(limits.events.backoff), [60, 300, 900, 3600])
        self.assertEqual((limits.events.max_failures, limits.events.keep_done), (5, 86400))
        self.assertEqual(limits.events.alarm_after, 2)
        self.assertEqual(limits.verify.max_fixes, 2)
        self.assertEqual((limits.board.max_crash_unblocks, limits.board.max_retries), (3, 3))
        self.assertEqual((limits.workers.grace, limits.workers.kill_wait), (10.0, 5.0))
        self.assertEqual(limits.run_events.ignored_kept, 20)
        self.assertEqual(limits.reconcile.gap_factor, 2)
        self.assertEqual(limits.queue.order_fallback, "number")
        self.assertEqual((document.merge.mode, document.merge.approver, document.merge.after_push,
                          document.merge.on_reset), ("ask", "run", "keep_if_clean_base_merge", "reviewer:delta"))
        self.assertEqual(document.merge.requires, (("reviewer:go", "qa:pass"), ("orchestrator:accept", "qa:pass")))
        self.assertEqual(document.merge.after_merge, ())

    def test_the_project_overrides_the_machine_which_overrides_the_preset(self):
        machine = self.load('[defaults.workflow.limits.events]\nmax_failures = 4\nkeep_done = 100\n',
                            a='[workflow.limits.events]\nmax_failures = 2\n')
        a, b = machine.projects["a"].workflow, machine.projects["b"].workflow
        self.assertEqual((a.limits.events.max_failures, a.limits.events.keep_done), (2, 100))
        self.assertEqual((b.limits.events.max_failures, b.limits.events.keep_done), (4, 100))
        self.assertEqual(machine.workflow.limits.events.max_failures, 4)
        self.assertEqual(a.layer("limits.events.max_failures"), "project a")
        self.assertEqual(a.layer("limits.events.keep_done"), "machine defaults")
        self.assertEqual(a.layer("limits.verify.max_fixes"), "preset default")

    def test_the_machine_file_s_project_table_wins_over_the_project_file_key_by_key(self):
        path = self.dir / "machine.toml"
        (self.dir / "projects" / "a.toml").write_text('[workflow.limits.events]\nmax_failures = 2\nkeep_done = 7\n')
        path.write_text(POOL + '[projects.a]\nrepo = "/r"\nkey = "A"\n[projects.a.workflow.limits.events]\n'
                        'max_failures = 3\n')
        a = config.load(shared=None, projects_dir=self.dir / "projects", path=path).projects["a"].workflow
        self.assertEqual((a.limits.events.max_failures, a.limits.events.keep_done), (3, 7))

    def test_an_invalid_value_names_its_layer_and_key(self):
        with self.assertRaisesRegex(config.ConfigError, r"machine defaults.*limits\.events\.max_failures"):
            self.load('[defaults.workflow.limits.events]\nmax_failures = "many"\n')
        with self.assertRaisesRegex(config.ConfigError, r"project a.*limits\.verify\.max_fixes"):
            self.load(a='[workflow.limits.verify]\nmax_fixes = -1\n')

    def test_a_boolean_is_no_number(self):
        with self.assertRaisesRegex(config.ConfigError, r"project a.*limits\.workers\.grace"):
            self.load(a='[workflow.limits.workers]\ngrace = true\n')

    def test_an_unknown_key_names_its_layer_and_key(self):
        with self.assertRaisesRegex(config.ConfigError, r"project a.*unknown key.*limits\.events\.max_failure\b"):
            self.load(a='[workflow.limits.events]\nmax_failure = 2\n')
        with self.assertRaisesRegex(config.ConfigError, r"machine defaults.*unknown key.*limits\.nothing"):
            self.load('[defaults.workflow.limits.nothing]\nx = 1\n')

    def test_an_unknown_preset_is_refused(self):
        with self.assertRaisesRegex(config.ConfigError, r"preset 'nope'.*default"):
            self.load(a='[workflow]\npreset = "nope"\n')
        with self.assertRaisesRegex(config.ConfigError, r"preset 'nope'"):
            self.load('[defaults.workflow]\npreset = "nope"\n')

    def test_a_backoff_too_short_for_max_failures_is_refused(self):
        with self.assertRaisesRegex(config.ConfigError, r"limits\.events\.backoff.*limits\.events\.max_failures"):
            self.load(a='[workflow.limits.events]\nmax_failures = 9\n')

    def test_a_shorter_backoff_with_a_lower_max_failures_is_fine(self):
        a = self.load(a='[workflow.limits.events]\nbackoff = [1, 2]\nmax_failures = 3\n').projects["a"].workflow
        self.assertEqual(list(a.limits.events.backoff), [1, 2])

    def test_order_fallback_is_number_or_created(self):
        a = self.load(a='[workflow.limits.queue]\norder_fallback = "created"\n').projects["a"].workflow
        self.assertEqual(a.limits.queue.order_fallback, "created")
        with self.assertRaisesRegex(config.ConfigError, r"limits\.queue\.order_fallback"):
            self.load(a='[workflow.limits.queue]\norder_fallback = "random"\n')

    def test_grouping_defaults_to_the_epic_in_the_epic_order(self):
        a = self.load().projects["a"].workflow
        self.assertEqual((a.delivery.grouping, a.grouping.order), ("epic", "epic"))
        self.assertEqual(a.layer("delivery.grouping"), "preset default")

    def test_grouping_and_its_order_are_set_by_a_layer_and_checked(self):
        a = self.load(a='[workflow.delivery]\ngrouping = "none"\n[workflow.grouping]\norder = "number"\n').projects["a"].workflow
        self.assertEqual((a.delivery.grouping, a.grouping.order), ("none", "number"))
        self.assertEqual(a.layer("grouping.order"), "project a")
        for table, key in (("delivery", 'grouping = "stack"'), ("grouping", 'order = "random"')):
            with self.subTest(key=key):
                with self.assertRaisesRegex(config.ConfigError, rf"project a.*{table}\.{key.split()[0]}"):
                    self.load(a=f"[workflow.{table}]\n{key}\n")

    def test_a_wrong_value_is_refused_even_when_another_layer_overrides_it(self):
        bad = '[workflow.limits.events]\nmax_failures = "many"\n'
        with self.assertRaisesRegex(config.ConfigError, r"project a.*limits\.events\.max_failures"):
            self.load('[projects.a.workflow.limits.events]\nmax_failures = 2\n', a=bad)
        with self.assertRaisesRegex(config.ConfigError, r"limits\.nothing"):
            self.load('[projects.a.workflow.limits.nothing]\nx = 1\n', a='[workflow.limits.events]\nmax_failures = 2\n')
        with self.assertRaisesRegex(config.ConfigError, r"machine defaults.*limits\.events\.max_failures"):
            self.load('[defaults.workflow.limits.events]\nmax_failures = "many"\n', a='[workflow.limits.events]\nmax_failures = 2\n')

    def test_the_merge_values_are_checked_by_their_own_choices(self):
        for line in ('mode = "sometimes"', 'approver = "me"', 'after_push = "keep"', 'on_reset = "reviewer"',
                     'on_reset = "reviewer:half"'):
            with self.subTest(line=line):
                with self.assertRaisesRegex(config.ConfigError, r"project a.*merge\."):
                    self.load(a=f"[workflow.merge]\n{line}\n")
        a = self.load(a='[workflow.merge]\non_reset = "qa:full"\nafter_push = "reset"\n').projects["a"].workflow
        self.assertEqual((a.merge.on_reset, a.merge.after_push), ("qa:full", "reset"))

    EVENT_ROLES = """
[roles.writer]
brief = "roles/worker.md"
verdicts = [{ name = "done", effect = "positive" }]
on = { done = "checker" }
[roles.checker]
brief = "roles/reviewer.md"
after = "writer"
verdicts = [{ name = "go", effect = "positive" }]
on = { go = "deliver" }
[roles.qa]
brief = "roles/qa.md"
stand = true
trigger = "event"
verdicts = [{ name = "pass", effect = "positive" }, { name = "fail", effect = "negative" }]
on = { pass = "deliver", fail = "owner" }
"""

    def test_after_merge_is_a_list_of_role_names_and_may_be_empty(self):
        a = self.load(a=self.EVENT_ROLES + '[workflow.merge]\nafter_merge = ["qa"]\n').projects["a"].workflow
        self.assertEqual((a.merge.after_merge, a.layer("merge.after_merge")), (("qa",), "project a"))
        for bad in ('"qa"', '[1]', '["QA"]', '[""]', '["qa", "qa"]'):
            with self.subTest(bad=bad), self.assertRaisesRegex(config.ConfigError, r"project a.*merge\.after_merge"):
                self.load(a=self.EVENT_ROLES + f'[workflow.merge]\nafter_merge = {bad}\n')

    def test_stand_on_unknown_defaults_to_the_owner_and_takes_no_other_target_yet(self):
        document = self.load().projects["a"].workflow
        self.assertEqual(document.stand.on_unknown, "owner")
        self.assertEqual(document.layer("stand.on_unknown"), "preset default")
        self.assertEqual(document.as_json()["stand.on_unknown"], {"value": "owner", "layer": "preset default"})
        self.assertEqual(self.load(a='[workflow.stand]\non_unknown = "owner"\n').projects["a"].workflow.stand.on_unknown,
                         "owner")
        with self.assertRaisesRegex(config.ConfigError, r"project a.*stand\.on_unknown"):
            self.load(a='[workflow.stand]\non_unknown = "qa"\n')

    def test_the_merge_table_is_validated_too(self):
        with self.assertRaisesRegex(config.ConfigError, r"project a.*merge\.requires"):
            self.load(a='[workflow.merge]\nrequires = ["reviewer:go"]\n')
        a = self.load(a='[workflow.merge]\nrequires = [["reviewer:go", "qa:pass"], ["owner:ok"]]\n').projects["a"].workflow
        self.assertEqual(a.merge.requires, (("reviewer:go", "qa:pass"), ("owner:ok",)))


class Show(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="workflow-show-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        repo = self.dir / "repo"
        (repo / "projects").mkdir(parents=True)
        (repo / "harness.toml").write_text("")
        (repo / "projects" / "a.toml").write_text('[workflow.limits.events]\nmax_failures = 2\n')
        (repo / "projects" / "b.toml").write_text('tracker = "forgejo"\n')
        self.machine = self.dir / "machine.toml"
        self.machine.write_text(POOL + '[defaults.workflow.limits.verify]\nmax_fixes = 0\n'
                                '[projects.a]\nrepo = "/r/a"\nkey = "A"\n[projects.b]\nrepo = "/r/b"\nkey = "B"\n'
                                '[projects.b.workflow.limits.events]\nkeep_done = 5\n')
        patch = mock.patch.dict(os.environ, {config.ENV_CONFIG: str(repo)})
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *args):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--config", str(self.machine), "workflow", "show",
                             *args])
        return code, out.getvalue()

    def test_json_lists_each_value_with_its_layer(self):
        code, text = self.run_cli("a", "--json")
        shown = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(shown["project"], "a")
        self.assertEqual(shown["preset"], "default")
        values = shown["values"]
        self.assertEqual(values["limits.events.max_failures"], {"value": 2, "layer": "project a"})
        self.assertEqual(values["limits.verify.max_fixes"], {"value": 0, "layer": "machine defaults"})
        self.assertEqual(values["limits.events.backoff"], {"value": [60, 300, 900, 3600], "layer": "preset default"})
        self.assertEqual(values["merge.requires"], {"value": [["reviewer:go", "qa:pass"], ["orchestrator:accept", "qa:pass"]],
                                              "layer": "preset default"})
        self.assertEqual(values["merge.after_merge"], {"value": [], "layer": "preset default"})
        self.assertEqual(set(values), set(workflow.PATHS))

    def test_another_project_keeps_its_own_values(self):
        _, text = self.run_cli("b", "--json")
        values = json.loads(text)["values"]
        self.assertEqual(values["limits.events.max_failures"], {"value": 5, "layer": "preset default"})
        self.assertEqual(values["limits.events.keep_done"], {"value": 5, "layer": "project b"})

    def test_without_a_project_it_shows_the_machine_document(self):
        _, text = self.run_cli("--json")
        shown = json.loads(text)
        self.assertIsNone(shown["project"])
        self.assertEqual(shown["values"]["limits.verify.max_fixes"]["layer"], "machine defaults")
        self.assertEqual(shown["values"]["limits.events.max_failures"]["layer"], "preset default")

    def test_the_text_form_has_a_line_per_value_with_its_layer(self):
        _, text = self.run_cli("a")
        self.assertIn("limits.events.max_failures = 2   (project a)", text)
        self.assertIn("limits.verify.max_fixes = 0   (machine defaults)", text)

    def test_an_unknown_project_is_refused(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.run_cli("zzz")
        self.assertIn("no project zzz", err.getvalue())


if __name__ == "__main__":
    unittest.main()
