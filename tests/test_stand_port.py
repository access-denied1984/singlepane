"""Stand port behavior for projects without a remote stand."""

import pytest

from singlepane.ports import stand


def test_none_adapter_runs_without_a_lease():
    adapter = stand.build("none", {})
    assert adapter.allocate({"id": "run"}, "head", []) is None
    assert adapter.extend("unused") is None
    assert adapter.release("unused") == "released"
    assert adapter.status("unused") == "gone"


def test_unknown_adapter_is_refused():
    with pytest.raises(stand.StandError) as error:
        stand.build("missing", {})
    assert error.value.kind == "refused"


@pytest.mark.parametrize("kind", ["refused", "unreachable", "unknown"])
def test_errors_carry_their_kind(kind):
    assert stand.StandError(kind, "failure").kind == kind
