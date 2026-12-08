"""The queue tree as pure functions: no reads, no clock. The tree is `store.QueueTree`; the engine reads the tracker and hands
the rows over. An epic is a node with `epic` set."""
from dataclasses import replace
from zlib import crc32

from .store import Node, QueueTree


def _node(task, kept, blockers=None):
    keeps = kept is not None and task.blockers_total is not None and kept.blockers_total == task.blockers_total \
        and kept.open_blockers == task.open_blockers     # a blocker that closed and opened again changes only this count
    return Node(task.number, task.title, task.state, tuple(task.labels), task.updated, task.open_blockers, task.blockers_total,
                kept.blockers if keeps else blockers)


def key(id):
    """The number an epic of tracker id `id` has in the tree: the id itself when it is a number, else a negative number made of the id
    (a tree is keyed by numbers; a task number is never negative)."""
    try:
        return int(id)
    except ValueError:
        return -1 - crc32(id.encode())


def build(entries, members, kept, now):
    """The tree of the queue `entries` and the member rows `members` (epic id -> tasks) read just now. A node whose
    `blockers_total` equals the kept one keeps its read `blockers`; a read outside blocker still named by a node stays."""
    old = kept.nodes if kept is not None else {}
    nodes, roots = {}, []
    for entry in entries:
        if entry.kind == "task":
            task = entry.task
            nodes[task.number] = _node(task, old.get(task.number))
            roots.append(task.number)
            continue
        number = key(entry.epic.id)
        rows = members.get(entry.epic.id)
        if (rows is None and not (old.get(number) and old[number].epic)):
            continue
        if rows is None:    # the members were not read: the kept ones stay
            held = old[number]
            nodes[number] = replace(held, state=entry.epic.state, title=entry.epic.title, updated=entry.epic.updated)
            for member in held.members:
                if member in old:
                    nodes.setdefault(member, old[member])
        else:
            epic = entry.epic
            nodes[number] = Node(number, epic.title, epic.state, (), epic.updated, None, None, None, tuple(t.number for t in rows),
                                 epic=True)
            for task in rows:
                nodes.setdefault(task.number, _node(task, old.get(task.number)))
        roots.append(number)
    for number, node in old.items():
        if node.outside and number not in nodes and any(number in (n.blockers or ()) for n in nodes.values()):
            nodes[number] = node
    return QueueTree(tuple(roots), nodes, now)


def blockers_due(tree):
    """The open nodes whose blockers must be read: counted open blockers not read yet, or no count at all (due at every poll)."""
    return [n.number for n in tree.nodes.values()
            if n.state == "open" and not n.outside and not n.epic
            and (n.open_blockers is None or (n.open_blockers > 0 and n.blockers is None))]


def with_blockers(tree, number, blockers):
    if number not in tree.nodes:
        return tree
    return replace(tree, nodes={**tree.nodes, number: replace(tree.nodes[number], blockers=tuple(blockers))})


def outside_due(tree):
    """The numbers named as a blocker that have no node."""
    return sorted({b for n in tree.nodes.values() if n.state == "open" for b in n.blockers or () if b not in tree.nodes})


def with_outside(tree, task):
    if task.number in tree.nodes and not tree.nodes[task.number].outside:
        return tree
    node = Node(task.number, task.title, task.state, tuple(task.labels), task.updated, task.open_blockers, task.blockers_total,
                None, (), True)
    return replace(tree, nodes={**tree.nodes, task.number: node})


def free(tree, number):
    """Open, and nothing open blocks it. What is not known (blockers not read, a blocker with no node) is not free."""
    node = tree.nodes.get(number)
    if node is None or node.state != "open":
        return False
    if node.open_blockers == 0:
        return True
    if node.blockers is None:
        return False
    return all(b in tree.nodes and tree.nodes[b].state == "closed" for b in node.blockers)


def closed(tree, number):
    """The tree with `number` closed and gone from every `blockers` (their `open_blockers` one less), and the numbers that became free."""
    if number not in tree.nodes:
        return tree, []
    nodes = {}
    for n, node in tree.nodes.items():
        if n == number:
            node = replace(node, state="closed")
        elif node.blockers is not None and number in node.blockers:
            left = None if node.open_blockers is None else max(node.open_blockers - 1, 0)
            node = replace(node, blockers=tuple(b for b in node.blockers if b != number), open_blockers=left)
        nodes[n] = node
    after = replace(tree, nodes=nodes)
    return after, sorted(n for n in nodes if free(after, n) and not free(tree, n))


def _dependency_order(tree, members):
    """`members` with each after the members that block it, ties by number; a cycle's tasks are left out."""
    blocking = {n: {b for b in tree.nodes[n].blockers or () if b in members} for n in members}
    ordered = []
    while True:
        ready = sorted(n for n, waits in blocking.items() if n not in ordered and waits <= set(ordered))
        if not ready:
            return ordered
        ordered.append(ready[0])


def ordered(tree):
    """`(numbers, {epic key as text: its open members})` (`key`: the epic's number, for an id that is no number a negative one), from the kept blockers: a plain
    task keeps its slot and the slots are filled by the plain tasks in dependency order; an epic is replaced by its open members."""
    numbers, epics, plain, slots = [], {}, [], []
    for number in tree.entries:
        node = tree.nodes[number]
        if not node.epic:
            plain.append(number)
            slots.append(len(numbers))
            numbers.append(None)
            continue
        open_members = [m for m in node.members if m in tree.nodes and tree.nodes[m].state == "open"]
        epics[str(number)] = _dependency_order(tree, open_members)
        numbers += [n for n in epics[str(number)] if n not in numbers]
    done = _dependency_order(tree, plain)
    done += [n for n in plain if n not in done]
    for slot, number in zip(slots, done):
        numbers[slot] = number
    return [n for i, n in enumerate(numbers) if n not in numbers[:i]], epics
