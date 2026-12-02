"""`tracker_public` with the real Forgejo card-process renderer: the text it builds (the execution marker, the
executor line, the journal comments, the labels) is checked before the first write, labels included. The deny
list is synthetic; the server is the recorded-behaviour fake of the workflow tests."""
import copy
import tempfile
import unittest
from pathlib import Path

from singlepane.adapters.forgejo import client as forgejo_client
from singlepane.adapters.forgejo import workflow_data
from singlepane.adapters.forgejo.forgejo_workflow import Workflow
from singlepane.core import deny_terms, public_guard
from singlepane.settings import config
from test_forgejo_workflow import FLOW_RAW, FlowCase

TERM = "acme-secret"


def public():
    return config.Project(name="p", repo="/nowhere", key="SP", tracker="forgejo", delivery="pr", tracker_public=True)


class Rendered(FlowCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.terms = Path(folder.name) / "terms.txt"
        self.terms.write_text(TERM + "\n", encoding="utf-8")
        self.env = {deny_terms.ENV: str(self.terms)}

    def vet(self, fields):
        public_guard.check(public(), fields, env=self.env)

    def flow_with(self, **form):
        raw = copy.deepcopy(FLOW_RAW)
        raw["form"].update(form)
        return Workflow(self.issues(cache=None), workflow_data.parse_statuses(raw),
                        modules={"agent": "агент"}, template=self.template, vet=self.vet)

    def test_a_term_only_in_the_rendered_marker_blocks_set_status_before_any_write(self):
        number = self.add("G-1", "ready")
        self.writes()
        with self.assertRaises(public_guard.Blocked) as stopped:
            self.flow_with(execution_started=TERM).set_status(number, "in-progress")
        self.assertEqual(self.writes(), [])            # no label call, no body patch, no state change
        self.assertEqual(self.status_of(number), ["status/ready"])
        self.assertNotIn(TERM, str(stopped.exception) + repr(stopped.exception.fields))

    def test_the_same_card_with_a_clean_marker_proceeds(self):
        number = self.add("G-2", "ready")
        self.writes()
        self.flow_with().set_status(number, "in-progress")
        self.assertTrue(self.writes())
        self.assertEqual(self.status_of(number), ["status/in-progress"])
        self.assertTrue(self.issue(number)["body"].startswith("Начало выполнения: да\n"))

    def test_a_term_only_in_the_rendered_marker_blocks_claim_before_any_write(self):
        number = self.add("G-3", "ready")
        self.writes()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with(execution_started=TERM).claim(number, "hermes:one")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.server.comments.get(number, []), [])

    def test_a_term_in_the_executor_line_blocks_claim_before_the_journal_comment(self):
        number = self.add("G-4", "ready")
        self.writes()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with().claim(number, f"hermes:{TERM}")
        self.assertEqual(self.writes(), [])

    def test_a_clean_claim_proceeds(self):
        number = self.add("G-5", "ready")
        self.writes()
        self.flow_with().claim(number, "hermes:one")
        self.assertTrue(self.writes())

    def test_a_term_only_in_the_rendered_marker_blocks_release_before_any_write(self):
        number = self.add("G-6", "ready")
        self.flow_with().claim(number, "hermes:one")
        self.writes()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with(execution_not_started=TERM).release(number, "hermes:one", "ready")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.status_of(number), ["status/in-progress"])

    def test_a_term_in_the_new_body_blocks_set_body_before_any_write(self):
        number = self.add("G-7", "idea")
        self.writes()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with().set_body(number, self.body(f"\n{TERM}\n"))
        self.assertEqual(self.writes(), [])

    def test_a_term_in_the_owner_word_blocks_create_before_any_write(self):
        self.writes()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with().create("G-8", "Новая", "idea", "Примечание: —\n\n## Цель\nx\n", ["agent"],
                                    owner_word=f"ок {TERM}")
        self.assertEqual(self.writes(), [])

    def test_a_term_in_the_new_name_blocks_rename_before_any_write(self):
        number = self.add("G-9", "idea")
        self.writes()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with().rename(number, TERM)
        self.assertEqual(self.writes(), [])

    def test_an_unusable_list_blocks_a_clean_rendering_write(self):
        number = self.add("G-10", "ready")
        self.writes()
        self.terms.unlink()
        with self.assertRaises(public_guard.Blocked):
            self.flow_with().set_status(number, "in-progress")
        self.assertEqual(self.writes(), [])


class Wiring(unittest.TestCase):
    def test_a_guarded_forgejo_client_hands_its_check_to_the_workflow(self):
        api = "https://forge.test/api/v1/repos/o/r"
        client = forgejo_client.WorkflowForgejo(api, "t", None, FLOW_RAW)
        public_guard.Guarded(client, public())
        self.assertIsNotNone(client.workflow().vet)

    def test_an_unguarded_client_has_no_check(self):
        api = "https://forge.test/api/v1/repos/o/r"
        self.assertIsNone(forgejo_client.WorkflowForgejo(api, "t", None, FLOW_RAW).workflow().vet)
