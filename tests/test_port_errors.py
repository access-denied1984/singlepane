import pytest

from agent_harness.adapters.forgejo.forgejo_issues import Refused, UploadFailed, PartialUpload, _rebuild
from agent_harness.adapters.forgejo.forgejo_relations import ClaimLost
from agent_harness.core.handoff import SettlePending
from agent_harness.ports.tracker import TrackerError


@pytest.mark.parametrize("kind", [Refused, UploadFailed, PartialUpload, ClaimLost])
def test_carried_error_round_trip(kind):
    from agent_harness.adapters.forgejo.port_errors import from_exception, to_exception

    error = _rebuild(kind, TrackerError, "message", 409, [("file", "detail")], "case", {"number": 7})
    restored = to_exception(from_exception(error))
    assert type(restored) is type(error)
    assert (str(restored), restored.status, restored.attached, restored.case, restored.params) == (
        str(error), error.status, error.attached, error.case, error.params
    )


@pytest.mark.parametrize("error", [TrackerError("problem", 503), SettlePending("pending")])
def test_plain_error_round_trip(error):
    from agent_harness.adapters.forgejo.port_errors import from_exception, to_exception

    restored = to_exception(from_exception(error))
    assert type(restored) is type(error)
    assert restored.args == error.args
    assert vars(restored) == vars(error)


def test_chained_error_round_trip():
    from agent_harness.adapters.forgejo.port_errors import from_exception, to_exception

    error = SettlePending("pending")
    error.__cause__ = _rebuild(PartialUpload, TrackerError, "upload", 500, [("a", "b")], "stop", {"n": 1})
    restored = to_exception(from_exception(error))
    assert type(restored.__cause__) is type(error.__cause__)
    assert vars(restored.__cause__) == vars(error.__cause__)
    assert str(restored.__cause__) == str(error.__cause__)


@pytest.mark.parametrize("kind_name", ["PartialTransition", "ClaimUnconfirmed", "PartialRelations", "RelationsUnconfirmed"])
def test_pending_cause_round_trip(kind_name):
    from agent_harness.adapters.forgejo import forgejo_relations, forgejo_workflow
    from agent_harness.adapters.forgejo.port_errors import from_exception, to_exception
    kind = getattr(forgejo_workflow if kind_name == "PartialTransition" else forgejo_relations, kind_name)
    error = SettlePending("pending")
    error.__cause__ = _rebuild(kind, TrackerError, "cause", 502, [("step", "done")], "case", {"n": 2})
    restored = to_exception(from_exception(error))
    assert type(restored.__cause__) is type(error.__cause__)
    assert vars(restored.__cause__) == vars(error.__cause__)
    assert restored.__cause__.args == error.__cause__.args


@pytest.mark.parametrize("kind", [Refused, UploadFailed, PartialUpload, ClaimLost])
def test_forgejo_base_round_trip(kind):
    from agent_harness.adapters.forgejo.forgejo_transport import ForgejoError
    from agent_harness.adapters.forgejo.port_errors import from_exception, to_exception
    error = _rebuild(kind, ForgejoError, "message", 404, [("a", "b")], "case", {"x": 1})
    restored = to_exception(from_exception(error))
    assert type(restored) is type(error)
    assert vars(restored) == vars(error)


def test_unknown_kind_is_rejected():
    from agent_harness.adapters.forgejo.port_errors import to_exception
    from agent_harness.ports.errors import PortError
    with pytest.raises(ValueError, match="unknown.*kind"):
        to_exception(PortError("failed", "x", "none", {}, kind="NoSuchKind"))
