"""Forgejo relations and claim over a stateful loopback server: edges in both directions, the parent's two
representations, cycles, readback, partial writes, and competing claims."""
import json
import re
import threading
import time
import unittest

from agent_harness import tracker
from agent_harness.forgejo_issues import Issues, Refused
from agent_harness.forgejo_relations import (ClaimLost, Claims, ClaimUnconfirmed, Markers, ParentLine,
                                              PartialRelations, Relations, RelationsUnconfirmed)
from test_forgejo_issues import PREFIX, TOKEN, FakeForgejo, IssuesCase

PARENT = ParentLine(r"Parent: #(?P<number>[1-9][0-9]*)[ \t]*", "Parent: #{number}")
MARKERS = Markers(claim="Claimed: ", release="Released: ")


class RelationsServer(FakeForgejo):
    """Adds what the issue tests' server lacks: dependency writes, `blocks`, paged comments, injected faults."""

    def __init__(self):
        super().__init__()
        self.ignore_link = False             # accepts POST /dependencies and stores nothing
        self.before_comment = None           # called with (number, body) before a comment is stored
        self.landed_but_failed = set()       # (method, rest): the write lands, the answer is a 500
        self.comment_delay = 0.0
        self.lock = threading.Lock()

    def handle(self, method, rest, query, raw):
        found = re.fullmatch(r"/issues/(\d+)/(dependencies|blocks|comments)", rest)
        if found and int(found.group(1)) in self.issues:
            number, kind = int(found.group(1)), found.group(2)
            if kind == "dependencies" and method in ("POST", "DELETE"):
                target = json.loads(raw)["index"]
                if not self.ignore_link:
                    stored = self.deps.setdefault(number, [])
                    if method == "POST" and target not in stored:
                        stored.append(target)
                    if method == "DELETE" and target in stored:
                        stored.remove(target)
                return self.maybe_fail(method, rest, 201 if method == "POST" else 204, self.issues[target])
            if kind == "blocks" and method == "GET":
                found_ = [self.issues[n] for n, deps in sorted(self.deps.items()) if number in deps]
                return 200, found_ if query["page"][0] == "1" else []
            if kind == "comments" and method == "GET":
                every = self.comments.get(number, [])
                page, limit = int(query["page"][0]), int(query["limit"][0])
                return 200, every[(page - 1) * limit:page * limit]
            if kind == "comments" and method == "POST":
                time.sleep(self.comment_delay)
                with self.lock:
                    if self.before_comment:
                        self.before_comment(number, json.loads(raw)["body"])
                    status, payload = super().handle(method, rest, query, raw)
                    self.comments[number][-1]["id"] = self.next_id
                    self.next_id += 1
                return self.maybe_fail(method, rest, status, payload)
        if method == "PATCH" and re.fullmatch(r"/issues/\d+", rest):
            status, payload = super().handle(method, rest, query, raw)
            return self.maybe_fail(method, rest, status, payload)
        return super().handle(method, rest, query, raw)

    def maybe_fail(self, method, rest, status, payload):
        if (method, rest) in self.landed_but_failed:
            self.landed_but_failed.discard((method, rest))
            return 500, {"message": "answer lost after the write"}
        return status, payload

    def add_comment(self, number, body):
        comment = {"id": self.next_id, "body": body, "html_url": "http://x", "assets": []}
        self.next_id += 1
        self.comments.setdefault(number, []).append(comment)


class RelationsCase(IssuesCase):
    def setUp(self):
        super().setUp()
        self.server.shutdown()
        self.server.server_close()
        self.fresh()

    def fresh(self):
        server = RelationsServer()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.server = server
        self.api = f"http://127.0.0.1:{server.server_port}{PREFIX}"
        server.next_id = 1000

    def relations(self):
        return Relations(self.issues(cache=None), PARENT)

    def claims(self):
        return Claims(self.issues(cache=None), MARKERS)

    def card(self, title, body="", parent=None, state="open"):
        text = (f"Parent: #{parent}\n" if parent else "") + body
        return self.server.add_issue(title, body=text, state=state)["number"]

    def edges(self):
        return {n: sorted(d) for n, d in self.server.deps.items() if d}


class Directions(RelationsCase):
    def test_moving_the_parent_keeps_an_ordinary_blocker_and_drops_the_old_parent_edge(self):
        old, new, blocker, child = (self.card(f"C-{i}") for i in range(1, 5))
        self.server.issues[child]["body"] = f"Parent: #{old}\n"
        self.server.deps = {old: [child], child: [blocker]}      # old depends on child = the parent edge
        moved = self.relations().set_parent(child, new)
        self.assertEqual(self.edges(), {new: [child], child: [blocker]})
        self.assertEqual(self.server.issues[child]["body"], f"Parent: #{new}\n")
        view = self.relations().view(child)
        self.assertEqual((view.parent, view.blockers, view.blocks), (new, (blocker,), ()))
        self.assertEqual(moved.parent, new)

    def test_the_four_directions_are_read_from_both_sides(self):
        parent, child, blocker, blocked = (self.card(f"D-{i}") for i in range(1, 5))
        relations = self.relations()
        relations.set_parent(child, parent)
        relations.add_blocker(child, blocker)
        relations.add_blocker(blocked, child)
        mine = relations.view(child)
        self.assertEqual((mine.parent, mine.children, mine.blockers, mine.blocks), (parent, (), (blocker,), (blocked,)))
        up = relations.view(parent)
        self.assertEqual((up.parent, up.children, up.blockers, up.blocks), (None, (child,), (), ()))
        self.assertEqual(relations.view(blocker).blocks, (child,))
        self.assertEqual(relations.view(blocked).blockers, (child,))

    def test_blocker_is_added_once_and_a_repeat_writes_nothing(self):
        task, blocker = self.card("B-1"), self.card("B-2")
        relations = self.relations()
        relations.add_blocker(task, blocker)
        before = len(self.requests("POST", f"/issues/{task}/dependencies"))
        relations.add_blocker(task, blocker)
        self.assertEqual(len(self.requests("POST", f"/issues/{task}/dependencies")), before)
        self.assertEqual(self.edges(), {task: [blocker]})

    def test_removing_a_blocker_keeps_the_others_and_refuses_a_non_blocker_or_a_child(self):
        task, one, two, child = (self.card(f"R-{i}") for i in range(1, 5))
        relations = self.relations()
        relations.set_parent(child, task)
        relations.add_blocker(task, one)
        relations.add_blocker(task, two)
        relations.remove_blocker(task, one)
        self.assertEqual(self.edges(), {task: [two, child]})
        with self.assertRaises(Refused):
            relations.remove_blocker(task, one)
        with self.assertRaises(Refused):
            relations.remove_blocker(task, child)
        self.assertEqual(self.requests("DELETE", f"/issues/{task}/dependencies")[1:], [])

    def test_clearing_the_parent_removes_the_edge_and_the_body_line(self):
        parent, child = self.card("P-1"), self.card("P-2")
        relations = self.relations()
        relations.set_parent(child, parent)
        relations.set_parent(child, None)
        self.assertEqual(self.edges(), {})
        self.assertEqual(self.server.issues[child]["body"], "")

    def test_the_body_text_around_the_parent_line_is_kept(self):
        parent, child = self.card("K-1"), self.card("K-2", body="Owner: me\n\n## Goal\nText\n")
        self.relations().set_parent(child, parent)
        self.assertEqual(self.server.issues[child]["body"], f"Parent: #{parent}\nOwner: me\n\n## Goal\nText\n")


class Conflicts(RelationsCase):
    def refused(self, call, *args):
        before = list(self.server.log)
        with self.assertRaises(Refused):
            call(*args)
        writes = [r for r in self.server.log[len(before):] if r[0] != "GET"]
        self.assertEqual(writes, [], "a refused call writes nothing")

    def test_self_edges_are_refused(self):
        task = self.card("S-1")
        relations = self.relations()
        self.refused(relations.add_blocker, task, task)
        self.refused(relations.set_parent, task, task)

    def test_a_direct_and_a_transitive_blocker_cycle_is_refused(self):
        a, b, c = (self.card(f"Y-{i}") for i in range(1, 4))
        relations = self.relations()
        relations.add_blocker(b, a)               # a blocks b
        relations.add_blocker(c, b)               # b blocks c
        self.refused(relations.add_blocker, a, b)
        self.refused(relations.add_blocker, a, c)
        self.assertEqual(self.edges(), {b: [a], c: [b]})

    def test_parent_and_child_are_not_blockers_of_each_other(self):
        parent, child = self.card("Q-1"), self.card("Q-2")
        relations = self.relations()
        relations.set_parent(child, parent)
        self.refused(relations.add_blocker, child, parent)
        self.refused(relations.add_blocker, parent, child)

    def test_a_parent_that_is_a_descendant_is_refused(self):
        top, mid, leaf = (self.card(f"T-{i}") for i in range(1, 4))
        relations = self.relations()
        relations.set_parent(mid, top)
        relations.set_parent(leaf, mid)
        self.refused(relations.set_parent, top, leaf)
        self.refused(relations.set_parent, top, mid)

    def test_a_parent_that_already_blocks_the_task_is_refused(self):
        parent, task = self.card("W-1"), self.card("W-2")
        relations = self.relations()
        relations.add_blocker(task, parent)
        self.refused(relations.set_parent, task, parent)

    def test_a_parent_whose_edge_would_close_a_blocker_cycle_is_refused(self):
        parent, task, other = (self.card(f"V-{i}") for i in range(1, 4))
        relations = self.relations()
        relations.add_blocker(task, other)        # other blocks task
        relations.add_blocker(other, parent)      # parent blocks other => task transitively depends on parent
        self.refused(relations.set_parent, task, parent)

    def test_a_missing_issue_is_refused_before_any_write(self):
        task = self.card("M-1")
        relations = self.relations()
        self.refused(relations.add_blocker, task, 99)
        self.refused(relations.set_parent, task, 99)


class Failures(RelationsCase):
    def test_a_refused_body_write_leaves_a_visible_state_and_a_repeat_converges(self):
        old, new, child = (self.card(f"F-{i}") for i in range(1, 4))
        self.server.issues[child]["body"] = f"Parent: #{old}\n"
        self.server.deps = {old: [child]}
        self.server.refusals[("PATCH", f"/issues/{child}")] = (403, "no write")
        relations = self.relations()
        with self.assertRaises(PartialRelations) as caught:
            relations.set_parent(child, new)
        self.assertEqual([step for step, _ in caught.exception.attached], ["unlink", "link"])
        self.assertEqual(self.edges(), {new: [child]})
        problems = relations.diagnose(child)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"#{old}", problems[0])
        relations.set_parent(child, new)
        self.assertEqual(relations.diagnose(child), [])
        self.assertEqual(self.edges(), {new: [child]})
        self.assertEqual(self.server.issues[child]["body"], f"Parent: #{new}\n")

    def test_a_refused_link_after_the_unlink_is_partial_and_the_repeat_finishes(self):
        old, new, child = (self.card(f"G-{i}") for i in range(1, 4))
        self.server.issues[child]["body"] = f"Parent: #{old}\n"
        self.server.deps = {old: [child]}
        self.server.refusals[("POST", f"/issues/{new}/dependencies")] = (500, "boom")
        relations = self.relations()
        with self.assertRaises(PartialRelations) as caught:
            relations.set_parent(child, new)
        self.assertEqual([step for step, _ in caught.exception.attached], ["unlink"])
        self.assertEqual(self.edges(), {})
        self.assertEqual(len(relations.diagnose(child)), 1)
        relations.set_parent(child, new)
        self.assertEqual(self.edges(), {new: [child]})
        self.assertEqual(relations.diagnose(child), [])

    def test_a_failure_of_the_first_write_is_not_partial(self):
        parent, child = self.card("H-1"), self.card("H-2")
        self.server.refusals[("POST", f"/issues/{parent}/dependencies")] = (500, "boom")
        with self.assertRaises(tracker.TrackerError) as caught:
            self.relations().set_parent(child, parent)
        self.assertNotIsInstance(caught.exception, PartialRelations)

    def test_a_write_the_server_did_not_keep_is_an_error_not_a_success(self):
        task, blocker = self.card("L-1"), self.card("L-2")
        self.server.ignore_link = True
        with self.assertRaises(RelationsUnconfirmed):
            self.relations().add_blocker(task, blocker)

    def test_a_lost_answer_is_settled_by_readback(self):
        task, blocker = self.card("N-1"), self.card("N-2")
        self.server.landed_but_failed.add(("POST", f"/issues/{task}/dependencies"))
        relations = self.relations()
        relations.add_blocker(task, blocker)               # the edge is there: the readback decides
        self.assertEqual(self.edges(), {task: [blocker]})
        self.assertEqual(relations.view(task).blockers, (blocker,))

    def test_a_failure_stays_an_error_of_the_transport(self):
        task = self.card("E-1")
        self.server.refusals[("POST", f"/issues/{task}/dependencies")] = (403, "no scope")
        with self.assertRaises(tracker.TrackerError) as caught:
            self.relations().add_blocker(task, self.card("E-2"))
        self.assertEqual(caught.exception.status, 403)


class ClaimsCase(RelationsCase):
    def journal(self, number):
        return [c["body"] for c in self.server.comments.get(number, [])]

    def test_a_free_issue_is_claimed_and_the_holder_is_read_back(self):
        task = self.card("A-1")
        claims = self.claims()
        self.assertIsNone(claims.holder(task))
        self.assertEqual(claims.claim(task, "alice"), "alice")
        self.assertEqual(claims.holder(task), "alice")
        self.assertEqual(self.journal(task), ["Claimed: alice"])

    def test_a_repeat_claim_by_the_holder_writes_nothing(self):
        task = self.card("A-2")
        claims = self.claims()
        claims.claim(task, "alice")
        claims.claim(task, "alice")
        self.assertEqual(self.journal(task), ["Claimed: alice"])

    def test_a_claim_of_a_held_issue_is_refused_without_a_write(self):
        task = self.card("A-3")
        self.claims().claim(task, "alice")
        with self.assertRaises(ClaimLost) as caught:
            self.claims().claim(task, "bob")
        self.assertIn("alice", str(caught.exception))
        self.assertEqual(self.journal(task), ["Claimed: alice"])

    def test_a_release_by_another_executor_is_refused_without_a_write(self):
        task = self.card("A-4")
        self.claims().claim(task, "alice")
        with self.assertRaises(Refused):
            self.claims().release(task, "bob")
        self.assertEqual(self.claims().holder(task), "alice")
        self.assertEqual(self.journal(task), ["Claimed: alice"])

    def test_a_release_of_a_free_issue_is_refused(self):
        task = self.card("A-5")
        with self.assertRaises(Refused):
            self.claims().release(task, "alice")
        self.assertEqual(self.journal(task), [])

    def test_release_frees_the_issue_for_another_and_a_stale_claim_is_not_revived(self):
        task = self.card("A-6")
        claims = self.claims()
        claims.claim(task, "alice")
        self.server.add_comment(task, "Claimed: bob")          # bob lost the race earlier
        claims.release(task, "alice")
        self.assertIsNone(claims.holder(task))
        self.assertEqual(claims.claim(task, "carol"), "carol")
        self.assertEqual(claims.holder(task), "carol")

    def test_the_claim_written_first_wins_when_a_rival_lands_between_check_and_write(self):
        task = self.card("C-1")
        self.server.before_comment = lambda number, body: self.server.add_comment(number, "Claimed: bob")
        with self.assertRaises(ClaimLost) as caught:
            self.claims().claim(task, "alice")
        self.assertIn("bob", str(caught.exception))
        self.assertEqual(self.claims().holder(task), "bob")

    def test_concurrent_claims_leave_one_holder_and_one_success(self):
        task = self.card("C-2")
        self.server.comment_delay = 0.05
        names = [f"w{i}" for i in range(5)]
        barrier = threading.Barrier(len(names))
        results = {}

        def run(name):
            claims = self.claims()
            barrier.wait()
            try:
                results[name] = claims.claim(task, name)
            except ClaimLost as exc:
                results[name] = exc

        threads = [threading.Thread(target=run, args=(name,)) for name in names]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        winners = [name for name, result in results.items() if result == name]
        self.assertEqual(len(results), len(names))
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.claims().holder(task), winners[0])
        for name, result in results.items():
            if name != winners[0]:
                self.assertIsInstance(result, ClaimLost)

    def test_a_claim_whose_answer_was_lost_but_landed_is_confirmed_by_readback(self):
        task = self.card("L-1")
        self.server.landed_but_failed.add(("POST", f"/issues/{task}/comments"))
        self.assertEqual(self.claims().claim(task, "alice"), "alice")
        self.assertEqual(self.journal(task), ["Claimed: alice"])

    def test_a_claim_that_did_not_land_is_an_error_and_the_issue_stays_free(self):
        task = self.card("L-2")
        self.server.faults[("POST", f"/issues/{task}/comments")] = "drop"
        with self.assertRaises(tracker.TrackerError) as caught:
            self.claims().claim(task, "alice")
        self.assertIsNone(caught.exception.status)
        self.assertNotIsInstance(caught.exception, ClaimLost)
        self.assertIsNone(self.claims().holder(task))
        self.assertEqual(self.claims().claim(task, "alice"), "alice")

    def test_a_claim_whose_readback_failed_is_unconfirmed_and_the_repeat_is_a_noop(self):
        task = self.card("L-3")
        self.server.add_comment(task, "noise")
        original = self.server.handle
        state = {"posted": False}

        def handle(method, rest, query, raw):
            if method == "POST" and rest.endswith("/comments"):
                state["posted"] = True
            if state["posted"] and method == "GET" and rest.endswith("/comments"):
                return 503, {"message": "down"}
            return original(method, rest, query, raw)

        self.server.handle = handle
        with self.assertRaises(ClaimUnconfirmed):
            self.claims().claim(task, "alice")
        self.server.handle = original
        self.assertEqual(self.claims().claim(task, "alice"), "alice")
        self.assertEqual([b for b in self.journal(task) if b.startswith("Claimed")], ["Claimed: alice"])

    def test_a_journal_longer_than_one_page_is_read_whole(self):
        task = self.card("J-1")
        for index in range(120):
            self.server.add_comment(task, f"note {index}")
        self.server.add_comment(task, "Claimed: alice")
        self.assertEqual(self.claims().holder(task), "alice")

    def test_a_claim_of_a_rival_written_during_a_release_is_ignored_by_the_readback(self):
        task = self.card("J-2")
        claims = self.claims()
        claims.claim(task, "alice")
        self.server.before_comment = lambda number, body: (
            self.server.add_comment(number, "Claimed: bob") if body.startswith("Released") else None)
        self.assertIsNone(self.claims().release(task, "alice"))     # bob's comment is ordered before the release
        self.server.before_comment = None
        self.assertEqual(self.journal(task)[-1], "Released: alice")

    def test_a_release_whose_answer_was_lost_but_landed_is_confirmed_by_readback(self):
        task = self.card("J-3")
        claims = self.claims()
        claims.claim(task, "alice")
        self.server.landed_but_failed.add(("POST", f"/issues/{task}/comments"))
        self.assertIsNone(claims.release(task, "alice"))
        self.assertEqual(self.journal(task), ["Claimed: alice", "Released: alice"])

    def test_a_release_that_did_not_land_is_an_error_and_the_holder_stays(self):
        task = self.card("J-4")
        claims = self.claims()
        claims.claim(task, "alice")
        self.server.faults[("POST", f"/issues/{task}/comments")] = "drop"
        with self.assertRaises(tracker.TrackerError):
            claims.release(task, "alice")
        self.assertEqual(claims.holder(task), "alice")

    def test_a_release_the_journal_does_not_show_is_unconfirmed(self):
        task = self.card("J-5")
        claims = self.claims()
        claims.claim(task, "alice")
        original = self.server.handle

        def handle(method, rest, query, raw):
            if method == "POST" and rest.endswith("/comments"):
                return 201, {"id": 1, "html_url": "http://x"}          # answered, never stored
            return original(method, rest, query, raw)

        self.server.handle = handle
        with self.assertRaises(RelationsUnconfirmed):
            claims.release(task, "alice")


class RelationsRepair(RelationsCase):
    def test_a_deleted_old_parent_does_not_block_moving_the_child(self):
        gone, new, child = (self.card(f"X-{i}") for i in range(1, 4))
        self.server.issues[child]["body"] = f"Parent: #{gone}\n"
        del self.server.issues[gone]
        self.relations().set_parent(child, new)
        self.assertEqual(self.edges(), {new: [child]})

    def test_diagnose_reports_a_parent_that_also_blocks_and_two_parent_lines(self):
        parent, other, child = (self.card(f"Z-{i}") for i in range(1, 4))
        self.server.issues[child]["body"] = f"Parent: #{parent}\nParent: #{other}\n"
        self.server.deps = {parent: [child], child: [parent]}
        problems = self.relations().diagnose(child)
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("несколько строк" in p for p in problems))
        self.assertTrue(any("блокирует" in p for p in problems))

    def test_diagnose_names_a_deleted_parent_and_does_not_advise_a_repeat_that_must_fail(self):
        gone, child = self.card("U-1"), self.card("U-2")
        self.server.issues[child]["body"] = f"Parent: #{gone}\n"
        del self.server.issues[gone]
        problems = self.relations().diagnose(child)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"родителя #{gone} из тела на сервере нет", problems[0])
        self.assertIn(f"set_parent(#{child}, None)", problems[0])
        self.assertNotIn(f"set_parent(#{child}, #{gone})", problems[0])

    def test_a_deleted_ancestor_in_the_middle_of_the_chain_ends_the_walk(self):
        top, mid, new, child = (self.card(f"U-{i}") for i in range(3, 7))
        self.server.issues[new]["body"] = f"Parent: #{mid}\n"
        self.server.issues[mid]["body"] = f"Parent: #{top}\n"
        del self.server.issues[top]
        self.relations().set_parent(child, new)
        self.assertEqual(self.edges(), {new: [child]})

    def test_the_parent_chain_limit_is_exact_and_refuses_past_it(self):
        from agent_harness import forgejo_relations
        original_depth = forgejo_relations.MAX_DEPTH
        top, mid, leaf, task = (self.card(f"V-{i}") for i in range(1, 5))
        self.server.issues[leaf]["body"] = f"Parent: #{mid}\n"
        self.server.issues[mid]["body"] = f"Parent: #{top}\n"
        forgejo_relations.MAX_DEPTH = 3
        self.addCleanup(setattr, forgejo_relations, "MAX_DEPTH", original_depth)
        self.relations().set_parent(task, leaf)           # leaf, mid, top: exactly three ancestors to walk
        forgejo_relations.MAX_DEPTH = 2
        other = self.card("V-5")
        with self.assertRaises(Refused):
            self.relations().set_parent(other, leaf)

    def test_a_chain_longer_than_the_limit_refuses_instead_of_assuming_no_cycle(self):
        from agent_harness import forgejo_relations
        original_depth = forgejo_relations.MAX_DEPTH
        a, b, c, d = (self.card(f"W-{i}") for i in range(1, 5))
        self.relations().add_blocker(b, a)
        self.relations().add_blocker(c, b)
        forgejo_relations.MAX_DEPTH = 2
        self.addCleanup(setattr, forgejo_relations, "MAX_DEPTH", original_depth)
        with self.assertRaises(Refused):
            self.relations().add_blocker(d, c)          # c -> b -> a is three issues deep: no verdict on a cycle


if __name__ == "__main__":
    unittest.main()
