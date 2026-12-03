"""The orchestrator's instruction for the `review_limit` wake is owned by this repository
(`defaults/orchestrator/review_limit.md`) and installed into the orchestrator skill by `sync`: it replaces the old
block-based entry, so an orchestrator that follows its skill answers with `singlepane kanban decide`."""
import re
from pathlib import Path

ENTRY = Path(__file__).resolve().parent.parent / "defaults" / "orchestrator" / "review_limit.md"
KEY = "- `review_limit`:"
DECIDE = "singlepane kanban decide"
BACKUP = ".before-review-limit"


def entry():
    return ENTRY.read_text().rstrip("\n") + "\n"


def current(text):
    """The text with the skill's `review_limit` entry (its bullet and its indented continuation lines) replaced by the shipped one; the text appended when it has none."""
    shipped = entry()
    found = re.search(rf"^{re.escape(KEY)}.*(?:\n[ \t]+.*)*\n?", text, re.M)
    if found:
        return text[:found.start()] + shipped + text[found.end():]
    return text.rstrip("\n") + "\n\n" + shipped


def sync(path):
    """Brings the skill file to the shipped entry, keeping the previous file as `<name>.before-review-limit` the first
    time it changes. Returns True when it wrote the file. A skill that is not on this machine is nothing to install."""
    path = Path(path)
    if not path.is_file():
        return False
    old = path.read_text()
    new = current(old)
    if new == old:
        return False
    backup = path.with_name(path.name + BACKUP)
    if not backup.exists():
        backup.write_text(old)
    path.write_text(new)
    return True
