"""Translate Forgejo's carried errors to the port error record and back."""
from .forgejo_issues import Refused, UploadFailed, PartialUpload, _Carried, _rebuild
from .forgejo_relations import ClaimLost, ClaimUnconfirmed, PartialRelations, RelationsUnconfirmed
from .forgejo_transport import ForgejoError
from .forgejo_workflow import PartialTransition
from ...core.handoff import SettlePending
from ...ports.errors import PortError, Refused as PortRefused, PartialWrite
from ...ports.tracker import TrackerError


_CARRIED = {cls.__name__: cls for cls in (Refused, UploadFailed, PartialUpload, ClaimLost,
            PartialTransition, ClaimUnconfirmed, PartialRelations, RelationsUnconfirmed)}
_FAMILIES = {"tracker": TrackerError, "forgejo": ForgejoError}
_PARTIAL = {"PartialUpload", "PartialTransition", "PartialRelations", "SettlePending"}
_UNKNOWN = {"UploadFailed", "ClaimUnconfirmed", "RelationsUnconfirmed", "TrackerError"}


def from_exception(error):
    kind = error.kind.__name__ if isinstance(error, _Carried) else type(error).__name__
    if kind not in _CARRIED and type(error) not in (TrackerError, SettlePending):
        raise ValueError(f"unknown exception kind: {kind}")
    details = {}
    if isinstance(error, _Carried):
        details = {"status": error.status, "attached": [{"name": n, "detail": d} for n, d in error.attached],
                   "case": error.case, "params": error.params}
        if error.base not in _FAMILIES.values():
            raise ValueError(f"unknown exception family: {error.base}")
        details["family"] = next(name for name, base in _FAMILIES.items() if error.base is base)
    elif type(error) is TrackerError:
        details["status"] = error.status
    if error.__cause__ is not None:
        details["cause"] = from_exception(error.__cause__).as_dict()
    write = "partial" if kind in _PARTIAL else "unknown" if kind in _UNKNOWN else "none"
    code = "refused" if kind == "Refused" else "conflict" if kind == "ClaimLost" else "failed"
    cls = PortRefused if kind == "Refused" else PartialWrite if write == "partial" else PortError
    return cls(code, str(error), write, details, kind=kind)


def to_exception(error):
    if isinstance(error, dict):
        error = PortError(error["code"], error["message"], error["write"], error["details"], kind=error["kind"])
    kind, details = error.kind, error.details
    if kind in _CARRIED:
        family = details.get("family", "tracker")
        if family not in _FAMILIES:
            raise ValueError(f"unknown exception family: {family}")
        attached = [(item["name"], item["detail"]) for item in details.get("attached", [])]
        made = _rebuild(_CARRIED[kind], _FAMILIES[family], error.message, details.get("status"), attached,
                        details.get("case"), details.get("params"))
    elif kind == "TrackerError":
        made = TrackerError(error.message, details.get("status"))
    elif kind == "SettlePending":
        made = SettlePending(error.message)
    else:
        raise ValueError(f"unknown exception kind: {kind}")
    if "cause" in details:
        made.__cause__ = to_exception(details["cause"])
    return made
