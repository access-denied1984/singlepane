"""The queue tree as pure functions (queue_tree.py, C4): build from rows, read counts, close, free, order without reads."""
import pytest

from singlepane.engine import queue_tree as qt
from singlepane.engine import works_on
from singlepane.engine.ports import Epic, QueueEntry, Task
from singlepane.engine.store import Node, QueueTree


def row(number, state="open", open_blockers=None, total=None):
    return Task(number, f"task {number}", state, "queue", updated=f"u{number}", open_blockers=open_blockers, blockers_total=total)


def plain(*numbers, **counts):
    return [QueueEntry("task", task=row(n, **counts.get(f"t{n}", {}))) for n in numbers]


def node(number, state="open", open_blockers=None, total=None, blockers=None, members=(), outside=False):
    return Node(number, f"task {number}", state, (), f"u{number}", open_blockers, total, blockers, members, outside)


def tree(*nodes, entries=None):
    return QueueTree(tuple(entries if entries is not None else [n.number for n in nodes]), {n.number: n for n in nodes}, 0.0)


class World:
    """One world seen two ways: the tracker `queued_tasks` reads today and the rows the tree is built from."""

    def __init__(self, queue, blocked=None, members=None, closed=()):
        self.queue, self.blocked, self.members, self.closed = queue, blocked or {}, members or {}, set(closed)

    def task(self, number):
        return Task(number, f"task {number}", "closed" if number in self.closed else "open", "queue")

    def blockers(self, number):
        return self.blocked.get(number, [])

    def epic_tasks(self, id):
        return [t.number for t in self.members.get(id, [])]

    def entries(self):
        return [QueueEntry("epic", epic=Epic(str(i), f"epic {i}", "open", "queue")) if kind == "epic"
                else QueueEntry("task", task=self.task(i)) for kind, i in self.queue]

    def rows(self):
        return {str(i): [self.task(m.number) for m in self.members.get(str(i), [])] for kind, i in self.queue if kind == "epic"}

    def tree(self):
        built = qt.build(self.entries(), self.rows(), None, 1.0)
        for number, blockers in self.blocked.items():
            built = qt.with_blockers(built, number, blockers)
        return built

    def queue_tracker(self):
        world = self
        class Tracker:
            queue = lambda self: world.entries()
            task = lambda self, n: world.task(n)
            blockers = lambda self, n: world.blockers(n)
            epic_tasks = lambda self, i: world.epic_tasks(i)
        return Tracker()


def members(*numbers):
    return [row(n) for n in numbers]


CASES = {
    "mixed": World([("task", 12), ("epic", 20), ("task", 5)], {12: [5]}, {"20": members(11, 13)}),
    "member already placed": World([("task", 12), ("epic", 20), ("task", 5)], {12: [5]}, {"20": members(11, 5)}),
    "plain by blockers": World([("task", 1), ("task", 2), ("task", 3)], {1: [3], 3: [2]}),
    "epic with a closed member": World([("epic", 9)], {2: [1]}, {"9": members(1, 2)}, closed=[1]),
    "epic in dependency order": World([("epic", 9)], {1: [3], 3: [2]}, {"9": members(1, 2, 3)}),
    "outside blocker": World([("epic", 9)], {3: [8], 5: [3]}, {"9": members(3, 5, 7)}),
    "plain cycle": World([("task", 1), ("task", 2), ("task", 3)], {1: [2], 2: [1]}),
    "epic cycle": World([("epic", 9)], {1: [2], 2: [1]}, {"9": members(1, 2, 3)}),
}


@pytest.mark.parametrize("name", CASES)
def test_ordered_matches_queued_tasks(name):
    world = CASES[name]
    assert qt.ordered(world.tree()) == works_on.queued_tasks(world.queue_tracker())


def test_cycle_members_kept_at_end():
    numbers, epics = qt.ordered(CASES["plain cycle"].tree())
    assert numbers == [3, 1, 2] and epics == {}


def test_build_keeps_blockers_when_totals_equal():
    kept = tree(node(1, open_blockers=1, total=2, blockers=(7,)))
    built = qt.build(plain(1, t1={"open_blockers": 1, "total": 2}), {}, kept, 5.0)
    assert built.nodes[1].blockers == (7,) and built.read_at == 5.0 and built.entries == (1,)


def test_build_drops_blockers_when_totals_change():
    kept = tree(node(1, open_blockers=1, total=2, blockers=(7,)))
    built = qt.build(plain(1, t1={"open_blockers": 2, "total": 3}), {}, kept, 5.0)
    assert built.nodes[1].blockers is None and built.nodes[1].blockers_total == 3


def test_build_never_keeps_blockers_of_a_row_without_a_total():
    kept = tree(node(1, blockers=(7,)))
    assert qt.build(plain(1), {}, kept, 5.0).nodes[1].blockers is None


def test_build_makes_nodes_of_epic_members_and_keeps_the_order():
    entries = [QueueEntry("epic", epic=Epic("9", "epic 9", "open", "queue")), *plain(4)]
    built = qt.build(entries, {"9": members(6, 5)}, None, 1.0)
    assert built.entries == (9, 4) and built.nodes[9].members == (6, 5) and {5, 6} <= set(built.nodes)


def test_build_keeps_the_members_of_an_epic_whose_read_is_missing():
    entries = [QueueEntry("epic", epic=Epic("9", "epic 9", "open", "queue"))]
    first = qt.build(entries, {"9": members(6)}, None, 1.0)
    assert qt.build(entries, {}, first, 2.0).nodes[9].members == (6,)


def test_build_keeps_a_read_outside_blocker_that_is_still_referenced():
    kept = tree(node(1, open_blockers=1, total=1, blockers=(8,)), node(8, outside=True), entries=[1])
    built = qt.build(plain(1, t1={"open_blockers": 1, "total": 1}), {}, kept, 2.0)
    assert 8 in built.nodes and built.nodes[8].outside
    dropped = qt.build(plain(1, t1={"open_blockers": 1, "total": 2}), {}, kept, 2.0)
    assert 8 not in dropped.nodes


@pytest.mark.parametrize("given, due", [
    (dict(open_blockers=2, blockers=None), True),         # counted, not read yet
    (dict(open_blockers=2, blockers=(3,)), False),        # read
    (dict(open_blockers=0, blockers=None), False),        # nothing blocks it
    (dict(open_blockers=None, blockers=None), True),      # no count: due at every poll
    (dict(open_blockers=None, blockers=(3,)), True),
    (dict(open_blockers=2, blockers=None, state="closed"), False),
    (dict(open_blockers=2, blockers=None, outside=True), False),
])
def test_blockers_due_cases(given, due):
    assert (qt.blockers_due(tree(node(1, **given))) == [1]) is due


def test_blockers_due_skips_an_epic():
    assert qt.blockers_due(tree(node(9, members=(1,)), node(1, open_blockers=0))) == []


def test_unknown_blockers_fail_closed():
    assert not qt.free(tree(node(1, open_blockers=2, blockers=None)), 1)
    assert not qt.free(tree(node(1, open_blockers=None, blockers=None)), 1)
    assert not qt.free(tree(node(1, open_blockers=1, blockers=(8,))), 1)       # 8 has no node
    assert not qt.free(tree(node(1, open_blockers=1, blockers=(2,)), node(2)), 1)
    assert not qt.free(tree(node(1, open_blockers=0, state="closed")), 1)
    assert not qt.free(tree(), 1)


def test_free_when_no_open_blockers_or_every_kept_blocker_is_closed():
    assert qt.free(tree(node(1, open_blockers=0)), 1)
    assert qt.free(tree(node(1, open_blockers=1, blockers=(2,)), node(2, state="closed")), 1)
    assert qt.free(tree(node(1, open_blockers=None, blockers=()), node(2)), 1)


def test_closed_frees_and_reports_freed():
    start = tree(node(1, open_blockers=1, blockers=(3,)), node(2, open_blockers=2, blockers=(3, 4)), node(3), node(4),
                 node(5, open_blockers=1, blockers=None))
    after, freed = qt.closed(start, 3)
    assert freed == [1]
    assert after.nodes[3].state == "closed"
    assert after.nodes[1].blockers == () and after.nodes[1].open_blockers == 0
    assert after.nodes[2].blockers == (4,) and after.nodes[2].open_blockers == 1
    assert after.nodes[5].open_blockers == 1 and not qt.free(after, 5)
    assert start.nodes[3].state == "open"                     # the old tree is not changed
    assert qt.closed(after, 3)[1] == []                       # closing twice frees nothing and decrements nothing
    assert qt.closed(after, 3)[0].nodes[2].open_blockers == 1


def test_closed_of_an_unknown_number_changes_nothing():
    start = tree(node(1))
    assert qt.closed(start, 99) == (start, [])


def test_outside_blocker_kept():
    start = tree(node(1, open_blockers=2, blockers=(2, 8, 9)), node(2), node(9, outside=True))
    assert qt.outside_due(start) == [8]
    grown = qt.with_outside(start, row(8))
    assert qt.outside_due(grown) == [] and grown.nodes[8].outside and 8 not in grown.entries
    assert not qt.free(grown, 1)
    after, freed = qt.closed(grown, 8)
    assert after.nodes[8].state == "closed" and after.nodes[1].blockers == (2, 9)


def test_with_outside_does_not_replace_a_node_of_the_tree():
    start = tree(node(1))
    assert qt.with_outside(start, row(1, "closed")).nodes[1].state == "open"


def test_with_blockers_sets_the_numbers_on_a_copy():
    start = tree(node(1, open_blockers=1))
    after = qt.with_blockers(start, 1, [4, 2])
    assert after.nodes[1].blockers == (4, 2) and start.nodes[1].blockers is None
    assert qt.with_blockers(start, 99, [1]) == start


def test_reopened_blocker_is_not_free_though_the_total_is_unchanged():
    start = tree(node(1, open_blockers=1, total=1, blockers=(7,)), node(7), entries=[1, 7])
    after, freed = qt.closed(start, 7)
    assert freed == [1] and after.nodes[1].open_blockers == 0
    reopened = qt.build(plain(1, 7, t1={"open_blockers": 1, "total": 1}), {}, after, 2.0)
    assert not qt.free(reopened, 1) and 1 in qt.blockers_due(reopened)


def test_closed_node_blockers_are_not_outside_due():
    assert qt.outside_due(tree(node(1, "closed", blockers=(9,)))) == []


@pytest.mark.xfail(strict=True, reason="a tree node does not say it is an epic: an epic without members reads as a plain task")
def test_ordered_matches_queued_tasks_for_an_epic_without_members():
    world = World([("epic", 9), ("task", 4)], {}, {"9": []})
    assert qt.ordered(world.tree()) == works_on.queued_tasks(world.queue_tracker())
