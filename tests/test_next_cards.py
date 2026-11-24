#!/usr/bin/env python3
"""`harness tick`: which cards start by themselves. A blocker only has to have an open PR (the card is stacked on it)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent_harness.settings import config  # noqa: E402
from agent_harness.core import delivery, next_cards, planning  # noqa: E402


class FakeTracker:
    """Cards: number -> (status, mine, [(blocker number, closed)])."""
    def __init__(self, cards):
        self.cards = cards



class FakePort:
    """The planning port of those cards: takeable when to-do and mine; a blocker is settled when closed or in a column
    of `settled`. Nothing here knows a pull request: the delivery is a separate object."""
    def __init__(self, cards, settled=()):
        self.cards, self.settled = cards, set(settled)

    def access(self):
        return planning.Access(True)

    def card(self, number):
        status, mine, blockers = self.cards[number]
        if status != "to-do" or not mine:
            return planning.Card(number, False, "not-ready" if status != "to-do" else "owned")
        return planning.Card(number, True, None, title=f"Card {number}", blockers=tuple(
            planning.Blocker(n, closed is True or (isinstance(closed, str) and closed in self.settled))
            for n, closed in blockers))


def card(status="to-do", mine=True, blockers=()):
    return (status, mine, list(blockers))


PRS = [{"number": 455, "title": "feat(device): queue [P-1528]", "headRefName": "feat/p-1528/device-state-queue",
        "baseRefName": "release-19-11"},
       {"number": 467, "title": "feat(rule): counters", "headRefName": "feat/p-1534/threshold-counters-redis",
        "baseRefName": "feat/p-1528/device-state-queue"},
       {"number": 483, "title": "fix: keep messages", "headRefName": "feat/p-1537/apply-state",
        "baseRefName": "feat/p-1528/device-state-queue"}]
# 1537 stacked on 1534 stacked on 1528: one chain
CHAIN = [dict(PRS[0]), dict(PRS[1]), dict(PRS[2], baseRefName="feat/p-1534/threshold-counters-redis")]


def planned(cards, allowed, started=(), prs=PRS, settled=(), failed=()):
    ways = delivery.for_project(config.Project(name="p", repo="/r", key="P", delivery="pr"), prs)
    entries = [{"kind": "card", "project": "p", "number": n} for n in allowed]
    return planning.plan(FakePort(cards, settled), entries, ways, busy=set(started) | ways.busy(), failed=set(failed))


def ready(cards, allowed, started=(), prs=PRS, settled=(), failed=()):
    plan = planned(cards, allowed, started, prs, settled, failed)
    return [(n, plan.prepared.get(n, [])) for n in plan.ready]


class Ready(unittest.TestCase):
    def test_blockers_whose_prs_are_side_by_side_hold_the_card_back(self):
        # 467 and 483 both sit on 455: no branch holds all three, a PR on top would show the other's code
        cards = {1530: card(blockers=[(1528, False), (1534, False), (1537, False)])}
        self.assertEqual(ready(cards, [1530]), [])

    def test_blockers_whose_prs_form_one_chain_stack_the_card_on_the_top_one(self):
        cards = {1530: card(blockers=[(1528, False), (1534, False), (1537, False)])}
        self.assertEqual(ready(cards, [1530], prs=CHAIN), [(1530, [483])])

    def test_a_chain_member_below_is_enough_when_only_it_blocks(self):
        cards = {1530: card(blockers=[(1528, False), (1534, False)])}
        self.assertEqual(ready(cards, [1530], prs=CHAIN), [(1530, [467])])

    def test_two_open_prs_on_the_release_hold_the_card_back(self):
        prs = [PRS[0], {"number": 464, "title": "x", "headRefName": "feat/p-1532/site", "baseRefName": "release-19-11"}]
        cards = {1535: card(blockers=[(1528, False), (1532, False)])}
        self.assertEqual(ready(cards, [1535], prs=prs), [])

    def test_a_closed_blocker_needs_no_pr(self):
        cards = {1530: card(blockers=[(1527, True), (1528, False)])}
        self.assertEqual(ready(cards, [1530]), [(1530, [455])])

    def test_a_blocker_that_is_merged_needs_no_pr(self):
        cards = {1530: card(blockers=[(1511, "deployed-for-testing"), (1528, False)])}
        self.assertEqual(ready(cards, [1530], settled=["deployed-for-testing"]), [(1530, [455])])
        self.assertEqual(ready(cards, [1530]), [])      # without the setting a merged-but-not-done blocker waits

    def test_a_card_without_blockers_starts_alone(self):
        self.assertEqual(ready({1530: card()}, [1530]), [(1530, [])])

    def test_an_open_blocker_without_a_pr_holds_the_card_back(self):
        cards = {1530: card(blockers=[(1528, False), (1999, False)])}
        self.assertEqual(ready(cards, [1530]), [])

    def test_only_listed_cards_start_and_in_the_listed_order(self):
        cards = {1530: card(), 1533: card(), 1999: card()}
        self.assertEqual([n for n, _ in ready(cards, [1533, 1530])], [1533, 1530])

    def test_a_card_that_is_not_to_do_or_not_mine_is_left_alone(self):
        cards = {1530: card(status="in-progress"), 1533: card(mine=False), 1535: card(status="done")}
        self.assertEqual(ready(cards, [1530, 1533, 1535]), [])

    def test_a_started_card_or_one_with_an_open_pr_is_not_started_again(self):
        cards = {1530: card(), 1528: card(), 1531: card()}
        self.assertEqual([n for n, _ in ready(cards, [1530, 1528, 1531], started=[1530])], [1531])

    def test_a_chain_waits_for_the_card_before_it(self):
        # 1533 is blocked by 1530, which has no PR yet: it starts after 1530 got one
        cards = {1530: card(), 1533: card(blockers=[(1530, False)])}
        self.assertEqual(ready(cards, [1530, 1533]), [(1530, [])])


REF = lambda number: f"ACME-{number}"


class Cycles(unittest.TestCase):
    def test_a_cycle_is_told_once_until_it_changes(self):
        notes, told = [], {}
        next_cards.report_cycles({"Map": [1, 2]}, told, notes.append, REF)
        next_cards.report_cycles({"Map": [1, 2]}, told, notes.append, REF)
        self.assertEqual(len(notes), 1)
        self.assertIn("Map", notes[0])
        self.assertIn("ACME-1", notes[0])
        next_cards.report_cycles({"Map": [1, 2, 3]}, told, notes.append, REF)
        self.assertEqual(len(notes), 2)

    def test_a_cycle_that_is_gone_is_forgotten(self):
        told = {"Map": [1, 2]}
        next_cards.report_cycles({}, told, lambda text: None, REF)
        self.assertEqual(told, {})


class Waiting(unittest.TestCase):
    def test_blockers_side_by_side_wait_for_an_incomplete_stack_and_say_so(self):
        cards = {1530: card(blockers=[(1528, False), (1534, False), (1537, False)])}
        self.assertEqual(planned(cards, [1530]).waiting, {1530: planning.Wait("stack", (1528, 1534, 1537))})

    def test_a_blocker_without_a_pr_waits_for_the_blocker_not_for_a_stack(self):
        cards = {1530: card(blockers=[(1528, False), (1999, False)])}
        self.assertEqual(planned(cards, [1530]).waiting, {1530: planning.Wait("external-blocker", (1528, 1999))})

    def test_a_card_with_its_own_pr_or_a_run_is_busy_and_a_failed_start_is_told_apart(self):
        cards = {1528: card(), 1530: card(), 1531: card()}
        waits = planned(cards, [1528, 1530, 1531], started=[1530], failed=[1531]).waiting
        self.assertEqual(waits, {1528: planning.Wait("busy"), 1530: planning.Wait("busy"), 1531: planning.Wait("failed")})

    def test_the_planner_holds_a_card_with_an_open_blocker_when_no_delivery_stacks_it(self):
        entries = [{"kind": "card", "project": "p", "number": 1530}]
        cards = {1530: card(blockers=[(1528, False)])}
        self.assertEqual(planning.plan(FakePort(cards), entries).waiting, {1530: planning.Wait("external-blocker", (1528,))})

    def test_a_missing_gh_answer_is_no_permission(self):
        # a project that does not act has a delivery that never prepares a stack, whatever PRs exist
        project = config.Project(name="p", repo="/r", key="P", delivery="preview")
        cards = {1530: card(blockers=[(1528, False)])}
        entries = [{"kind": "card", "project": "p", "number": 1530}]
        plan = planning.plan(FakePort(cards), entries, delivery.for_project(project, PRS))
        self.assertEqual((plan.ready, plan.prepared), ([], {}))
        self.assertFalse(delivery.acts(project))


class PrCards(unittest.TestCase):
    def test_a_pr_belongs_to_the_card_named_in_its_branch_or_title(self):
        self.assertEqual(delivery.pr_cards(PRS, "P"), {1528: 455, 1534: 467, 1537: 483})
        self.assertEqual(delivery.pr_cards([{"number": 9, "title": "refactor [P-1511]", "headRefName": "x"}], "P"),
                         {1511: 9})

    def test_only_the_key_of_the_project_names_a_card(self):
        prs = [{"number": 9, "title": "x", "headRefName": "feat/other-7/x"},
               {"number": 10, "title": "x", "headRefName": "feat/p-8/x"}]
        self.assertEqual(delivery.pr_cards(prs, "P"), {8: 10})
        self.assertEqual(delivery.pr_cards(prs, "other"), {7: 9})

    def test_a_key_is_matched_as_text_not_as_a_pattern(self):
        prs = [{"number": 9, "title": "x", "headRefName": "feat/a.c-7/x"},
               {"number": 10, "title": "x", "headRefName": "feat/abc-8/x"}]
        self.assertEqual(delivery.pr_cards(prs, "A.C"), {7: 9})

    def test_a_key_does_not_match_inside_a_longer_word(self):
        self.assertEqual(delivery.pr_cards([{"number": 9, "title": "x", "headRefName": "feat/xp-7/x"}], "P"), {})


class Run(unittest.TestCase):
    def setUp(self):
        self.started, self.notes = [], []

    def start(self, number, on_prs):
        self.started.append((number, on_prs))

    def run_next(self, cards, allowed, active=0, limit=2, skipped=None):
        skipped = set() if skipped is None else skipped
        plan = planned(cards, allowed, failed=skipped)
        return next_cards.run([(n, plan.prepared.get(n, [])) for n in plan.ready], plan.titles.__getitem__, active,
                              limit, self.start, self.notes.append, skipped, REF)

    def test_it_starts_ready_cards_up_to_the_free_capacity_and_tells_the_owner(self):
        cards = {1530: card(blockers=[(1528, False)]), 1533: card(), 1535: card()}
        self.run_next(cards, [1530, 1533, 1535], active=1, limit=2)
        self.assertEqual(self.started, [(1530, [455])])
        self.assertEqual(len(self.notes), 1)
        self.assertIn("1530", self.notes[0])
        self.assertNotIn("Что сделать", self.notes[0])          # nothing to do: no closing filler line

    def test_nothing_starts_when_the_capacity_is_used(self):
        self.run_next({1530: card()}, [1530], active=2, limit=2)
        self.assertEqual(self.started, [])

    def test_a_card_that_fails_to_start_is_reported_once_and_skipped_after_that(self):
        def failing(number, on_prs):
            raise next_cards.StartFailed("PR #467 does not merge with #483")
        skipped = set()
        for _ in range(2):
            plan = planned({1530: card()}, [1530], failed=skipped)
            next_cards.run([(n, []) for n in plan.ready], plan.titles.__getitem__, 0, 2, failing, self.notes.append,
                           skipped, REF)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("does not merge", self.notes[0])
        self.assertEqual(skipped, {1530})


if __name__ == "__main__":
    unittest.main()
