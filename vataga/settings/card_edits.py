"""The card edits a role's result may carry: `metadata.card_edits`, a list of tables with an `op`.

    narrow  {card, title?, body}            replace the body (and the title) of a card
    create  {title, body, labels?, blocked_by?, queue?}
                                            a new card; `blocked_by` (cards that block it) and `queue`
                                            (`after_current` | `end` | `none`) take the project's `card_edits.*`
                                            settings when left out
    link    {card, blocked_by: [card]}      each listed card blocks `card`
    close   {card, reason}                  `completed` | `not_planned`

This module only reads and checks the shape; `core/card_edits.py` writes them through the tracker port. A verdict of a
role may require operations (`requires_edits` of the role, `settings/roles.py`): `missing` lists the ones a result lacks.
"""

OPS = {
    "narrow": {"required": {"card", "body"}, "optional": {"title"}},
    "create": {"required": {"title", "body"}, "optional": {"labels", "blocked_by", "queue"}},
    "link": {"required": {"card", "blocked_by"}, "optional": set()},
    "close": {"required": {"card", "reason"}, "optional": set()},
}
QUEUES = ("after_current", "end", "none")
REASONS = ("completed", "not_planned")


class CardEditError(Exception):
    pass


def _card(edit, key="card"):
    value = edit.get(key)
    if type(value) is not int or value < 1:
        raise CardEditError(f"{edit['op']}: {key} is a card number, not {value!r}")
    return value


def _text(edit, key):
    value = edit.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CardEditError(f"{edit['op']}: {key} is a non-empty text, not {value!r}")
    return value


def _cards(edit, key, empty):
    value = edit.get(key)
    if not isinstance(value, list) or (not value and not empty) or any(type(n) is not int or n < 1 for n in value):
        raise CardEditError(f"{edit['op']}: {key} is a {'' if empty else 'non-empty '}list of card numbers, "
                            f"not {value!r}")
    return value


def check(edit):
    """The edit as a plain dict, or a refusal that says what is wrong with it."""
    if not isinstance(edit, dict) or edit.get("op") not in OPS:
        raise CardEditError(f"an edit is a table with `op` one of {', '.join(OPS)}, not {edit!r}")
    spec = OPS[edit["op"]]
    keys = set(edit) - {"op"}
    if keys - spec["required"] - spec["optional"]:
        raise CardEditError(f"{edit['op']}: unknown key(s) {', '.join(sorted(keys - spec['required'] - spec['optional']))}")
    if spec["required"] - keys:
        raise CardEditError(f"{edit['op']}: needs {', '.join(sorted(spec['required'] - keys))}")
    op = edit["op"]
    if op in ("narrow", "link", "close"):
        _card(edit)
    if op in ("narrow", "create"):
        _text(edit, "body")
        if "title" in edit or op == "create":
            _text(edit, "title")
    if op == "create":
        if "labels" in edit and (not isinstance(edit["labels"], list) or not all(isinstance(x, str) for x in edit["labels"])):
            raise CardEditError(f"create: labels is a list of texts, not {edit['labels']!r}")
        if "blocked_by" in edit:
            _cards(edit, "blocked_by", empty=True)
        if "queue" in edit and edit["queue"] not in QUEUES:
            raise CardEditError(f"create: queue is one of {', '.join(QUEUES)}, not {edit['queue']!r}")
    if op == "link":
        _cards(edit, "blocked_by", empty=False)
    if op == "close" and edit["reason"] not in REASONS:
        raise CardEditError(f"close: reason is one of {', '.join(REASONS)}, not {edit['reason']!r}")
    return dict(edit)


def parse(metadata):
    """The checked edits of a result's metadata (none when it carries none); `CardEditError` when it is malformed."""
    found = metadata.get("card_edits") if isinstance(metadata, dict) else None
    if found is None:
        return []
    if not isinstance(found, list):
        raise CardEditError(f"card_edits is a list of edits, not {found!r}")
    return [check(edit) for edit in found]


def missing(required, edits):
    """The operations of `required` that no edit of `edits` has, in the order of `required`."""
    present = {edit["op"] for edit in edits}
    return [op for op in required if op not in present]


def requirement(value):
    """`requires_edits` of one verdict: a non-empty list of distinct operation names, as a tuple."""
    if not (isinstance(value, list) and value and all(isinstance(op, str) for op in value)
            and len(set(value)) == len(value) and set(value) <= set(OPS)):
        raise CardEditError(f"a non-empty list of distinct operations from {', '.join(OPS)}, not {value!r}")
    return tuple(value)
