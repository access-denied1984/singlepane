"""The acme card process as data (`projects/acme.toml` [statuses]) run by one shared executor over Forgejo issues,
relations and claims: the 11 statuses, the form, cascade, claim/release, batches, validation before any write, and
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

from agent_harness import config, tracker, workflow_data
from agent_harness.forgejo_issues import Refused
from agent_harness.forgejo_relations import ClaimLost
from agent_harness.forgejo_workflow import PartialTransition, Workflow
from test_forgejo_issues import PREFIX
from test_forgejo_relations import RelationsCase, RelationsServer

ACME = Path(__file__).resolve().parents[2] / "projects" / "acme.toml"
RAW = tomllib.loads(ACME.read_text(encoding="utf-8"))["statuses"]

# the table `tools/tracker/tracker.py` has today: name, colour, state, with_children, section, prepared
EXPECTED = [
    ("idea", "#c5cae9", "open", True, None, False),
    ("ready", "#64b5f6", "open", False, "takeable", True),
    ("in-progress", "#ffb74d", "open", False, "active", True),
    ("epic", "#7986cb", "when-dependencies-close", True, "epics", False),
    ("needs-owner", "#e57373", "open", False, "waiting", False),
    ("awaiting-merge", "#4db6ac", "open", False, "waiting", True),
    ("awaiting-live-check", "#aed581", "open", False, "active", True),
    ("in-batch", "#ce93d8", "open", False, "active", True),
    ("merged", "#81c784", "closed", False, None, True),
    ("verified-live", "#388e3c", "closed", False, None, True),
    ("cancelled", "#9e9e9e", "closed", True, None, False),
]
CLOSING = ["merged", "verified-live", "cancelled"]
WITH_CHILDREN = ["idea", "epic", "cancelled"]
OWNER = "\n## Вопрос владельцу\nКакой порт брать?\n"
LIVE = "Живая проверка: на стенде"
GOAL = "## Цель\nСделать.\n"


class Definitions(unittest.TestCase):
    def test_all_eleven_definitions_are_data_with_the_values_of_the_flat_table(self):
        parsed = workflow_data.parse_statuses(RAW)
        found = [(d.name, d.color, d.state, d.with_children, d.section, d.prepared)
                 for d in parsed.definitions.values()]
        self.assertEqual(found, EXPECTED)

    def test_needs_are_data(self):
        parsed = workflow_data.parse_statuses(RAW)
        self.assertEqual(parsed.definitions["needs-owner"].need, "owner-or-first-open-question")
        self.assertEqual(parsed.definitions["awaiting-merge"].need_text, "слово на вливание")

    def test_roles_name_definitions(self):
        parsed = workflow_data.parse_statuses(RAW)
        self.assertEqual((parsed.event("takeable"), parsed.event("working"), parsed.event("batch"),
                          parsed.event("epic"), parsed.event("idea"), parsed.event("owner")),
                         ("ready", "in-progress", "in-batch", "epic", "idea", "needs-owner"))

    def test_changing_a_colour_or_a_meaning_or_a_section_is_a_data_change(self):
        raw = copy.deepcopy(RAW)
        raw["definitions"]["merged"].update(color="#000001", meaning="другое", section="waiting")
        parsed = workflow_data.parse_statuses(raw)
        merged = parsed.definitions["merged"]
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
        del raw["events"]["batch"]
        self.refused(raw, "batch")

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

    def test_the_epic_must_close_with_its_dependencies_and_take_children(self):
        raw = copy.deepcopy(RAW)
        raw["definitions"]["epic"]["state"] = "open"
        self.refused(raw, "epic.*when-dependencies-close")
        raw = copy.deepcopy(RAW)
        raw["definitions"]["epic"]["with_children"] = False
        self.refused(raw, "epic.*with_children")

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
        self.refused("queue_prefix", "Партия:x", "form.batch_prefix.*overlap queue_prefix")
        self.refused("batch_prefix", "Исполнитель", "form.batch_prefix.*overlap executor_prefix")
        self.refused("execution_prefix", "Исполнитель: x", "form.execution_prefix.*overlap executor_prefix")
        self.refused("batch_prefix", "Очередь", "form.batch_prefix.*overlap queue_prefix")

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
        self.assertEqual(len(statuses["definitions"]), 11)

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
        self.statuses = workflow_data.parse_statuses(RAW)
        for name in self.statuses.definitions:
            self.server.add_label(f"status/{name}")
        self.server.add_label("модуль/agent")
        self.template = self.dir / "task.md"
        self.template.write_text("---\nname: Задача\n---\nВетка / worktree: `<task/...>`\nИсполнитель: —\n"
                                 "Живая проверка: <что проверить>\n\n## Цель\nЧто нужно сделать.\n",
                                 encoding="utf-8")
        self.mark = 0

    def flow(self, modules=None):
        return Workflow(self.issues(cache=None), self.statuses, modules={"agent": "агент"} if modules is None
                        else modules, template=self.template)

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
            if name == "epic":
                continue
            with self.subTest(status=name):
                number = self.add(f"M-{name}", "idea", extra=OWNER if name == "needs-owner" else "")
                self.flow().set_status(number, name)
                self.assertEqual(self.status_of(number), [f"status/{name}"])
                self.assertEqual(self.issue(number)["state"], "closed" if state == "closed" else "open")

    def test_the_epic_closes_with_its_dependencies_and_opens_without_them(self):
        lone = self.add("E-1", "idea", body="Живая проверка: —\n\n## Цель\nx\n")
        self.flow().set_status(lone, "epic")
        self.assertEqual(self.issue(lone)["state"], "open")          # no dependencies: stays open
        closed = self.add("E-2", "merged", state="closed")
        epic = self.add("E-3", "idea", deps=[closed])
        self.flow().set_status(epic, "epic")
        self.assertEqual(self.issue(epic)["state"], "closed")
        pending = self.add("E-4", "ready")
        self.server.deps[epic].append(pending)
        self.flow().set_status(epic, "epic")
        self.assertEqual(self.issue(epic)["state"], "open")

    def test_an_unknown_status_is_refused_before_any_write(self):
        number = self.add("U-1", "idea")
        with self.assertRaises(Refused):
            self.flow().set_status(number, "done")
        self.assertEqual(self.writes(), [])

    def test_an_epic_with_children_takes_only_the_with_children_statuses(self):
        for name, *_ in EXPECTED:
            with self.subTest(status=name):
                epic = self.add(f"P-{name}", "epic")
                child = self.add(f"P-{name}-1", "ready", parent=epic)
                self.server.deps[epic] = [child]
                self.writes()
                if name in ("idea", "epic"):
                    self.flow().set_status(epic, name)
                    self.assertEqual(self.status_of(epic), [f"status/{name}"])
                elif name == "cancelled":       # allowed for a card with children, closed only when they are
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

    def test_starting_is_refused_while_a_blocker_is_open_even_a_batch_one_outside_the_batch(self):
        blocker = self.add("S-1", "in-batch")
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
        number = self.add("F-1", "idea", body="Живая проверка:\n\n## Цель\nx\n")
        for status in ("ready", "in-progress", "awaiting-merge", "merged"):
            with self.subTest(status=status):
                self.refused_before_writing(number, status, "Живая проверка")

    def test_a_prepared_status_needs_a_filled_goal_section(self):
        number = self.add("F-2", "idea", body="Живая проверка: x\n\n## Цель\n")
        self.refused_before_writing(number, "ready", "Цель")

    def test_a_dash_is_an_answer_for_the_live_check_line(self):
        number = self.add("F-0", "idea", body="Живая проверка: —\n\n## Цель\nx\n")
        self.flow().set_status(number, "ready")
        self.assertEqual(self.status_of(number), ["status/ready"])

    def test_a_template_placeholder_is_refused(self):
        number = self.add("F-3", "idea", body="Живая проверка: x\n\n## Цель\nЧто нужно сделать.\n")
        self.refused_before_writing(number, "ready", "Что нужно сделать")

    def test_a_repeated_header_field_or_section_is_refused(self):
        number = self.add("F-4", "idea", body="Живая проверка: x\nЖивая проверка: y\n\n## Цель\nx\n")
        self.refused_before_writing(number, "ready", "repeat")
        number = self.add("F-5", "idea", body="Живая проверка: x\n\n## Цель\nx\n\n## Цель\ny\n")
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
        for status in ("ready", "merged", "cancelled"):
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
        waiting = self.add("F-12", "awaiting-merge")
        self.assertEqual(flow.needed(flow.task(asking)), "Какой порт брать?")
        self.assertEqual(flow.needed(flow.task(waiting)), "слово на вливание")
        self.assertEqual(flow.needed(flow.task(self.add("F-13", "ready"))), "—")

    def test_set_body_checks_the_form_of_prepared_cards_and_keeps_header_markers(self):
        number = self.add("F-14", "in-progress", body="Родитель: #99\nНачало выполнения: да\n" + self.body())
        self.writes()
        with self.assertRaisesRegex(Refused, "Живая проверка"):
            self.flow().set_body(number, "Живая проверка:\n\n## Цель\nx\n")
        self.assertEqual(self.writes(), [])
        self.flow().set_body(number, self.body("Ещё.\n"))
        body = self.issue(number)["body"]
        self.assertIn("Начало выполнения: да", body)
        self.assertIn("Родитель: #99", body)
        self.assertIn("Ещё.", body)

    def test_set_body_reads_the_execution_marker_like_the_sections_of_a_card(self):
        old = "Живая проверка: x\n```\n## not a section\n```\nНачало выполнения: да\n\n## Цель\nx\n"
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
        flow.set_status(number, "awaiting-merge")
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: да\n"))
        flow.set_status(number, "idea")
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: —\n"))


class Create(FlowCase):
    def test_a_new_card_needs_the_owner_word_and_nothing_is_written_without_it(self):
        for word in (None, "", "  "):
            with self.subTest(word=word):
                with self.assertRaisesRegex(Refused, "owner word"):
                    self.flow().create("N-1", "Новая", "idea", "Живая проверка: —\n\n## Цель\nx\n", ["agent"],
                                       owner_word=word)
        self.assertEqual(self.writes(), [])

    def test_a_card_is_created_with_labels_parent_blockers_state_and_the_owner_word(self):
        parent = self.add("N-P", "epic")
        blocker = self.add("N-B", "ready")
        made = self.flow().create("N-2", "Новая", "idea", "Живая проверка: —\n\n## Цель\nx\n", ["agent"],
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
            ("bad status", dict(status="done"), "done"),
            ("no module", dict(modules=[]), "module"),
            ("unknown module", dict(modules=["zz"]), "zz"),
            ("not an epic parent", dict(parent="N-4"), "N-4"),
            ("prepared without form", dict(status="ready", body="x\n"), "Живая проверка"),
            ("open questions", dict(body="## Открытые вопросы\n- x\n"), "Открытые вопросы"),
            ("parent is a blocker", dict(parent="N-P", blocked_by=["N-P"]), "parent"),
        ]
        self.add("N-P", "epic")
        for name, change, text in cases:
            args = dict(task_id="N-9", name="Имя", status="idea", body="Живая проверка: —\n\n## Цель\nx\n",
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
        closed = self.add("C-5", "merged", state="closed")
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
        bad = self.add("C-9", "ready", body="Живая проверка:\n\n## Цель\nx\n")
        self.writes()
        for number, text in ((blocked, "C-7"), (bad, "Живая проверка")):
            with self.assertRaisesRegex(Refused, text):
                self.flow().claim(number, "x")
        self.assertEqual(self.writes(), [])

    def test_a_card_with_children_is_not_claimed(self):
        epic = self.add("C-10", "epic")
        self.add("C-11", "ready", parent=epic)
        with self.assertRaises(Refused):
            self.flow().claim(epic, "x")

    def test_a_card_of_the_same_batch_in_batch_does_not_block_a_claim(self):
        mate = self.add("C-12", "in-batch")
        check = self.add("C-13", "ready", deps=[mate])
        self.add("C-14", "epic", body="Партия: batch/x\nОчередь: C-12, C-13\n\n## Цель\nx\n")
        self.flow().claim(check, "x")
        self.assertEqual(self.status_of(check), ["status/in-progress"])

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
        self.flow().release(number, "hermes:one", "awaiting-merge")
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
        for status in ("ready", "awaiting-merge"):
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
        top = self.add("K-1", "epic")
        mid = self.add("K-2", "epic", parent=top)
        child = self.add("K-3", "in-progress", parent=mid)
        return top, mid, child

    def test_a_repeat_after_a_cascade_stopped_midway_closes_the_whole_epic_chain_and_adds_nothing_to_the_journal(self):
        top, mid, child = self.chain()
        self.server.refusals[("PATCH", f"/issues/{mid}")] = (500, "boom")
        with self.assertRaises(PartialTransition) as stopped:
            self.flow().set_status(child, "merged")
        self.assertEqual(self.issue(child)["state"], "closed")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("open", "open"))
        self.assertIn("set_status", str(stopped.exception))
        self.writes()
        self.flow().set_status(child, "merged")
        self.assertEqual((self.issue(mid)["state"], self.issue(top)["state"]), ("closed", "closed"))
        self.assertEqual(self.server.comments, {})
        self.assertFalse([w for w in self.writes() if w[1].endswith("/comments")])

    def test_a_repeat_after_a_reopen_stopped_midway_opens_the_whole_chain(self):
        top, mid, child = self.chain()
        self.flow().set_status(child, "merged")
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
        self.flow().set_status(child, "merged")
        self.assertEqual(self.issue(plain)["state"], "open")

    def test_a_failure_of_the_first_write_is_not_partial(self):
        _, _, child = self.chain()
        self.server.refusals[("PUT", f"/issues/{child}/labels")] = (500, "boom")
        with self.assertRaises(Exception) as stopped:
            self.flow().set_status(child, "merged")
        self.assertNotIsInstance(stopped.exception, PartialTransition)

    def test_set_parent_moves_the_card_and_settles_the_old_and_the_new_parent(self):
        old = self.add("K-6", "epic")
        child = self.add("K-7", "merged", parent=old, state="closed")
        self.flow().set_status(old, "epic")
        self.assertEqual(self.issue(old)["state"], "closed")
        new = self.add("K-8", "epic")
        self.server.deps[new] = [self.add("K-9", "ready")]
        self.flow().set_status(new, "epic")
        self.flow().set_parent(child, new)
        self.assertEqual(self.issue(old)["state"], "open")        # no child left: an epic without dependencies is open
        self.assertEqual(self.issue(child)["body"].splitlines()[0], f"Родитель: #{new}")
        self.assertEqual(self.issue(new)["state"], "open")
        self.assertNotIn(child, self.server.deps.get(old, []))

    def test_a_parent_must_be_an_open_card_that_takes_children(self):
        child = self.add("K-10", "ready")
        plain = self.add("K-11", "ready")
        closed = self.add("K-12", "merged", state="closed")
        self.writes()
        for parent, text in ((plain, "K-11"), (closed, "is closed")):
            with self.assertRaisesRegex(Refused, text):
                self.flow().set_parent(child, parent)
        self.assertEqual(self.writes(), [])

    def test_an_idea_gets_children_and_a_closed_epic_may_receive_one(self):
        child = self.add("K-13", "ready")
        idea = self.add("K-14", "idea")
        self.flow().set_parent(child, idea)
        done = self.add("K-15", "merged", state="closed")
        epic = self.add("K-16", "epic", state="closed", deps=[done])
        self.flow().set_parent(self.add("K-17", "ready"), epic)

    def test_block_and_unblock_settle_the_blocked_epic(self):
        done = self.add("K-18", "merged", state="closed")
        epic = self.add("K-19", "epic", deps=[done])
        self.flow().set_status(epic, "epic")
        self.assertEqual(self.issue(epic)["state"], "closed")
        pending = self.add("K-20", "ready")
        self.flow().block(epic, pending)
        self.assertEqual(self.issue(epic)["state"], "open")
        self.flow().unblock(epic, pending)
        self.assertEqual(self.issue(epic)["state"], "closed")


class Batches(FlowCase):
    def batch(self, *statuses):
        ids = [self.add(f"B-{i}", status) for i, status in enumerate(statuses, 1)]
        order = ", ".join(f"B-{i}" for i in range(1, len(ids) + 1))
        holder = self.add("B-0", "epic", body=f"Партия: batch/x\nОчередь: {order}\n\n## Цель\nx\n")
        return holder, ids

    def test_an_in_batch_blocker_of_the_same_batch_does_not_hold_a_card(self):
        _, (first, second) = self.batch("in-batch", "ready")
        self.server.deps[second] = [first]
        self.assertEqual([t.number for t in self.flow().takeable(self.flow().tasks())], [second])

    def test_an_in_batch_blocker_outside_the_batch_holds_it(self):
        outsider = self.add("X-1", "in-batch")
        card = self.add("X-2", "ready", deps=[outsider])
        self.assertEqual(self.flow().takeable(self.flow().tasks()), [])
        self.assertIsNotNone(card)

    def test_a_ready_blocker_of_the_same_batch_holds_it(self):
        _, (first, second) = self.batch("ready", "ready")
        self.server.deps[second] = [first]
        self.assertEqual([t.number for t in self.flow().takeable(self.flow().tasks())], [first])

    def test_a_closed_blocker_and_no_blocker_do_not_hold(self):
        done = self.add("X-3", "merged", state="closed")
        card = self.add("X-4", "ready", deps=[done])
        self.assertEqual([t.number for t in self.flow().takeable(self.flow().tasks())], [card])

    def test_the_batch_mates_are_those_of_the_queue_that_holds_the_card(self):
        holder, (first, second, third) = self.batch("in-batch", "ready", "ready")
        flow = self.flow()
        mates = flow.batch_mates(flow.task(second))
        self.assertEqual(mates, {first, second, third})
        stranger = self.add("X-5", "ready")
        self.assertEqual(flow.batch_mates(flow.task(stranger)), set())
        self.assertIsNotNone(holder)

    def test_a_closed_queue_holder_is_no_batch(self):
        mate = self.add("Y-1", "in-batch")
        card = self.add("Y-2", "ready", deps=[mate])
        self.add("Y-0", "epic", state="closed", body="Партия: b\nОчередь: Y-1, Y-2\n\n## Цель\nx\n")
        self.assertEqual(self.flow().takeable(self.flow().tasks()), [])
        self.assertIsNotNone(card)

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
        self.assertEqual(len([n for n in self.server.labels if n.startswith("status/")]), 11)
        ready = self.server.labels["status/ready"]
        self.assertEqual((ready["color"], ready["exclusive"], ready["description"]),
                         ("#64b5f6", True, "описана, брать можно"))
        self.assertEqual(self.server.labels["модуль/agent"]["exclusive"], False)

    def test_a_changed_definition_is_fixed_on_the_label_by_the_data_alone(self):
        self.flow().reconcile_labels()
        raw = copy.deepcopy(RAW)
        raw["definitions"]["merged"].update(color="#000001", meaning="новое")
        self.statuses = workflow_data.parse_statuses(raw)
        report = dict(self.flow().reconcile_labels())
        self.assertEqual(report["status/merged"], "цвет, описание")
        self.assertEqual(report["status/ready"], "есть")
        self.assertEqual(self.server.labels["status/merged"]["description"], "новое")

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

    def test_a_structured_project_refuses_the_ordinary_close_create_edit_and_rename(self):
        number = self.add("T-1", "ready")
        built = self.tracker(RAW)
        for call in (lambda: built.close(number), lambda: built.create("T-2 — x", "b"),
                     lambda: built.edit(number, "b"), lambda: built.rename(number, "T-1 — y")):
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
                self.assertNotIsInstance(built, tracker.WorkflowForgejo)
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


OLD = Path(os.environ.get("OLD_TRACKER", "/repo/tools/tracker/tracker.py"))
OLD_TEMPLATE = OLD.parent.parent.parent / ".forgejo" / "issue_template" / "task.md"
GOOD = "Живая проверка: x\n\n## Цель\nx\n"
BODIES = {
    "good": GOOD,
    "no live check": "Живая проверка:\n\n## Цель\nx\n",
    "dash": "Живая проверка: —\n\n## Цель\nx\n",
    "empty goal": "Живая проверка: x\n\n## Цель\n",
    "placeholder": GOOD + "\nЧто нужно сделать, и как понять, что готово.\n",
    "open questions": GOOD + "\n## Открытые вопросы\n- x\n",
    "owner question": GOOD + OWNER,
    "two questions": GOOD + "\n## Вопрос владельцу\n- один\n- два\n",
    "duplicate field": "Живая проверка: x\nЖивая проверка: y\n\n## Цель\nx\n",
    "duplicate section": GOOD + "\n## Цель\ny\n",
    "started": "Начало выполнения: да\n" + GOOD,
}


SAMPLE = ("ready", "needs-owner", "in-progress", "epic", "merged", "cancelled")


class UnpagedComments(RelationsServer):
    """The old CLI reads a journal without paging; the server answers it whole."""

    def handle(self, method, rest, query, raw):
        if method == "GET" and re.fullmatch(r"/issues/\d+/comments", rest) and "page" not in query:
            return 200, self.comments.get(int(rest.split("/")[2]), [])
        return super().handle(method, rest, query, raw)


@unittest.skipUnless(OLD.is_file() and OLD_TEMPLATE.is_file(), "tools/tracker/tracker.py is not at /repo")
class Differential(FlowCase):
    """The old `tracker.py` CLI and the new executor, each on its own copy of the same cards: the same accept or
    refuse, and the same cards afterwards (labels, state, body, comments, edges)."""

    def setUp(self):
        super().setUp()
        self.template = OLD_TEMPLATE

    def fresh(self):
        server = UnpagedComments()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.server = server
        self.api = f"http://127.0.0.1:{server.server_port}{PREFIX}"
        server.next_id = 1000

    def twin(self):
        self.fresh()
        for name in self.statuses.definitions:
            self.server.add_label(f"status/{name}")
        self.server.add_label("модуль/agent")

    def state(self):
        server = self.server
        return ({n: (i["state"], i["title"], sorted(label["name"] for label in i["labels"]), i["body"])
                 for n, i in server.issues.items()},
                {n: sorted(d) for n, d in server.deps.items() if d},
                {n: [c["body"] for c in cs] for n, cs in server.comments.items()})

    def old(self, *arguments):
        token = self.dir / "old-token"
        token.write_text("t\n")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.dir), "FORGEJO_TOKEN_FILE": str(token),
               "FORGEJO_URL": self.api.removesuffix(PREFIX), "FORGEJO_REPO": "o/r",
               "FORGEJO_CACHE": str(self.dir / "old-cache.json")}
        done = subprocess.run([sys.executable, str(OLD), *arguments], env=env, capture_output=True, text=True,
                              timeout=60, cwd=str(self.dir))
        self.assertIn(done.returncode, (0, 1), done.stderr)
        if done.returncode == 1:
            self.assertTrue(done.stderr.startswith("tracker: ") and "Traceback" not in done.stderr, done.stderr)
        return done.returncode == 0

    def new(self, call):
        try:
            call(self.flow())
        except (Refused, ClaimLost):
            return False
        return True

    def compare(self, build, old_arguments, call, label):
        self.twin()
        ids = build()
        accepted = self.new(call)
        new_state = self.state()
        self.twin()
        build()
        refused_by_old = not self.old(*old_arguments)
        self.assertEqual(accepted, not refused_by_old, f"{label}: accept/refuse differ (new accepted={accepted})")
        self.assertEqual(new_state, self.state(), f"{label}: the cards differ afterwards")
        return ids

    def test_every_body_shape_against_every_status(self):
        for shape, body in BODIES.items():
            for status in SAMPLE:
                def build(body=body):
                    self.add("D-1", "idea", body=body)
                self.compare(build, ("status", "D-1", status), lambda flow, s=status: flow.set_status("D-1", s),
                             f"{shape} -> {status}")

    def test_relations_against_statuses(self):
        def alone(kind):
            def build():
                blocker_state = {"open": "open", "closed": "closed"}[kind]
                blocker = self.add("D-2", "merged" if kind == "closed" else "ready", state=blocker_state)
                self.add("D-1", "ready", deps=[blocker])
            return build

        def child():
            parent = self.add("D-1", "epic")
            self.add("D-2", "ready", parent=parent)

        def child_closed():
            parent = self.add("D-1", "epic")
            self.add("D-2", "merged", parent=parent, state="closed")

        def batch_mate():
            mate = self.add("D-2", "in-batch")
            self.add("D-1", "ready", deps=[mate])
            self.add("D-0", "epic", body="Партия: b/x\nОчередь: D-2, D-1\n\n## Цель\nx\n")

        def batch_stranger():
            mate = self.add("D-2", "in-batch")
            self.add("D-1", "ready", deps=[mate])

        builds = {"open blocker": alone("open"), "closed blocker": alone("closed"), "open child": child,
                  "closed child": child_closed, "batch mate": batch_mate, "batch stranger": batch_stranger}
        for kind, build in builds.items():
            for status in SAMPLE:
                self.compare(build, ("status", "D-1", status), lambda flow, s=status: flow.set_status("D-1", s),
                             f"{kind} -> {status}")

    def test_the_cascade_against_the_chain(self):
        def chain():
            top = self.add("D-1", "epic")
            mid = self.add("D-2", "epic", parent=top)
            self.add("D-3", "in-progress", parent=mid)
        for status in ("merged", "verified-live", "cancelled", "ready", "in-progress", "awaiting-merge"):
            self.compare(chain, ("status", "D-3", status), lambda flow, s=status: flow.set_status("D-3", s),
                         f"chain -> {status}")

    def test_body_parent_and_block_against_the_old_cli(self):
        new_bodies = {"same": GOOD + "Ещё.\n", "no live check": "Живая проверка:\n\n## Цель\nx\n",
                      "open questions": GOOD + "\n## Открытые вопросы\n- x\n", "with marker": "Начало выполнения: —\n" + GOOD,
                      "fenced": "Живая проверка: x\n```\n## no\n```\nНачало выполнения: да\n\n## Цель\nx\n"}
        for status in ("idea", "ready", "in-progress", "awaiting-merge", "merged"):
            for shape, text in new_bodies.items():
                def build(status=status):
                    self.add("D-1", status, body="Начало выполнения: да\n" + GOOD,
                             state="closed" if status == "merged" else "open")
                self.dir.joinpath("new-body.md").write_text(text, encoding="utf-8")
                self.compare(build, ("body", "D-1", "--file", str(self.dir / "new-body.md")),
                             lambda flow, text=text: flow.set_body("D-1", text), f"body {shape} on {status}")

        def two(first, second):
            def build():
                self.add("D-1", first)
                self.add("D-2", second)
            return build
        for first, second in (("ready", "epic"), ("ready", "idea"), ("ready", "ready"), ("ready", "merged"),
                              ("epic", "ready"), ("idea", "idea")):
            build = two(first, second)
            self.compare(build, ("parent", "D-1", "D-2"), lambda flow: flow.set_parent("D-1", "D-2"),
                         f"parent {first} under {second}")
            self.compare(build, ("block", "D-1", "--by", "D-2"), lambda flow: flow.block("D-1", "D-2"),
                         f"block {first} by {second}")

    def test_claim_and_release_against_the_journal(self):
        def ready():
            self.add("D-1", "ready")

        def held():
            number = self.add("D-1", "ready")
            self.server.comments[number] = [{"id": 1, "body": "Занята: other", "html_url": "x", "assets": []}]

        def blocked():
            self.add("D-1", "ready", deps=[self.add("D-2", "ready")])

        for name, build in (("free", ready), ("held", held), ("blocked", blocked), ("idea", lambda: self.add("D-1", "idea")),
                            ("closed", lambda: self.add("D-1", "merged", state="closed"))):
            self.compare(build, ("claim", "D-1", "me"), lambda flow: flow.claim("D-1", "me"), f"claim {name}")
        for status in ("ready", "idea", "awaiting-merge", "merged", "needs-owner", "epic"):
            def mine():
                number = self.add("D-1", "ready")
                self.server.comments[number] = [{"id": 1, "body": "Занята: me", "html_url": "x", "assets": []}]
                self.issue(number)["body"] = "Начало выполнения: да\nИсполнитель: me\n\n" + GOOD
            self.compare(mine, ("release", "D-1", "me", status), lambda flow, s=status: flow.release("D-1", "me", s),
                         f"release -> {status}")
            self.compare(mine, ("release", "D-1", "you", status), lambda flow, s=status: flow.release("D-1", "you", s),
                         f"release by another -> {status}")


if __name__ == "__main__":
    unittest.main()
