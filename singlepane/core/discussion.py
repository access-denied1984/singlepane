"""The draft of a separate discussion with an orchestrator about one subject (`singlepane discussion`).

The owner calls it explicitly from a task or a colleague PR review, whether or not an orchestrator took part before.
The answer names the Hermes profile the draft opens on and a short starter text for the subject. The profile is the
project's own `discussion_profile`, else the machine's; with neither the draft is refused and says why: the active
conversation is never a fallback. The subject must be readable the way the history reads it (`history_view.build`).

Nothing is written, sent or run: no message goes out, no run or board file changes, and no part of the history is
copied into the starter, which holds only the subject's own id.
"""
from . import history_view
from ..settings.config import PROFILE_NAME

NO_PROFILE = ("neither the project nor the machine names a discussion_profile: set `discussion_profile` in the "
              "project's file or in the machine file")


def starter(kind, project, ref):
    """A short opening for the new dialogue; the orchestrator reads the subject itself."""
    if kind == "task":
        return (f"I want to discuss task {project.key}-{ref} of project {project.name}. "
                "Look at its current state and ask me what to go through first.")
    return (f"I want to discuss the colleague PR review #{ref} of project {project.name}. "
            "Look at its current state and ask me what to go through first.")


def profile_of(project, machine_profile):
    """`(profile, source)` of the draft, or `(None, None)` when nothing is configured."""
    own = getattr(project, "discussion_profile", None)
    if own is not None:
        return own, "project"
    if machine_profile is not None:
        return machine_profile, "machine"
    return None, None


def draft(kind, project, ref, *, machine_profile, state_dir, review_file, board=None):
    """`{ok: true, profile, source, subject, starter}`, or `{ok: false, error, detail}` for a kind, subject or profile
    that is not there."""
    try:
        if kind not in history_view.KINDS:
            raise history_view.ViewError("unknown_kind", f"one of {', '.join(history_view.KINDS)}")
        history_view.build(kind, project, ref, state_dir=state_dir, review_file=review_file, board=board)
        profile, source = profile_of(project, machine_profile)
        if profile is None:
            raise history_view.ViewError("no_profile", NO_PROFILE)
        if not (isinstance(profile, str) and PROFILE_NAME.fullmatch(profile)):
            raise history_view.ViewError("bad_profile", "a plain Hermes profile name")
    except history_view.ViewError as error:
        return {"ok": False, "error": error.code, "detail": error.detail}
    return {"ok": True, "kind": kind, "subject": {"project": project.name, "ref": ref}, "profile": profile,
            "source": source, "starter": starter(kind, project, ref)}
