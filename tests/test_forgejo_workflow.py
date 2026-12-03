"""The acme card process as data (`projects/acme.toml` [statuses]) run by one shared executor over Forgejo issues,
relations and claims: the statuses, the form, cascade, claim/release, batches, validation before any write, and
no way around the policy through the harness's ordinary close/create/edit."""
import copy
import os
import subprocess
import re
import sys
import threading
import tomllib
import unittest
from pathlib import Path

from conftest import CONFIG_REPO
from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.settings import config
from singlepane.ports import tracker
from singlepane.adapters.forgejo import workflow_data
from singlepane.adapters.forgejo.forgejo_issues import Refused
from singlepane.adapters.forgejo.forgejo_relations import ClaimLost
from singlepane.adapters.forgejo.forgejo_workflow import PartialTransition, Workflow
from test_forgejo_issues import PREFIX
from test_forgejo_relations import RelationsCase, RelationsServer

ACME = CONFIG_REPO / "projects" / "acme.toml"
RAW = tomllib.loads(ACME.read_text(encoding="utf-8"))["statuses"]
# the process machinery is tested with a form that requires one header line; acme's own form requires none
FLOW_RAW = copy.deepcopy(RAW)
FLOW_RAW["form"]["required_header"] = ["Примечание:"]

# the table `tools/tracker/tracker.py` has today: name, colour, state, with_children, section, prepared
EXPECTED = [
    ("idea", "#c5cae9", "open", True, None, False),
    ("ready", "#64b5f6", "open", False, "takeable", True),
    ("in-progress", "#ffb74d", "open", True, "active", True),
    ("needs-owner", "#e57373", "open", False, "waiting", False),
        ("done", "#81c784", "closed", True, None, True),
    ("cancelled", "#9e9e9e", "closed", True, None, False),
]
CLOSING = ["done", "cancelled"]
WITH_CHILDREN = ["idea", "in-progress", "done", "cancelled"]
OWNER = "\n## Вопрос владельцу\nКакой порт брать?\n"
LIVE = "Примечание: на стенде"
GOAL = "## Цель\nСделать.\n"


class Definitions(unittest.TestCase):
    def test_all_eight_definitions_are_data_with_the_values_of_the_flat_table(self):
        parsed = workflow_data.parse_statuses(RAW)
        found = [(d.name, d.color, d.state, d.with_children, d.section, d.prepared)
                 for d in parsed.definitions.values()]
        self.assertEqual(found, EXPECTED)

    def test_needs_are_data(self):
        parsed = workflow_data.parse_statuses(RAW)
        self.assertEqual(parsed.definitions["needs-owner"].need, "owner-or-first-open-question")

    def test_roles_name_definitions(self):
        parsed = workflow_data.parse_statuses(RAW)
        self.assertEqual((parsed.event("takeable"), parsed.event("working"),
                          parsed.event("idea"), parsed.event("owner"), parsed.event("merged")),
                         ("ready", "in-progress", "idea", "needs-owner", "done"))

    def test_changing_a_colour_or_a_meaning_or_a_section_is_a_data_change(self):
        raw = copy.deepcopy(RAW)
        raw["definitions"]["done"].update(color="#000001", meaning="другое", section="waiting")
        parsed = workflow_data.parse_statuses(raw)
        merged = parsed.definitions["done"]
        self.assertEqual((merged.color, merged.meaning, merged.section), ("#000001", "другое", "waiting"))

    def test_the_flat_form_of_other_projects_is_not_structured(self):
        self.assertFalse(workflow_data.is_structured({"started": "in-progress", "merged": "done"}))
        self.assertFalse(workflow_data.is_structured({}))
        self.assertTrue(workflow_data.is_structured(RAW))


class Validation(unittest.TestCase):
    def refused(self, raw, text):
        with self.assertRaisesRegex(workflow_data.StatusesError, text):
            workflow_data.parse_statuses(raw)

    def test_an_unknown_top_level_key(self):
        raw = copy.deepcopy(RAW)
        raw["colours"] = {}
        self.refused(raw, "colours")

    def test_a_mix_of_the_flat_and_the_structured_form(self):
        raw = copy.deepcopy(RAW)
        raw["merged"] = "merged"
        self.refused(raw, "merged")

    def test_an_event_that_names_no_definition(self):
        raw = copy.deepcopy(RAW)
        raw["events"]["working"] = "nowhere"
        self.refused(raw, "working.*nowhere")

    def test_a_missing_role(self):
        raw = copy.deepcopy(RAW)
        del raw["events"]["idea"]
        self.refused(raw, "idea")

    def test_an_unknown_event(self):
        raw = copy.deepcopy(RAW)
        raw["events"]["dancing"] = "ready"
        self.refused(raw, "dancing")

    def test_a_bad_colour(self):
        raw = copy.deepcopy(RAW)
        raw["definitions"]["ready"]["color"] = "blue"
        self.refused(raw, "ready.*color")

    def test_a_bad_state_section_need_and_unknown_field(self):
        for field, value in (("state", "half"), ("section", "moon"), ("need", "mystery"), ("shade", "x")):
            raw = copy.deepcopy(RAW)
            raw["definitions"]["ready"][field] = value
            with self.subTest(field=field):
                self.refused(raw, f"ready.*{field}")

    def test_wrong_types(self):
        for field, value in (("with_children", "yes"), ("prepared", 1), ("meaning", ""), ("meaning", 5)):
            raw = copy.deepcopy(RAW)
            raw["definitions"]["ready"][field] = value
            with self.subTest(field=field, value=value):
                self.refused(raw, f"ready.*{field}")

    def test_need_and_need_text_exclude_each_other(self):
        raw = copy.deepcopy(RAW)
        raw["definitions"]["needs-owner"]["need_text"] = "x"
        self.refused(raw, "needs-owner.*need")

    def test_the_statuses_an_epic_takes_from_its_subtasks_take_children(self):
        for name in ("idea", "in-progress", "done"):
            with self.subTest(status=name):
                raw = copy.deepcopy(RAW)
                raw["definitions"][name]["with_children"] = False
                self.refused(raw, f"{name}.*with_children")

    def test_the_status_that_ends_a_card_is_closed(self):
        raw = copy.deepcopy(RAW)
        raw["definitions"]["done"]["state"] = "open"
        self.refused(raw, "done.*state")

    def test_the_takeable_role_needs_the_takeable_section(self):
        raw = copy.deepcopy(RAW)
        del raw["definitions"]["ready"]["section"]
        self.refused(raw, "takeable")

    def test_a_form_that_misses_a_key_or_has_a_bad_pattern(self):
        for key in RAW["form"]:
            raw = copy.deepcopy(RAW)
            del raw["form"][key]
            with self.subTest(missing=key):
                self.refused(raw, key)
        raw = copy.deepcopy(RAW)
        raw["form"]["id_pattern"] = "("
        self.refused(raw, "id_pattern")
        raw = copy.deepcopy(RAW)
        raw["form"]["parent_pattern"] = "Родитель: #[0-9]+"
        self.refused(raw, "parent_pattern.*number")
        raw = copy.deepcopy(RAW)
        raw["form"]["parent_template"] = "Родитель"
        self.refused(raw, "parent_template.*number")
        raw = copy.deepcopy(RAW)
        raw["form"]["required_sections"] = ["Цель"]
        self.refused(raw, "required_sections")


class StrictForm(unittest.TestCase):
    def refused(self, key, value, text):
        raw = copy.deepcopy(RAW)
        raw["form"][key] = value
        with self.assertRaisesRegex(workflow_data.StatusesError, text):
            workflow_data.parse_statuses(raw)

    def test_the_id_pattern_must_compose_into_the_title_pattern(self):
        self.refused("id_pattern", "(?P<id>[A-Z]+)", "id_pattern")
        self.refused("id_pattern", "(?i)[a-z]+", "id_pattern")

    def test_the_parent_template_must_round_trip_through_the_parent_pattern(self):
        self.refused("parent_template", "Foo {number}", "parent_template")
        self.refused("parent_template", "Родитель: #{number} {x}", "parent_template")
        self.refused("parent_template", "Родитель: #{number:d}{", "parent_template")

    def test_the_journal_markers_must_not_overlap(self):
        self.refused("release_prefix", RAW["form"]["claim_prefix"], "release_prefix")
        self.refused("claim_prefix", "Осв", "release_prefix")
        self.refused("owner_word_prefix", "Занята", "owner_word_prefix")

    def test_the_execution_words_must_differ(self):
        self.refused("execution_started", RAW["form"]["execution_not_started"], "execution_started")

    def test_the_header_line_prefixes_must_not_overlap(self):
        self.refused("execution_prefix", "Исполнитель: x", "form.execution_prefix.*overlap executor_prefix")

    def test_the_label_scopes_must_not_overlap(self):
        self.refused("module_scope", "status/x/", "module_scope")
        self.refused("module_scope", "stat", "module_scope")

    def test_the_executor_pattern_takes_one_word_and_not_the_no_executor_mark(self):
        self.refused("executor_pattern", ".+", "executor_pattern")
        self.refused("executor_pattern", "[A-Za-z—]+", "no_executor")
        self.refused("no_executor", "", "no_executor")


class ConfigCase(unittest.TestCase):
    def load(self, statuses_toml):
        import tempfile
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "projects").mkdir()
            (root / "projects" / "acme.toml").write_text(statuses_toml, encoding="utf-8")
            machine = root / "machine.toml"
            machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/r"\nkey = "ACME"\n'
                               'token_file = "/t"\n', encoding="utf-8")
            return config.load(machine, shared=None, projects_dir=root / "projects")

    def test_acme_toml_loads_as_the_project_table(self):
        machine = self.load(ACME.read_text(encoding="utf-8"))
        statuses = machine.projects["acme"].statuses
        self.assertTrue(workflow_data.is_structured(statuses))
        self.assertEqual(len(statuses["definitions"]), 6)

    def test_a_broken_table_stops_the_load_before_any_run(self):
        text = ACME.read_text(encoding="utf-8").replace('takeable = "ready"', 'takeable = "nowhere"')
        with self.assertRaisesRegex(config.ConfigError, "acme.*takeable.*nowhere"):
            self.load(text)

    def test_the_flat_form_still_loads(self):
        machine = self.load('[statuses]\nstarted = "in-progress"\nmerged = "done"\n')
        self.assertEqual(machine.projects["acme"].statuses, {"started": "in-progress", "merged": "done"})

    def test_a_machine_key_cannot_replace_the_structured_table_by_a_flat_one(self):
        import tempfile
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "projects").mkdir()
            (root / "projects" / "acme.toml").write_text(ACME.read_text(encoding="utf-8"), encoding="utf-8")
            machine = root / "machine.toml"
            machine.write_text('[pools.c]\nclient = "claude"\n[projects.acme]\nrepo = "/r"\nkey = "ACME"\n'
                               '[projects.acme.statuses]\nmerged = "done"\n', encoding="utf-8")
            with self.assertRaisesRegex(config.ConfigError, "acme.*statuses.*structured"):
                config.load(machine, shared=None, projects_dir=root / "projects")

    def test_a_structured_table_with_a_non_table_part_is_validated_not_taken_for_flat(self):
        self.assertTrue(workflow_data.is_structured({"events": "x"}))
        with self.assertRaisesRegex(config.ConfigError, "acme"):
            self.load('[statuses]\nevents = "x"\n')

    def test_the_event_slug_is_read_from_either_form(self):
        self.assertEqual(config.status_event({"merged": "done"}, "merged"), "done")
        self.assertEqual(config.status_event({"events": {"started": "in-progress"}, "definitions": {}}, "started"),
                         "in-progress")
        self.assertIsNone(config.status_event({"events": {}, "definitions": {}}, "merged"))
        self.assertIsNone(config.status_event({}, "merged"))


class FlowCase(RelationsCase):
    def setUp(self):
        super().setUp()
        self.statuses = workflow_data.parse_statuses(FLOW_RAW)
        for name in self.statuses.definitions:
            self.server.add_label(f"status/{name}")
        self.server.add_label("модуль/agent")
        self.template = self.dir / "task.md"
        self.template.write_text("---\nname: Задача\n---\nВетка / worktree: `<task/...>`\nИсполнитель: —\n"
                                 "Примечание: <что проверить>\n\n## Цель\nЧто нужно сделать.\n",
                                 encoding="utf-8")
        self.mark = 0

    def flow(self, modules=None, probe=None):
        return Workflow(self.issues(cache=None), self.statuses, modules={"agent": "агент"} if modules is None
                        else modules, template=self.template, batch_probe=probe)

    def body(self, extra="", live=LIVE, goal=GOAL):
        return f"{live}\n\n{goal}{extra}"

    def add(self, task_id, status, body=None, parent=None, deps=(), state="open", extra=""):
        text = self.body(extra) if body is None else body
        if parent is not None:
            text = f"Родитель: #{parent}\n" + text
        issue = self.server.add_issue(f"{task_id} — {task_id.lower()}", body=text, state=state,
                                      labels=[f"status/{status}"] if status else [])
        for dep in deps:
            self.server.deps.setdefault(issue["number"], []).append(dep)
        if parent is not None:
            self.server.deps.setdefault(parent, []).append(issue["number"])
        return issue["number"]

    def issue(self, number):
        return self.server.issues[number]

    def status_of(self, number):
        return [label["name"] for label in self.issue(number)["labels"] if label["name"].startswith("status/")]

    def writes(self):
        found = [entry for entry in self.server.log[self.mark:] if entry[0] != "GET"]
        self.mark = len(self.server.log)
        return found


class Matrix(FlowCase):
    def test_every_status_sets_its_label_and_its_state(self):
        for name, _, state, _, _, _ in EXPECTED:
            with self.subTest(status=name):
                number = self.add(f"M-{name}", "idea", extra=OWNER if name == "needs-owner" else "")
                self.flow().set_status(number, name)
                self.assertEqual(self.status_of(number), [f"status/{name}"])
                self.assertEqual(self.issue(number)["state"], "closed" if state == "closed" else "open")

    def test_an_epic_takes_its_status_from_its_subtasks(self):
        epic = self.add("E-1", "idea")
        first, second = self.add("E-2", "ready", parent=epic), self.add("E-3", "ready", parent=epic)
        self.server.deps[epic] = [first, second]
        self.flow().settle_epic(epic)
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/idea"], "open"))
        self.flow().claim(first, "hermes:one")
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/in-progress"], "open"))
        self.flow().release(first, "hermes:one", "done")
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/in-progress"], "open"))
        self.flow().set_status(second, "done")
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/done"], "closed"))
        self.flow().set_status(second, "ready")
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/in-progress"], "open"))

    def test_an_epic_whose_subtasks_are_not_started_is_an_idea_again(self):
        epic = self.add("E-4", "in-progress")
        child = self.add("E-5", "in-progress", parent=epic)
        self.server.deps[epic] = [child]
        self.flow().set_status(child, "ready")
        self.assertEqual(self.status_of(epic), ["status/idea"])

    def test_an_epic_that_waits_for_an_owner_answer_in_a_subtask_is_in_progress(self):
        epic = self.add("E-6", "idea")
        child = self.add("E-7", "idea", parent=epic, extra=OWNER)
        self.server.deps[epic] = [child]
        self.flow().set_status(child, "needs-owner")
        self.assertEqual(self.status_of(epic), ["status/in-progress"])

    def test_a_cancelled_epic_keeps_its_status(self):
        epic = self.add("E-8", "cancelled", state="closed")
        child = self.add("E-9", "ready", parent=epic)
        self.server.deps[epic] = [child]
        self.flow().claim(child, "hermes:one")
        self.assertEqual(self.status_of(epic), ["status/cancelled"])

    def test_an_unknown_status_is_refused_before_any_write(self):
        number = self.add("U-1", "idea")
        with self.assertRaises(Refused):
            self.flow().set_status(number, "finished")
        self.assertEqual(self.writes(), [])

    def test_an_epic_with_children_takes_only_the_with_children_statuses(self):
        for name, *_ in EXPECTED:
            with self.subTest(status=name):
                epic = self.add(f"P-{name}", "idea")
                child = self.add(f"P-{name}-1", "ready", parent=epic)
                self.server.deps[epic] = [child]
                self.writes()
                if name in ("idea", "in-progress"):
                    self.flow().set_status(epic, name)
                    self.assertEqual(self.status_of(epic), [f"status/{name}"])
                elif name in ("cancelled", "done"):       # allowed for a card with children, closed only when they are
                    with self.assertRaisesRegex(Refused, "cannot be closed"):
                        self.flow().set_status(epic, name)
                    self.assertEqual(self.writes(), [])
                else:
                    with self.assertRaisesRegex(Refused, "subtasks"):
                        self.flow().set_status(epic, name)
                    self.assertEqual(self.writes(), [])

    def test_a_closing_status_is_refused_while_a_dependency_is_open(self):
        for name in CLOSING:
            with self.subTest(status=name):
                blocker = self.add(f"B-{name}", "ready")
                number = self.add(f"C-{name}", "in-progress", deps=[blocker], body=None)
                self.writes()
                with self.assertRaisesRegex(Refused, "cannot be closed"):
                    self.flow().set_status(number, name)
                self.assertEqual(self.writes(), [])

    def test_starting_is_refused_while_a_blocker_is_open_and_not_in_a_batch(self):
        blocker = self.add("S-1", "in-progress")
        number = self.add("S-2", "ready", deps=[blocker])
        self.writes()
        with self.assertRaisesRegex(Refused, "S-1"):
            self.flow().set_status(number, "in-progress")
        self.assertEqual(self.writes(), [])


class Form(FlowCase):
    def refused_before_writing(self, number, status, text):
        self.writes()
        with self.assertRaisesRegex(Refused, text):
            self.flow().set_status(number, status)
        self.assertEqual(self.writes(), [])

    def test_a_prepared_status_needs_the_live_check_line(self):
        number = self.add("F-1", "idea", body="Примечание:\n\n## Цель\nx\n")
        for status in ("ready", "in-progress", "done"):
            with self.subTest(status=status):
                self.refused_before_writing(number, status, "Примечание")

    def test_a_prepared_status_needs_a_filled_goal_section(self):
        number = self.add("F-2", "idea", body="Примечание: x\n\n## Цель\n")
        self.refused_before_writing(number, "ready", "Цель")

    def test_a_dash_is_an_answer_for_the_live_check_line(self):
        number = self.add("F-0", "idea", body="Примечание: —\n\n## Цель\nx\n")
        self.flow().set_status(number, "ready")
        self.assertEqual(self.status_of(number), ["status/ready"])

    def test_a_template_placeholder_is_refused(self):
        number = self.add("F-3", "idea", body="Примечание: x\n\n## Цель\nЧто нужно сделать.\n")
        self.refused_before_writing(number, "ready", "Что нужно сделать")

    def test_a_repeated_header_field_or_section_is_refused(self):
        number = self.add("F-4", "idea", body="Примечание: x\nПримечание: y\n\n## Цель\nx\n")
        self.refused_before_writing(number, "ready", "repeat")
        number = self.add("F-5", "idea", body="Примечание: x\n\n## Цель\nx\n\n## Цель\ny\n")
        self.refused_before_writing(number, "ready", "repeat")

    def test_a_missing_template_is_a_refusal_not_a_pass(self):
        number = self.add("F-6", "idea")
        flow = self.flow()
        self.template.unlink()
        self.writes()
        with self.assertRaises(Refused):
            flow.set_status(number, "ready")
        self.assertEqual(self.writes(), [])

    def test_open_questions_stop_a_prepared_or_closing_status_and_not_an_idea(self):
        number = self.add("F-7", "idea", extra="\n## Открытые вопросы\n- что?\n")
        for status in ("ready", "done", "cancelled"):
            with self.subTest(status=status):
                self.refused_before_writing(number, status, "Открытые вопросы")
        self.flow().set_status(number, "idea")

    def test_the_owner_question_belongs_to_needs_owner_only_and_is_one_question(self):
        number = self.add("F-8", "idea", extra=OWNER)
        self.refused_before_writing(number, "ready", "Вопрос владельцу")
        self.flow().set_status(number, "needs-owner")
        many = self.add("F-9", "idea", extra="\n## Вопрос владельцу\n- один\n- два\n")
        self.refused_before_writing(many, "needs-owner", "items")
        none = self.add("F-10", "idea")
        self.refused_before_writing(none, "needs-owner", "Вопрос владельцу")

    def test_the_board_need_comes_from_the_data(self):
        flow = self.flow()
        asking = self.add("F-11", "needs-owner", extra=OWNER)
        self.assertEqual(flow.needed(flow.task(asking)), "Какой порт брать?")
        self.assertEqual(flow.needed(flow.task(self.add("F-13", "ready"))), "—")

    def test_set_body_checks_the_form_of_prepared_cards_and_keeps_header_markers(self):
        number = self.add("F-14", "in-progress", body="Родитель: #99\nНачало выполнения: да\n" + self.body())
        self.writes()
        with self.assertRaisesRegex(Refused, "Примечание"):
            self.flow().set_body(number, "Примечание:\n\n## Цель\nx\n")
        self.assertEqual(self.writes(), [])
        self.flow().set_body(number, self.body("Ещё.\n"))
        body = self.issue(number)["body"]
        self.assertIn("Начало выполнения: да", body)
        self.assertIn("Родитель: #99", body)
        self.assertIn("Ещё.", body)

    def test_set_body_reads_the_execution_marker_like_the_sections_of_a_card(self):
        old = "Примечание: x\n```\n## not a section\n```\nНачало выполнения: да\n\n## Цель\nx\n"
        number = self.add("F-18", "in-progress", body=old)
        self.flow().set_body(number, self.body("Новое.\n"))
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: да\n"))

    def test_set_body_of_ready_or_idea_restarts_the_execution_marker(self):
        number = self.add("F-15", "ready", body="Начало выполнения: да\n" + self.body())
        self.flow().set_body(number, self.body("Новое.\n"))
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: —\n"))

    def test_text_with_the_open_questions_section_is_refused_by_set_body(self):
        number = self.add("F-16", "idea")
        self.writes()
        with self.assertRaisesRegex(Refused, "Открытые вопросы"):
            self.flow().set_body(number, self.body("\n## Открытые вопросы\n- x\n"))
        self.assertEqual(self.writes(), [])

    def test_the_execution_marker_follows_the_status(self):
        number = self.add("F-17", "idea")
        flow = self.flow()
        flow.set_status(number, "ready")
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: —\n"))
        flow.set_status(number, "in-progress")
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: да\n"))
        flow.set_status(number, "done")
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: да\n"))
        flow.set_status(number, "idea")
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: —\n"))


class Create(FlowCase):
    def test_a_new_card_needs_the_owner_word_and_nothing_is_written_without_it(self):
        for word in (None, "", "  "):
            with self.subTest(word=word):
                with self.assertRaisesRegex(Refused, "owner word"):
                    self.flow().create("N-1", "Новая", "idea", "Примечание: —\n\n## Цель\nx\n", ["agent"],
                                       owner_word=word)
        self.assertEqual(self.writes(), [])

    def test_a_card_is_created_with_labels_parent_blockers_state_and_the_owner_word(self):
        parent = self.add("N-P", "idea")
        blocker = self.add("N-B", "ready")
        made = self.flow().create("N-2", "Новая", "idea", "Примечание: —\n\n## Цель\nx\n", ["agent"],
                                  parent="N-P", blocked_by=[f"#{blocker}"], owner_word="  ок   делай ")
        issue = self.issue(made.number)
        self.assertEqual(issue["title"], "N-2 — Новая")
        self.assertEqual(sorted(label["name"] for label in issue["labels"]), ["status/idea", "модуль/agent"])
        self.assertTrue(issue["body"].startswith(f"Родитель: #{parent}\n"))
        self.assertIn(made.number, self.server.deps[parent])
        self.assertEqual(self.server.deps[made.number], [blocker])
        self.assertEqual([c["body"] for c in self.server.comments[made.number]], ["Слово владельца: ок делай"])

    def test_refusals_before_the_first_write(self):
        existing = self.add("N-3", "idea")
        task = self.add("N-4", "ready")
        cases = [
            ("bad id", dict(task_id="n-5"), "ID"),
            ("duplicate", dict(task_id="N-3"), "already exists"),
            ("bad name", dict(name="a\nb"), "name"),
            ("bad status", dict(status="finished"), "finished"),
            ("no module", dict(modules=[]), "module"),
            ("unknown module", dict(modules=["zz"]), "zz"),
            ("not an epic parent", dict(parent="N-4"), "N-4"),
            ("prepared without form", dict(status="ready", body="x\n"), "Примечание"),
            ("open questions", dict(body="## Открытые вопросы\n- x\n"), "Открытые вопросы"),
            ("parent is a blocker", dict(parent="N-P", blocked_by=["N-P"]), "parent"),
        ]
        self.add("N-P", "idea")
        for name, change, text in cases:
            args = dict(task_id="N-9", name="Имя", status="idea", body="Примечание: —\n\n## Цель\nx\n",
                        modules=["agent"], owner_word="ок")
            args.update(change)
            with self.subTest(name):
                self.writes()
                with self.assertRaisesRegex(Refused, text):
                    self.flow().create(**args)
                self.assertEqual(self.writes(), [])
        self.assertIsNotNone((existing, task))

    def test_a_card_created_with_blockers_cannot_start_ahead_of_them(self):
        blocker = self.add("N-6", "ready")
        self.writes()
        with self.assertRaisesRegex(Refused, "N-6"):
            self.flow().create("N-7", "Имя", "in-progress", self.body(), ["agent"], blocked_by=["N-6"],
                               owner_word="ок")
        self.assertEqual(self.writes(), [])
        self.assertIsNotNone(blocker)


class ClaimRelease(FlowCase):
    def test_a_claim_writes_one_comment_the_label_the_executor_and_the_marker(self):
        number = self.add("C-1", "ready")
        self.flow().claim(number, "hermes:one")
        self.assertEqual([c["body"] for c in self.server.comments[number]], ["Занята: hermes:one"])
        self.assertEqual(self.status_of(number), ["status/in-progress"])
        body = self.issue(number)["body"]
        self.assertTrue(body.startswith("Начало выполнения: да\n"))
        self.assertIn("Исполнитель: hermes:one", body)

    def test_a_repeat_claim_by_the_holder_adds_no_comment(self):
        number = self.add("C-2", "ready")
        self.flow().claim(number, "hermes:one")
        self.flow().claim(number, "hermes:one")
        self.assertEqual(len(self.server.comments[number]), 1)

    def test_another_holder_is_refused_before_any_write(self):
        number = self.add("C-3", "ready")
        self.server.comments[number] = [{"id": 1, "body": "Занята: other", "html_url": "x", "assets": []}]
        self.writes()
        with self.assertRaises(ClaimLost):
            self.flow().claim(number, "hermes:one")
        self.assertEqual(self.writes(), [])

    def test_an_idea_a_closed_card_and_a_bad_executor_are_refused_before_any_write(self):
        idea = self.add("C-4", "idea")
        closed = self.add("C-5", "done", state="closed")
        ready = self.add("C-6", "ready")
        self.writes()
        for number, executor, text in ((idea, "x", "idea"), (closed, "x", "is closed"),
                                       (ready, "bad name", "executor")):
            with self.subTest(number=number):
                with self.assertRaisesRegex(Refused, text):
                    self.flow().claim(number, executor)
                self.assertEqual(self.writes(), [])

    def test_a_blocked_or_malformed_card_is_not_claimed(self):
        blocker = self.add("C-7", "ready")
        blocked = self.add("C-8", "ready", deps=[blocker])
        bad = self.add("C-9", "ready", body="Примечание:\n\n## Цель\nx\n")
        self.writes()
        for number, text in ((blocked, "C-7"), (bad, "Примечание")):
            with self.assertRaisesRegex(Refused, text):
                self.flow().claim(number, "x")
        self.assertEqual(self.writes(), [])

    def test_a_card_with_children_is_not_claimed(self):
        epic = self.add("C-10", "idea")
        self.add("C-11", "ready", parent=epic)
        with self.assertRaises(Refused):
            self.flow().claim(epic, "x")

    def test_a_blocker_whose_work_is_in_the_batch_branch_does_not_block_a_claim(self):
        epic = self.add("C-14", "idea")
        mate = self.add("C-12", "in-progress", parent=epic)
        last = self.add("C-13", "ready", parent=epic, deps=[mate])
        flow = self.flow(probe=lambda flow, task, tasks=None: task.number == mate)
        flow.claim(last, "x")
        self.assertEqual(self.status_of(last), ["status/in-progress"])

    def test_a_release_writes_the_marker_clears_the_executor_and_sets_the_status(self):
        number = self.add("C-15", "ready")
        self.flow().claim(number, "hermes:one")
        self.flow().release(number, "hermes:one", "ready")
        self.assertEqual([c["body"] for c in self.server.comments[number]],
                         ["Занята: hermes:one", "Освобождена: hermes:one"])
        self.assertEqual(self.status_of(number), ["status/ready"])
        body = self.issue(number)["body"]
        self.assertTrue(body.startswith("Начало выполнения: —\n"))
        self.assertIn("Исполнитель: —", body)
        self.assertNotIn("hermes:one", body)

    def test_a_release_to_a_later_status_keeps_the_execution_marker(self):
        number = self.add("C-16", "ready")
        self.flow().claim(number, "hermes:one")
        self.flow().release(number, "hermes:one", "done")
        body = self.issue(number)["body"]
        self.assertTrue(body.startswith("Начало выполнения: да\n"))
        self.assertIn("Исполнитель: —", body)

    def test_a_release_by_another_or_of_a_free_card_is_refused_before_any_write(self):
        number = self.add("C-17", "ready")
        free = self.add("C-18", "ready")
        self.flow().claim(number, "hermes:one")
        self.writes()
        for target, who in ((number, "hermes:two"), (free, "hermes:one")):
            with self.assertRaises(Refused):
                self.flow().release(target, who, "ready")
        self.assertEqual(self.writes(), [])

    def test_a_release_to_a_status_the_card_does_not_fit_is_refused_before_the_marker(self):
        number = self.add("C-19", "ready")
        self.flow().claim(number, "hermes:one")
        self.issue(number)["body"] += "\n## Открытые вопросы\n- x\n"
        self.writes()
        with self.assertRaisesRegex(Refused, "Открытые вопросы"):
            self.flow().release(number, "hermes:one", "ready")
        self.assertEqual(self.writes(), [])

    def test_a_finished_release_is_not_repeatable_by_the_old_holder(self):
        number = self.add("C-21", "ready")
        self.flow().claim(number, "hermes:one")
        self.flow().release(number, "hermes:one", "ready")
        self.writes()
        for status in ("ready", "done"):
            with self.assertRaisesRegex(Refused, "not assigned"):
                self.flow().release(number, "hermes:one", status)
        self.assertEqual(self.writes(), [])

    def test_a_claim_stopped_after_its_comment_is_finished_by_the_repeat_without_a_second_comment(self):
        number = self.add("C-22", "ready")
        self.server.refusals[("PUT", f"/issues/{number}/labels")] = (500, "boom")
        with self.assertRaises(PartialTransition) as stopped:
            self.flow().claim(number, "hermes:one")
        self.assertEqual([name for name, _ in stopped.exception.attached], ["claim"])
        self.flow().claim(number, "hermes:one")
        self.assertEqual([c["body"] for c in self.server.comments[number]], ["Занята: hermes:one"])
        self.assertEqual(self.status_of(number), ["status/in-progress"])
        self.assertIn("Исполнитель: hermes:one", self.issue(number)["body"])

    def test_a_release_stopped_after_its_marker_is_finished_by_the_repeat_without_a_second_marker(self):
        number = self.add("C-20", "ready")
        self.flow().claim(number, "hermes:one")
        self.server.refusals[("PUT", f"/issues/{number}/labels")] = (500, "boom")
        with self.assertRaises(PartialTransition) as stopped:
            self.flow().release(number, "hermes:one", "ready")
        self.assertIn("marker", [name for name, _ in stopped.exception.attached])
        self.flow().release(number, "hermes:one", "ready")
        self.assertEqual([c["body"] for c in self.server.comments[number]].count("Освобождена: hermes:one"), 1)
        self.assertEqual(self.status_of(number), ["status/ready"])
        self.assertIn("Исполнитель: —", self.issue(number)["body"])


class Cascade(FlowCase):
    def chain(self):
        top = self.add("K-1", "idea")
        mid = self.add("K-2", "idea", parent=top)
        child = self.add("K-3", "in-progress", parent=mid)
        return top, mid, child

    def test_a_repeat_after_a_cascade_stopped_midway_closes_the_whole_epic_chain_and_adds_nothing_to_the_journal(self):
        top, mid, child = self.chain()
        self.server.refusals[("PATCH", f"/issues/{mid}")] = (500, "boom")
        with self.assertRaises(PartialTransition) as stopped:
            self.flow().set_status(child, "done")
        self.assertEqual(self.issue(child)["state"], "closed")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("open", "open"))
        self.assertIn("set_status", str(stopped.exception))
        self.writes()
        self.flow().set_status(child, "done")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("closed", "closed"))
        self.assertEqual(self.server.comments, {})
        self.assertFalse([w for w in self.writes() if w[1].endswith("/comments")])

    def test_a_repeat_after_a_reopen_stopped_midway_opens_the_whole_chain(self):
        top, mid, child = self.chain()
        self.flow().set_status(child, "done")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("closed", "closed"))
        self.server.refusals[("PATCH", f"/issues/{top}")] = (500, "boom")
        with self.assertRaises(PartialTransition):
            self.flow().set_status(child, "ready")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("open", "closed"))
        self.flow().set_status(child, "ready")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("open", "open"))
        self.assertEqual(self.server.comments, {})

    def test_the_cascade_stops_at_a_card_that_is_not_an_epic(self):
        plain = self.add("K-4", "in-progress")
        child = self.add("K-5", "in-progress")
        self.server.deps[plain] = [child]
        self.flow().set_status(child, "done")
        self.assertEqual(self.issue(plain)["state"], "open")

    def test_a_failure_of_the_first_write_is_not_partial(self):
        _, _, child = self.chain()
        self.server.refusals[("PUT", f"/issues/{child}/labels")] = (500, "boom")
        with self.assertRaises(Exception) as stopped:
            self.flow().set_status(child, "done")
        self.assertNotIsInstance(stopped.exception, PartialTransition)

    def test_set_parent_moves_the_card_and_settles_the_old_and_the_new_parent(self):
        old = self.add("K-6", "idea")
        child = self.add("K-7", "done", parent=old, state="closed")
        self.flow().settle_epic(old)
        self.assertEqual(self.issue(old)["state"], "closed")
        new = self.add("K-8", "idea")
        self.server.deps[new] = [self.add("K-9", "ready")]
        self.flow().settle_epic(new)
        self.flow().set_parent(child, new)
        self.assertEqual(self.issue(old)["state"], "closed")      # no child left: a plain card keeps its status
        self.assertEqual(self.issue(child)["body"].splitlines()[0], f"Родитель: #{new}")
        self.assertEqual(self.issue(new)["state"], "open")
        self.assertNotIn(child, self.server.deps.get(old, []))

    def test_a_parent_must_be_an_open_card_that_takes_children(self):
        child = self.add("K-10", "ready")
        plain = self.add("K-11", "ready")
        closed = self.add("K-12", "cancelled", state="closed")
        self.writes()
        for parent, text in ((plain, "K-11"), (closed, "is closed")):
            with self.assertRaisesRegex(Refused, text):
                self.flow().set_parent(child, parent)
        self.assertEqual(self.writes(), [])

    def test_an_idea_gets_children_and_a_closed_epic_may_receive_one(self):
        child = self.add("K-13", "ready")
        idea = self.add("K-14", "idea")
        self.flow().set_parent(child, idea)
        done = self.add("K-15", "done", state="closed")
        epic = self.add("K-16", "done", state="closed", deps=[done])
        self.flow().set_parent(self.add("K-17", "ready"), epic)

    def test_block_and_unblock_settle_the_blocked_epic(self):
        epic = self.add("K-19", "idea")
        done = self.add("K-18", "done", state="closed", parent=epic)
        self.server.deps[epic] = [done]
        self.flow().settle_epic(epic)
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/done"], "closed"))
        pending = self.add("K-20", "ready")
        self.flow().block(epic, pending)
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/in-progress"], "open"))
        self.flow().unblock(epic, pending)
        self.assertEqual((self.status_of(epic), self.issue(epic)["state"]), (["status/done"], "closed"))


class Batches(FlowCase):
    def batch(self, *statuses):
        epic = self.add("B-0", "idea")
        ids = [self.add(f"B-{i}", status, parent=epic) for i, status in enumerate(statuses, 1)]
        return epic, ids

    def test_a_blocker_that_is_in_the_batch_does_not_hold_a_card(self):
        _, (first, second) = self.batch("in-progress", "ready")
        self.server.deps[second] = [first]
        flow = self.flow(probe=lambda flow, task, tasks=None: task.number == first)
        self.assertEqual([t.number for t in flow.takeable(flow.tasks())], [second])

    def test_a_blocker_that_is_not_in_the_batch_holds_it(self):
        _, (first, second) = self.batch("in-progress", "ready")
        self.server.deps[second] = [first]
        self.assertEqual(self.flow().takeable(self.flow().tasks()), [])

    def test_a_ready_blocker_holds_it_and_is_the_one_to_take(self):
        _, (first, second) = self.batch("ready", "ready")
        self.server.deps[second] = [first]
        self.assertEqual([t.number for t in self.flow().takeable(self.flow().tasks())], [first])

    def test_a_closed_blocker_and_no_blocker_do_not_hold(self):
        done = self.add("X-3", "done", state="closed")
        card = self.add("X-4", "ready", deps=[done])
        self.assertEqual([t.number for t in self.flow().takeable(self.flow().tasks())], [card])

    def test_the_batch_is_the_open_epic_of_the_card_and_the_order_follows_the_blockers(self):
        epic, (first, second, third) = self.batch("ready", "ready", "ready")
        self.server.deps[first] = [third]          # the first waits for the third; the free ones go by number
        flow = self.flow()
        self.assertEqual(flow.epic_of(flow.task(second)).number, epic)
        self.assertEqual([t.number for t in flow.batch_order(flow.task(epic))], [second, third, first])
        self.assertEqual(flow.batch_branch(flow.task(epic)), "batch/b-0")
        self.assertIsNone(flow.epic_of(flow.task(self.add("X-5", "ready"))))

    def test_a_cycle_among_the_subtasks_is_a_refusal(self):
        epic, (first, second) = self.batch("ready", "ready")
        self.server.deps[first] = [second]
        self.server.deps[second] = [first]
        with self.assertRaisesRegex(Refused, "cycle"):
            self.flow().batch_order(self.flow().task(epic))

    def test_a_closed_epic_is_no_batch(self):
        epic = self.add("Y-0", "done", state="closed")
        card = self.add("Y-2", "ready", parent=epic)
        self.assertIsNone(self.flow().epic_of(self.flow().task(card)))

    def test_a_card_is_takeable_only_when_open_ready_and_alone_in_its_status(self):
        open_ready = self.add("Z-1", "ready")
        self.add("Z-2", "ready", state="closed")
        self.add("Z-3", "idea")
        two = self.add("Z-4", "ready")
        self.server.issues[two]["labels"].append(self.server.labels["status/idea"])
        self.assertEqual([t.number for t in self.flow().takeable(self.flow().tasks())], [open_ready])


class Labels(FlowCase):
    def test_nothing_is_written_until_the_explicit_reconcile(self):
        self.server.labels.clear()
        flow = self.flow()
        flow.tasks()
        self.assertEqual(self.writes(), [])
        report = dict(flow.reconcile_labels())
        self.assertEqual(report["status/ready"], "создан")
        self.assertEqual(report["модуль/agent"], "создан")
        self.assertEqual(len([n for n in self.server.labels if n.startswith("status/")]), 6)
        ready = self.server.labels["status/ready"]
        self.assertEqual((ready["color"], ready["exclusive"], ready["description"]),
                         ("#64b5f6", True, "описана, брать можно"))
        self.assertEqual(self.server.labels["модуль/agent"]["exclusive"], False)

    def test_a_changed_definition_is_fixed_on_the_label_by_the_data_alone(self):
        self.flow().reconcile_labels()
        raw = copy.deepcopy(RAW)
        raw["definitions"]["done"].update(color="#000001", meaning="новое")
        self.statuses = workflow_data.parse_statuses(raw)
        report = dict(self.flow().reconcile_labels())
        self.assertEqual(report["status/done"], "цвет, описание")
        self.assertEqual(report["status/ready"], "есть")
        self.assertEqual(self.server.labels["status/done"]["description"], "новое")

    def test_an_obsolete_status_label_is_deleted_or_reported_with_its_holders(self):
        self.flow().reconcile_labels()
        self.server.add_label("status/old-free")
        self.server.add_label("status/old-held")
        held = self.add("L-1", None)
        self.issue(held)["labels"].append(self.server.labels["status/old-held"])
        report = dict(self.flow().reconcile_labels())
        self.assertEqual(report["status/old-free"], "удалён")
        self.assertIn(f"#{held}", report["status/old-held"])
        self.assertNotIn("status/old-free", self.server.labels)
        self.assertIn("status/old-held", self.server.labels)

    def test_labels_outside_the_scopes_are_left_alone(self):
        self.server.add_label("bug")
        self.flow().reconcile_labels()
        self.assertIn("bug", self.server.labels)

    def test_a_status_change_keeps_the_foreign_labels_and_reads_them_back(self):
        number = self.add("L-2", "idea")
        bug = self.server.add_label("bug")
        self.issue(number)["labels"].append(bug)
        self.flow().set_status(number, "ready")
        self.assertEqual(sorted(l["name"] for l in self.issue(number)["labels"]), ["bug", "status/ready"])


class Bypass(FlowCase):
    def project(self, statuses):
        return config.Project(name="acme", repo=str(self.dir), key="ACME", token_file=str(self.dir / "token"),
                              api=self.api, statuses=statuses)

    def tracker(self, statuses):
        (self.dir / "token").write_text("t\n")
        (self.dir / ".forgejo" / "issue_template").mkdir(parents=True, exist_ok=True)
        (self.dir / ".forgejo" / "issue_template" / "task.md").write_text(self.template.read_text(encoding="utf-8"),
                                                                       encoding="utf-8")
        return tracker.build(self.project(statuses))

    def test_the_ordinary_close_create_edit_and_rename_go_through_the_guards_of_the_workflow(self):
        number = self.add("T-1", "ready")
        built = self.tracker(FLOW_RAW)
        self.writes()
        for call in (lambda: built.create("no id", "b"), lambda: built.create("T-2 — x", "b", ready=True),
                     lambda: built.edit(number, "x\n## Открытые вопросы\n- q\n"),
                     lambda: built.rename(number, "T-9 — y"), lambda: built.close(number, "other")):
            with self.assertRaises(tracker.TrackerError):
                call()
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.issue(number)["state"], "open")

    def test_a_comment_that_forges_a_claim_release_or_owner_word_is_refused(self):
        number = self.add("T-3", "ready")
        built = self.tracker(RAW)
        for text in ("Занята: me", "Освобождена: me", "Слово владельца: ок"):
            with self.assertRaises(tracker.TrackerError):
                built.comment(number, text)
        built.comment(number, "обычный комментарий")
        self.assertEqual([c["body"] for c in self.server.comments[number]], ["обычный комментарий"])

    def test_the_status_move_of_a_run_goes_through_the_workflow_guards(self):
        blocker = self.add("T-4", "ready")
        number = self.add("T-5", "ready", deps=[blocker])
        built = self.tracker(RAW)
        self.writes()
        with self.assertRaises(tracker.TrackerError):
            built.set_status(number, "in-progress")
        self.assertEqual(self.writes(), [])
        built.set_status(blocker, "in-progress")
        self.assertEqual(self.status_of(blocker), ["status/in-progress"])

    def test_the_workflow_of_the_tracker_is_the_executor(self):
        built = self.tracker(RAW)
        self.assertIsInstance(built.workflow(), Workflow)

    def test_other_projects_keep_their_ordinary_api(self):
        for statuses in ({}, {"started": "in-progress"}):
            with self.subTest(statuses=statuses):
                number = self.add("T-6", "ready")
                built = self.tracker(statuses)
                self.assertNotIsInstance(built, forgejo_client.WorkflowForgejo)
                self.assertFalse(hasattr(built, "workflow"))
                built.comment(number, "Занята: me")
                built.edit(number, "новое")
                built.close(number)
                self.assertEqual(self.issue(number)["state"], "closed")
                self.assertEqual(self.issue(number)["body"], "новое")
                self.assertEqual([c["body"] for c in self.server.comments[number]], ["Занята: me"])

    def test_a_malformed_structured_table_is_not_mistaken_for_the_flat_form(self):
        (self.dir / "token").write_text("t\n")
        with self.assertRaises(tracker.TrackerError):
            tracker.build(self.project({"events": "ready"}))


class Finding(FlowCase):
    def test_find_takes_a_number_or_an_id_and_refuses_the_rest(self):
        number = self.add("Q-1", "ready")
        flow = self.flow()
        self.assertEqual(flow.find("Q-1").number, number)
        self.assertEqual(flow.find(f"#{number}").number, number)
        for text in ("Q-9", "q-1"):
            with self.assertRaises(Refused):
                flow.find(text)


if __name__ == "__main__":
    unittest.main()
