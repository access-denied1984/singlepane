"""Which cards make the queue (`queue.take`, per repository `repositories.<r>.queue_take`).

`status`: every card in the repository's queue status. `order`: only the cards `queue.order` names, whatever their status; an epic
stands for its open tasks. A name is `<repository>#<id>` (a task or an epic), or the reference of an epic workflow (`#epic-<id>`).
"""
from . import queue_tree
from .ports import QueueEntry
from .refs import Ref, workflow_names

STATUS, ORDER = "status", "order"
CLOSED, UNKNOWN, NO_TASK = "closed", "unknown", "no open task"      # why a name resolves to nothing


def mode(loaded, repository):
    return loaded.value(f"repositories.{repository}.queue_take") or loaded.value("queue.take")


def selection(loaded, repository):
    """What the cards were picked by: compared to see that the settings changed since."""
    found = mode(loaded, repository)
    return found, tuple(loaded.value("queue.order")) if found == ORDER else ()


def _prefixes(loaded, repository):
    """`{prefix: works_on}` of the workflows that have a prefix of their own."""
    return {prefix: loaded.workflow_value(repository, name, "works_on")
            for name in workflow_names(loaded, repository) if (prefix := loaded.workflow_value(repository, name, "prefix"))}


def card_of(loaded, repository, reference):
    """`(id, is the reference of an epic workflow)` of the card of `repository` that `reference` names; None when it names none
    (another repository, a PR, a comment)."""
    where, hash_, name = reference.rpartition("#")
    if where != repository or not hash_ or not name:
        return None
    for prefix, works_on in sorted(_prefixes(loaded, repository).items(), key=lambda item: -len(item[0])):
        if name.startswith(prefix):
            id = name[len(prefix):]
            return (id, works_on == "epic") if works_on in ("task", "epic") and id else None
    return name, False


def named_ids(loaded, repository):
    """The ids of the cards `queue.order` names in `repository`, in its order, as texts."""
    found = [card_of(loaded, repository, reference) for reference in loaded.value("queue.order")]
    return list(dict.fromkeys(card[0] for card in found if card))


def from_queue(loaded, repository, workflow):
    """Whether the references of `workflow` are cards of the queue."""
    from .works_on import SOURCES
    source = SOURCES.get(loaded.workflow_value(repository, workflow, "starts_from"))
    return source is not None and source.reads_queue


def text_of(loaded, repository, id):
    """The reference of the card `id` as the workflow of the tracker's queue names it."""
    for workflow in loaded.repository_value(repository, "workflows"):
        if loaded.workflow_value(repository, workflow, "starts_from") == "tracker queue":
            return Ref(repository, workflow, str(id), loaded.workflow_value(repository, workflow, "prefix") or "").text()
    return f"{repository}#{id}"


def _missing(error):
    """Whether the tracker said there is no such card; any other failure says nothing about the name."""
    return (isinstance(error, ValueError) or getattr(error, "status", None) == 404
            or getattr(error, "reason", None) == "missing" or getattr(error, "kind", None) == "not_found")


def _read(read, id):
    """`read(id)`, None when there is no such card."""
    try:
        return read(id)
    except Exception as error:
        if not _missing(error):
            raise
        return None


def named(loaded, repository, tracker):
    """`(queue entries of the open cards named, [(reference, reason)] of the names that are none)`, in the order of `queue.order`.
    A read that fails otherwise raises: nothing is decided on it."""
    entries, unresolved, seen = [], [], set()
    for reference in loaded.value("queue.order"):
        card = card_of(loaded, repository, reference)
        if card is None or card[0] in seen:
            continue
        id, epic = card
        seen.add(id)
        found = None
        if not epic and id.isdigit() and (found := _read(tracker.task, int(id))) is not None:
            entry = QueueEntry("task", task=found)
        elif (found := _read(tracker.epic, id)) is not None:      # a tracker may keep its epics apart from its tasks
            entry = QueueEntry("epic", epic=found)
        else:
            unresolved.append((reference, UNKNOWN))
            continue
        if found.state != "open":
            unresolved.append((reference, CLOSED))
            continue
        entries.append(entry)
    return entries, unresolved


def without_tasks(loaded, repository, entries, members):
    """`[(reference, reason)]` of the named epics among `entries` that have no open task (`members`: epic id -> task rows)."""
    empty = {entry.epic.id for entry in entries
             if entry.kind == "epic" and not any(task.state == "open" for task in members.get(entry.epic.id, ()))}
    return [(reference, NO_TASK) for reference in loaded.value("queue.order")
            if (card := card_of(loaded, repository, reference)) and card[0] in empty]


def not_named(loaded, repository, rows, members):
    """`[(reference, title)]` of the cards of the queue status (`rows`) that the order does not name, itself or through its epic."""
    taken = set(named_ids(loaded, repository)) | {str(task.number) for tasks in members.values() for task in tasks}
    found = []
    for row in rows:
        id, title = (str(row.task.number), row.task.title) if row.kind == "task" else (row.epic.id, row.epic.title)
        if id not in taken:
            found.append((text_of(loaded, repository, id), title))
    return found


def taken_ids(loaded, repository, tree):
    """The ids the order takes: those it names, and the tasks of the named epics as the stored `tree` holds them."""
    found = set(named_ids(loaded, repository))
    if tree is not None:
        for id in list(found):
            node = tree.nodes.get(queue_tree.key(id))
            if node is not None and node.epic:
                found |= {str(number) for number in node.members}
    return found


def groups(loaded, repository, tree):
    """`{reference of a named epic: the references of its open tasks, in dependency order}` as the stored `tree` holds them: what the daemon's
    own read of the queue finds, for a reader that has only the tree."""
    if tree is None:
        return {}
    members = queue_tree.ordered(tree)[1]
    return {text_of(loaded, repository, id): [text_of(loaded, repository, number) for number in members[key]]
            for id in named_ids(loaded, repository) if (key := str(queue_tree.key(id))) in members}


def expanded(order, epics, loaded_of):
    """`order` with each epic replaced by its tasks (`epics`: reference -> task references; an epic named by its own workflow's reference stays
    after them). A task named by itself and through its epic stands where it is first. `loaded_of`: repository -> its settings, None when not served."""
    found = []
    for reference in order:
        repository, _, name = reference.rpartition("#")
        if reference in epics or name.isdigit():
            found += epics.get(reference, [reference])
            continue
        loaded = loaded_of(repository)
        card = card_of(loaded, repository, reference) if loaded is not None else None
        if card is not None and card[1]:
            found += epics.get(text_of(loaded, repository, card[0]), [])
        found.append(reference)
    return list(dict.fromkeys(found))


def moved(loaded, engines, trees, rows):
    """`queue.order` after the owner moved the queue's `rows` (references, in their new order). A name stays what it is: an epic is one name,
    placed where the first of its tasks' rows is; a name no row stands for keeps its place. A row that no name stands for is added, but not a
    card of a repository that takes by order: moving rows does not change what is taken."""
    order = list(dict.fromkeys(loaded.value("queue.order")))
    placed = []
    for row in rows:
        repository = row.rpartition("#")[0]
        engine = engines.get(repository)
        card = card_of(engine.loaded, repository, row) if engine is not None else None
        if card is None:
            placed.append(row)
            continue
        names = {name: found[0] for name in order if (found := card_of(engine.loaded, repository, name))}
        name = next((name for name, id in names.items() if id == card[0]), None)
        if name is None and (tree := trees.get(repository)) is not None:
            name = next((name for name, id in names.items() if (node := tree.nodes.get(queue_tree.key(id))) is not None
                         and node.epic and card[0] in map(str, node.members)), None)
        if name is not None:
            placed.append(name)
        elif mode(engine.loaded, repository) != ORDER:
            placed.append(row)
    placed = list(dict.fromkeys(placed))
    moving, following = set(placed), iter(placed)
    return [next(following) if name in moving else name for name in order] + list(following)


def report(loaded, engines, trees):
    """What the queue screens show beside the rows: `take` per repository; for those that take by order, the cards of the queue status
    that are `not_in_order` and the names that are `unresolved`. From the settings and the stored trees: nothing is read."""
    take, left, unresolved = {}, [], []
    for repository, engine in engines.items():
        take[repository] = mode(engine.loaded, repository)
        tree = trees.get(repository)
        if take[repository] == ORDER and tree is not None:
            named_now = named_ids(engine.loaded, repository)
            left += [{"ref": ref, "title": title} for ref, title in tree.unnamed
                     if (card_of(engine.loaded, repository, ref) or ("",))[0] not in named_now]
            unresolved += [{"ref": ref, "reason": reason} for ref, reason in tree.unresolved if ref in loaded.value("queue.order")]
    if ORDER in take.values():
        known = set(loaded.names("repositories"))
        unresolved += [{"ref": ref, "reason": UNKNOWN} for ref in loaded.value("queue.order") if ref.rpartition("#")[0] not in known]
    return {"take": take, "not_in_order": left, "unresolved": unresolved}
