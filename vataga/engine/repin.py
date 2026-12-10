"""The owner's `repin`: a task asking under the pin of an older scheme moves to the structure the settings hold now. It is refused when the
path the journal recorded does not hold under the new one (a node it visited, started or asked at is gone)."""
from . import daemon, inbox, pin, replay
from .rounds import last_ended
from .vocabulary import REPIN


def repin(engine, ref) -> dict:
    """Under the task's step lock: `{hash, differs}` of the current scheme. When the pin differs, `{action: repin, source: owner, scheme: {hash}}`
    and the new pin record are appended and the daemon is woken; `inbox.AnswerError` when nothing is asked, the workflow is no scheme's, or
    the recorded path is not valid under the current scheme."""
    flow = inbox.workflow_of(engine, ref)
    if not flow.repinnable():
        raise inbox.AnswerError(f"{ref.text()} has no scheme to repin to")
    scheme = flow.scheme
    journal = inbox.journal_of(engine, ref)
    with inbox.step_lock(journal, engine.loaded.value("inbox.answer_wait")):
        entries = journal.read()
        if not inbox.open_asks(entries):
            raise inbox.AnswerError(f"nothing is asked of the owner on {ref.text()}")
        differs = pin.differs(pin.pin_of(entries), scheme)
        if differs:
            if (why := replay.valid_under(scheme, entries[last_ended(entries) + 1:])) is not None:
                raise inbox.AnswerError(f"cannot repin: {why}")
            journal.append({"action": REPIN, "source": "owner", "scheme": {"hash": pin.digest(scheme)}})
            journal.append({"scheme": pin.pin_record(scheme)})
    if differs:
        daemon.wake(engine.state, ref.text())
    return {"hash": pin.digest(scheme), "differs": differs}
