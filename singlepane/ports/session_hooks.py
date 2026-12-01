"""Role session notification port contract."""
from typing import Literal, Protocol


class SessionHooks(Protocol):
    def role_session_started(self, role: str, project: str, task_id: str, board: str) -> None: ...
    def role_session_ended(self, role: str, project: str, task_id: str, board: str,
                           outcome: Literal["completed", "blocked", "crashed", "stale"]) -> None: ...
