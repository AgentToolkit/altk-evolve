"""Internal storage capability for fenced prepared commits; never transport input."""

from typing import Any, Protocol


class CommitGuard(Protocol):
    def before_commit(self, backend: Any, namespace_id: str) -> None: ...

    def after_commit(
        self, backend: Any, namespace_id: str, checkpoint: tuple[str, dict] | None, updates: list, *, duplicate: bool
    ) -> None: ...
