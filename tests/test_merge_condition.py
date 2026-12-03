"""core/merge_condition.py: the pure parts of the merge condition (the flow through offer_merge is in test_kanban_run.py)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from singlepane.core import merge_condition as mc  # noqa: E402

KEEP = "keep_if_clean_base_merge"


def flow(requires=(("reviewer:go",),), after_push="reset"):
    return SimpleNamespace(requires=requires, after_push=after_push)


def res(role, verdict, head, at="1"):
    return mc.result(role, verdict, head, at)


def merge(commit, first, second, **changes):
    return {"commit": commit, "parents": [first, second], "conflicts": False, "regenerated": False, "base": "main",
            "base_head": second, "at": "1", **changes}


class Holds(unittest.TestCase):
    def test_a_group_is_and_the_groups_are_or(self):
        f = flow((("reviewer:go", "qa:pass"), ("orchestrator:accept",)))
        self.assertFalse(mc.holds(f, [res("reviewer", "go", "h")], [], "h", "main"))
        self.assertTrue(mc.holds(f, [res("reviewer", "go", "h"), res("qa", "pass", "h")], [], "h", "main"))
        self.assertTrue(mc.holds(f, [res("orchestrator", "accept", "h")], [], "h", "main"))

    def test_the_latest_result_of_a_role_on_the_head_decides(self):
        self.assertFalse(mc.holds(flow(), [res("reviewer", "go", "h", "1"), res("reviewer", "no_go", "h", "2")], [], "h", "main"))
        self.assertTrue(mc.holds(flow(), [res("reviewer", "no_go", "h", "1"), res("reviewer", "go", "h", "2")], [], "h", "main"))

    def test_a_negative_result_of_no_head_cancels_the_earlier_approvals(self):
        self.assertFalse(mc.holds(flow(), [res("reviewer", "go", "h", "1"), res("reviewer", "no_go", None, "2")], [], "h", "main"))
        self.assertTrue(mc.holds(flow(), [res("reviewer", "no_go", None, "1"), res("reviewer", "go", "h", "2")], [], "h", "main"))

    def test_an_escalation_is_not_an_approval(self):
        self.assertFalse(mc.holds(flow(), [res("reviewer", "go", "h", "1"), res("reviewer", "escalate", "h", "2")], [], "h", "main"))

    def test_a_clean_merge_carries_the_approval_through_a_chain_of_merges(self):
        merges = [merge("m1", "a", "b1"), merge("m2", "m1", "b2")]
        self.assertTrue(mc.holds(flow(after_push=KEEP), [res("reviewer", "go", "a")], merges, "m2", "main"))
        self.assertFalse(mc.holds(flow(), [res("reviewer", "go", "a")], merges, "m2", "main"))

    def test_one_unclean_merge_in_the_chain_ends_the_carry(self):
        for bad in ({"conflicts": True}, {"regenerated": True}, {"base_head": "other"}, {"base": "dev"}):
            merges = [merge("m1", "a", "b1", **bad), merge("m2", "m1", "b2")]
            self.assertFalse(mc.holds(flow(after_push=KEEP), [res("reviewer", "go", "a")], merges, "m2", "main"), bad)

    def test_a_result_on_the_merge_itself_beats_the_carry(self):
        merges = [merge("m1", "a", "b1")]
        results = [res("reviewer", "go", "a", "1"), res("reviewer", "no_go", "m1", "2")]
        self.assertFalse(mc.holds(flow(after_push=KEEP), results, merges, "m1", "main"))

    def test_the_head_the_approval_came_from_is_the_newest_approved_other_head(self):
        results = [res("reviewer", "go", "a", "1"), res("reviewer", "go", "b", "2"), res("reviewer", "no_go", "c", "3")]
        self.assertEqual(mc.approved_before(flow(), results, [], "d", "main"), "b")
        self.assertIsNone(mc.approved_before(flow(), [res("reviewer", "no_go", "a")], [], "d", "main"))


class Results(unittest.TestCase):
    def test_board_completions_become_results(self):
        runs = [("t1", {"id": 1, "outcome": "completed", "at": "1", "metadata": {"verdict": "go", "head": "h"}}),
                ("t1", {"id": 2, "outcome": "completed", "at": "2", "metadata": {"approved_commit": "g"}}),
                ("t1", {"id": 3, "outcome": "changes_requested", "at": "3", "metadata": {}}),
                ("t2", {"id": 4, "outcome": "completed", "at": "4", "metadata": {"verdict": "go", "head": "n"}})]
        found = mc.results_of("reviewer", runs, [{"attempt": 7, "board_run": 1}], {"t2": {"from": "h", "to": "n"}})
        self.assertEqual([(r["verdict"], r["effect"], r["head"], r.get("from_head"), r["attempt"]) for r in found],
                         [("go", "positive", "h", None, 7), ("go", "positive", "g", None, None),
                          ("no_go", "negative", None, None, None), ("go", "positive", "n", "h", None)])


class ResetResults(unittest.TestCase):
    """The result of a task a reset made counts for the head the reset named, whatever head the task reports."""
    RESETS = {"t2": {"role": "reviewer", "from": "A", "to": "B"}}

    def found(self, outcome="completed", **meta):
        run = {"id": 4, "outcome": outcome, "at": "4", "metadata": meta}
        return [(r["verdict"], r["head"], r.get("from_head")) for r in mc.results_of("reviewer", [("t2", run)], (), self.RESETS)]

    def test_a_result_for_the_target_head_counts_with_the_head_it_came_from(self):
        self.assertEqual(self.found(verdict="go", head="B"), [("go", "B", "A")])

    def test_a_result_with_no_head_is_for_the_target_head(self):
        self.assertEqual(self.found(verdict="go"), [("go", "B", "A")])

    def test_a_result_for_another_head_is_not_taken(self):
        self.assertEqual(self.found(verdict="go", head="C"), [])
        self.assertEqual(self.found(verdict="no_go", head="C"), [])

    def test_a_refusal_of_the_task_is_a_no_go_of_the_target_head_only(self):
        self.assertEqual(self.found(outcome="changes_requested"), [("no_go", "B", "A")])

    def test_the_role_comes_from_the_reset_or_the_run(self):
        resets = {"t2": {"role": "qa", "from": None, "to": "B"}}
        run = {"id": 4, "outcome": "completed", "at": "4", "metadata": {"verdict": "pass", "head": "B"}}
        self.assertEqual([r["role"] for r in mc.results_of("reviewer", [("t2", run)], (), resets)], ["qa"])
        self.assertEqual([r["role"] for r in mc.results_of("reviewer", [("t9", {**run, "role": "qa"})])], ["qa"])
        self.assertEqual([r["role"] for r in mc.results_of("reviewer", [("t9", run)])], ["reviewer"])


class Settings(unittest.TestCase):
    def test_reset_values(self):
        self.assertEqual(mc.parse_reset("owner"), ("owner", None))
        self.assertEqual(mc.parse_reset("qa:full"), ("qa", "full"))
        with self.assertRaises(ValueError):
            mc.parse_reset("qa")


class GitMerges(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.git("init", "-q", "-b", "main")
        self.write("a.txt", "1\n")
        self.git("checkout", "-q", "-b", "feat")
        self.write("b.txt", "f\n")
        self.git("checkout", "-q", "main")
        self.write("a.txt", "2\n")
        self.git("checkout", "-q", "feat")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "-C", str(self.dir), *args],
                              capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.dir / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-qm", name)

    def test_a_plain_merge_is_clean_and_an_edited_one_is_not(self):
        self.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(mc.merge_flags(self.dir)[0], False)
        record = mc.merge_record(self.dir, "main", self.git("rev-parse", "main"), False, False, "1")
        self.assertEqual(record["parents"][1], self.git("rev-parse", "main"))
        (self.dir / "a.txt").write_text("edited by hand\n")
        self.git("commit", "-qa", "--amend", "--no-edit")
        self.assertEqual(mc.merge_flags(self.dir)[0], True)

    def test_a_resolved_conflict_is_not_clean(self):
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "other")
        self.write("c.txt", "x\n")
        self.git("checkout", "-q", "feat")
        self.write("a.txt", "feat\n")
        self.git("merge", "-q", "--no-edit", "main")
        (self.dir / "a.txt").write_text("resolved\n")
        self.git("commit", "-qam", "resolve")
        self.assertEqual(mc.merge_flags(self.dir)[0], True)

    def test_a_head_that_is_no_merge_has_no_record(self):
        self.assertIsNone(mc.merge_record(self.dir, "main", "x", False, False, "1"))
        self.assertEqual(mc.merge_flags(self.dir)[0], True)

    def test_flags_tell_a_clean_merge_a_hand_made_one_and_a_regenerated_one(self):
        self.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(mc.merge_flags(self.dir), (False, False))
        (self.dir / "b.txt").write_text("edited by hand\n")
        self.git("commit", "-qa", "--amend", "--no-edit")
        self.assertEqual(mc.merge_flags(self.dir), (True, False))

    def conflicted(self):
        self.write("a.txt", "feat\n")
        self.git("merge", "-q", "--no-edit", "main")           # conflicts in a.txt
        (self.dir / "a.txt").write_text("resolved\n")
        self.git("commit", "-qa", "--no-edit")

    def test_a_resolved_conflict_is_a_regeneration_only_in_a_path_the_project_regenerates(self):
        self.conflicted()
        self.assertEqual(mc.merge_flags(self.dir, ()), (True, False))
        self.assertEqual(mc.merge_flags(self.dir, ({"paths": ("b.txt",), "command": "true"},)), (True, False))
        self.assertEqual(mc.merge_flags(self.dir, ({"paths": ("a.txt",), "command": "true"},)), (True, True))

    def test_a_head_that_is_no_merge_has_flags_of_a_conflict(self):
        self.assertEqual(mc.merge_flags(self.dir), (True, False))
