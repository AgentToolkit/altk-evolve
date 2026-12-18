"""Registered source contracts and claim-level evidence validation.

Source credentials and routing belong to the administrator. Submitted references
are opaque identifiers, never URLs to fetch. Semantic assessments are model
judgments with checked exact quotations, not mathematical proof of truth.
"""

from __future__ import annotations

import hashlib
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from altk_evolve.learning.models import EvidenceReference, LearningScope, LearningForbidden, LearningNotFound, canonical
from altk_evolve.processing.models import TrajectoryOutcome


class SourceReadError(RuntimeError):
    """A registered source failed to provide a bounded current snapshot."""


class SourceEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(min_length=1, max_length=256)
    message: dict[str, Any]
    source_pointer: str = Field(default="", max_length=2048)

    @model_validator(mode="after")
    def valid_message(self):
        if self.message.get("role") not in {"user", "assistant", "system", "tool", "developer"}:
            raise ValueError("Source event requires a normalized message role")
        if not isinstance(self.message.get("content", ""), (str, list)):
            raise ValueError("Source event content must be text or structured content")
        return self


def snapshot_digest(events: list[SourceEvent], outcome: TrajectoryOutcome | None = None) -> str:
    """Hash the exact ordered range, including authoritative explicit outcome."""
    data = {"events": [event.model_dump(mode="json") for event in events], "outcome": outcome.model_dump(mode="json") if outcome else None}
    return hashlib.sha256(canonical(data).encode()).hexdigest()


class SourceSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["available", "deleted", "unavailable"]
    source_id: str = Field(min_length=1, max_length=256)
    conversation_id: str = Field(min_length=1, max_length=256)
    revision: str = Field(min_length=1, max_length=256)
    events: list[SourceEvent] = Field(default_factory=list, max_length=2000)
    outcome: TrajectoryOutcome | None = None

    @property
    def content_digest(self) -> str:
        return snapshot_digest(self.events, self.outcome)

    @model_validator(mode="after")
    def unique_events(self):
        if len({event.id for event in self.events}) != len(self.events):
            raise ValueError("Source event IDs must be unique")
        if self.status != "available" and self.events:
            raise ValueError("Unavailable or deleted snapshots cannot carry source content")
        return self


class SourceAdapter(Protocol):
    def fetch(self, scope: LearningScope, reference: EvidenceReference) -> SourceSnapshot:
        """Authorize scope, then read the current exact range from the source.

        Missing/list-absent records are unavailable unless the source has an
        authoritative deletion signal. Revision/digest refer only to this range.
        """
        ...


class SourceRegistry:
    def __init__(self):
        self._sources: dict[str, SourceAdapter] = {}

    def register(self, source_id: str, adapter: SourceAdapter) -> None:
        if not source_id.strip() or source_id in self._sources:
            raise ValueError("Source ID must be nonempty and registered once")
        self._sources[source_id] = adapter

    def fetch(self, scope: LearningScope, reference: EvidenceReference) -> SourceSnapshot:
        if reference.source_id not in self._sources:
            raise LearningForbidden("Evidence source is not registered")
        try:
            snapshot = self._sources[reference.source_id].fetch(scope, reference)
        except (LearningForbidden, LearningNotFound):
            raise
        except Exception:
            raise SourceReadError("Registered source read failed") from None
        if len(snapshot.model_dump_json().encode()) > 1048576:
            raise SourceReadError("Source snapshot exceeds verification input limit")
        if snapshot.source_id != reference.source_id or snapshot.conversation_id != reference.conversation_id:
            raise LearningForbidden("Source returned a different evidence identity")
        return snapshot
