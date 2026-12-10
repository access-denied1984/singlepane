"""A role's output format lives only in its instruction file; the prompt adds what depends on the run (SP-649)."""
from singlepane.engine import run


def test_the_engine_holds_no_format_text_of_a_role():
    assert not any(hasattr(run, name) for name in ("SPLIT_NOTE", "REPLIES_NOTE", "QA_VERDICT"))
