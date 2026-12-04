#!/usr/bin/env python3
"""`controls migrate`: the queue, the skipped cards, `policy.priority` and `approvals.merge` of controls.json move once
into the queue store and the `[queue]` / `[merge]` settings of machine.toml; a backup first, a read-back after, a failed
read-back restores; a second run changes nothing. What has no place in the workflow document stays in controls.json."""
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane import cli  # noqa: E402
from singlepane.core import controls_migration, queue_intents, queue_store  # noqa: E402
from singlepane.settings import config  # noqa: E402

LIVE = Path(__file__).resolve().parent / "fixtures" / "controls_live.json"   # a copy of the owner's real file, project renamed
MACHINE = ('# the machine\n[pools.c]\nclient = "claude"\n[projects.alpha]\nrepo = "/a"\nkey = "A"\ndelivery = "push"\n'
           '[projects.beta]\nrepo = "/b"\nkey = "B"\ndelivery = "push"\n')
NOW = 1_800_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.machine = self.dir / "machine.toml"
        self.controls = self.dir / "controls.json"
        self.queue = self.dir / "queue.json"
        self.machine.write_text(MACHINE)
        self.machine.chmod(0o600)
        shutil.copy(LIVE, self.controls)

    def stored(self):
        return json.loads(self.controls.read_text())

    def put(self, **changes):
        data = self.stored()
        data.update(changes)
        self.controls.write_text(json.dumps(data, indent=2))

    def run_migration(self):
        return controls_migration.migrate(self.machine, now=NOW)

    def files(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.dir.iterdir() if p.is_file()}

    def ids(self):
        return [e["id"] for e in queue_store.Store(self.queue).entries()]

    def workflow(self, project=None):
        machine = config.load(self.machine)
        return machine.projects[project].workflow if project else machine.workflow


class Migrates(Base):
    def test_the_live_file_lands_in_the_queue_in_its_order(self):
        report = self.run_migration()
        self.assertEqual(report["status"], "migrated")
        self.assertEqual(self.ids(), ["card_intent:alpha:57", "card_intent:alpha:71", "card_intent:alpha:63", "card_intent:alpha:72", "epic_intent:alpha:23"])
        entries = queue_store.Store(self.queue).entries()
        self.assertEqual({e["state"] for e in entries}, {"queued"})
        self.assertEqual([e["ref"] for e in entries], [57, 71, 63, 72, "23"])

    def test_the_queue_matches_the_old_file_entry_by_entry(self):
        self.run_migration()
        wanted = [(e["kind"], e["project"], e.get("number", e.get("name"))) for e in self.stored()["queue"]]
        got = [(e["kind"].removesuffix("_intent"), e["project"], e["ref"]) for e in queue_store.Store(self.queue).entries()]
        self.assertEqual([(k, p, str(r)) for k, p, r in wanted], [(k, p, str(r)) for k, p, r in got])

    def test_the_policy_priority_becomes_the_queue_kinds(self):
        self.run_migration()
        document = self.workflow("alpha")
        self.assertEqual(document.queue.kinds, ("pr_fix", "comment_reply", "colleague_review", "card", "epic"))
        self.assertEqual(document.layer("queue.kinds"), "machine defaults")

    def test_a_changed_priority_orders_the_kinds_cards_first(self):
        self.put(policy={"priority": ["cards", "pr_fixes"], "on_comment": "ask"})
        self.run_migration()
        self.assertEqual(self.workflow("alpha").queue.kinds, ("card", "epic", "pr_fix", "comment_reply", "colleague_review"))

    def test_the_merge_approval_becomes_the_merge_mode(self):
        self.put(approvals={"merge": "auto", "post_review": "ask"})
        self.run_migration()
        self.assertEqual(self.workflow("alpha").merge.mode, "auto")
        self.assertEqual(self.workflow("alpha").layer("merge.mode"), "machine defaults")

    def test_a_project_override_lands_in_that_project_only(self):
        self.put(per_project={"beta": {"policy": {"priority": ["cards", "pr_fixes"]}, "approvals": {"merge": "auto"},
                                       "max_active": 1}})
        self.run_migration()
        self.assertEqual(self.workflow("beta").queue.kinds[0], "card")
        self.assertEqual(self.workflow("beta").merge.mode, "auto")
        self.assertEqual(self.workflow("beta").layer("merge.mode"), "project beta")
        self.assertEqual(self.workflow("alpha").queue.kinds[0], "pr_fix")
        self.assertEqual(self.workflow("alpha").merge.mode, "ask")

    def test_the_comments_and_the_mode_of_the_machine_file_survive(self):
        self.run_migration()
        text = self.machine.read_text()
        self.assertTrue(text.startswith(MACHINE))
        self.assertEqual(self.machine.stat().st_mode & 0o777, 0o600)

    def test_a_setting_a_layer_already_holds_is_kept(self):
        self.machine.write_text(MACHINE + '[defaults.workflow.queue]\nrule = "kinds_then_order"\nkinds = ["epic", "card", "pr_fix"]\n')
        before = self.machine.read_text()
        report = self.run_migration()
        self.assertEqual(self.workflow("alpha").queue.kinds, ("epic", "card", "pr_fix"))
        self.assertIn("queue.kinds", " ".join(report["kept"]))
        self.assertEqual(self.machine.read_text().count("kinds ="), 1)
        self.assertTrue(self.machine.read_text().startswith(before.split("[defaults")[0]))

    def test_a_key_goes_into_an_existing_table(self):
        self.machine.write_text(MACHINE + '[defaults.workflow.queue]\nrule = "kinds_then_order"\n')
        self.run_migration()
        self.assertEqual(self.machine.read_text().count("[defaults.workflow.queue]"), 1)
        self.assertEqual(self.workflow("alpha").queue.kinds[0], "pr_fix")

    def test_what_has_no_place_yet_stays_in_the_controls_file(self):
        self.put(jobs={"review_colleagues": False, "pr_fixes": True, "comments_to_me": True, "stack_sync": True},
                 max_active=2, per_project={"alpha": {"jobs": {"pr_fixes": False}, "max_active": 1}})
        before = self.controls.read_bytes()
        report = self.run_migration()
        self.assertEqual(self.controls.read_bytes(), before)
        self.assertIn("jobs", report["left"])
        self.assertIn("max_active", report["left"])

    def test_without_a_controls_file_nothing_happens(self):
        self.controls.unlink()
        report = self.run_migration()
        self.assertEqual(report["status"], "nothing")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["machine.toml"])


class Skip(Base):
    def test_a_skipped_card_becomes_an_ignored_entry(self):
        self.put(skip=[{"project": "alpha", "number": 99}])
        self.run_migration()
        entry = next(e for e in queue_store.Store(self.queue).entries() if e["id"] == "card:alpha:99")
        self.assertEqual(entry["state"], "ignored")

    def test_a_queued_card_that_is_skipped_is_ignored_in_place(self):
        self.put(skip=[{"project": "alpha", "number": 71}])
        self.run_migration()
        states = {e["id"]: e["state"] for e in queue_store.Store(self.queue).entries()}
        self.assertEqual(states["card:alpha:71"], "ignored")
        self.assertEqual(states["card_intent:alpha:57"], "queued")
        self.assertEqual(states["card_intent:alpha:71"], "queued")      # the intent stays: the skip is the ignored card entry
        self.assertEqual(self.ids().count("card:alpha:71"), 1)

    def test_a_running_or_done_entry_keeps_its_state(self):
        store = queue_store.Store(self.queue)
        store.add("card", "alpha", 57, now=1.0)
        store.reserve("card:alpha:57", now=2.0, machine_limit=2, project_limit=None)
        self.put(skip=[{"project": "alpha", "number": 57}])
        self.run_migration()
        states = {e["id"]: e["state"] for e in store.entries()}
        self.assertEqual(states["card:alpha:57"], "running")

    def test_the_store_entries_the_queue_does_not_name_stay(self):
        store = queue_store.Store(self.queue)
        store.add("epic", "alpha", "23#38", now=1.0)
        store.add("pr_fix", "alpha", 5, now=1.0)
        self.run_migration()
        self.assertEqual(self.ids()[:2], ["epic:alpha:23#38", "pr_fix:alpha:5"])


class Backup(Base):
    def test_the_files_are_saved_before_they_change(self):
        store = queue_store.Store(self.queue)
        store.add("epic", "alpha", "23#38", now=1.0)
        originals = {p.name: p.read_bytes() for p in (self.controls, self.machine, self.queue)}
        report = self.run_migration()
        backup = Path(report["backup"])
        self.assertTrue(backup.is_dir())
        self.assertEqual({p.name: p.read_bytes() for p in backup.iterdir()}, originals)
        self.assertEqual(backup.parent, self.dir)

    def test_a_missing_queue_file_has_no_backup_copy(self):
        report = self.run_migration()
        self.assertEqual(sorted(p.name for p in Path(report["backup"]).iterdir()), ["controls.json", "machine.toml"])


class ReadBack(Base):
    def break_settings(self):
        real = controls_migration.write_settings

        def wrong(text, settings):
            return real(text, [(table, key, ["epic"] if key == "kinds" else value) for table, key, value in settings])
        return mock.patch.object(controls_migration, "write_settings", wrong)

    def test_a_mismatch_restores_the_files_and_reports(self):
        store = queue_store.Store(self.queue)
        store.add("epic", "alpha", "23#38", now=1.0)
        before = {p.name: p.read_bytes() for p in (self.controls, self.machine, self.queue)}
        with self.break_settings():
            report = self.run_migration()
        self.assertEqual(report["status"], "failed")
        self.assertIn("queue.kinds", report["problems"][0])
        self.assertEqual({p.name: p.read_bytes() for p in (self.controls, self.machine, self.queue)}, before)
        self.assertFalse((self.dir / controls_migration.MARKER).exists())

    def test_a_changed_controls_file_is_restored_with_the_fields_left_out(self):
        before = self.controls.read_bytes()
        real = queue_store.Store.adopt

        def tamper(store, *args, **kwargs):
            real(store, *args, **kwargs)
            self.controls.write_text(json.dumps({"queue": []}))
        with mock.patch.object(queue_store.Store, "adopt", tamper):
            report = self.run_migration()
        self.assertEqual(report["status"], "failed")
        self.assertIn("controls.json changed", report["problems"])
        self.assertEqual(self.controls.read_bytes(), before)
        self.assertIn("jobs", self.stored())

    def test_a_queue_file_that_did_not_exist_is_removed_again(self):
        with self.break_settings():
            self.assertEqual(self.run_migration()["status"], "failed")
        self.assertFalse(self.queue.exists())

    def test_a_failed_run_can_be_repeated(self):
        with self.break_settings():
            self.run_migration()
        self.assertEqual(self.run_migration()["status"], "migrated")

    def test_a_store_that_misses_an_entry_is_a_mismatch(self):
        with mock.patch.object(queue_store.Store, "adopt", lambda self, *a, **k: None):
            report = self.run_migration()
        self.assertEqual(report["status"], "failed")
        self.assertIn("card_intent:alpha:57", " ".join(report["problems"]))


class Once(Base):
    def test_a_second_run_changes_nothing(self):
        self.run_migration()
        before = self.files()
        report = self.run_migration()
        self.assertEqual(report["status"], "already")
        self.assertEqual(self.files(), before)

    def test_the_queue_the_owner_edited_after_the_run_is_not_redone(self):
        self.run_migration()
        queue_store.Store(self.queue).drop_intent("card_intent:alpha:57")
        self.run_migration()
        self.assertNotIn("card_intent:alpha:57", self.ids())

    def test_a_queue_opened_after_the_run_is_read_without_the_upgrade_touching_it(self):
        self.run_migration()
        before = self.ids()
        store = queue_intents.of_machine(self.controls)
        self.assertEqual(self.ids(), before)
        self.assertEqual(len(queue_intents.load(store)), len(self.stored()["queue"]))


class Command(Base):
    def run_cli(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--config", str(self.machine), "controls", "migrate"])
        return code, out.getvalue(), err.getvalue()

    def test_the_command_prints_the_report(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "migrated")
        self.assertEqual(self.run_cli()[0], 0)

    def test_an_invalid_queue_writes_nothing(self):
        self.put(queue=[{"kind": "card", "project": "alpha", "number": 1}, {"kind": "card", "project": "alpha", "number": 1}])
        before = self.files()
        code, _, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("twice", err)
        self.assertEqual(self.files(), before)

    def test_a_failed_read_back_exits_with_one(self):
        with mock.patch.object(queue_store.Store, "adopt", lambda self, *a, **k: None):
            self.assertEqual(self.run_cli()[0], 1)


if __name__ == "__main__":
    unittest.main()
