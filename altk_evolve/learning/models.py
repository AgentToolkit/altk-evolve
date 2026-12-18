"""Scoped, transport-neutral durable learning contracts."""

from dataclasses import dataclass, asdict
from datetime import datetime
import hashlib
import json
from typing import Literal, Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from altk_evolve.processing.models import ProfileReference, Trajectory, TrajectoryBatch


class LearningConflict(ValueError):
    pass


class LearningNotFound(LookupError):
    pass


class LearningForbidden(PermissionError):
    pass


class LearningValidationError(ValueError):
    pass


class LostClaim(RuntimeError):
    """An expired, cancelled or superseded worker cannot publish."""


@dataclass(frozen=True)
class LearningScope:
    tenant_id: str
    namespace_id: str
    subject_id: str
    application_id: str

    def __post_init__(self):
        if any(not isinstance(v, str) or not v.strip() for v in asdict(self).values()):
            raise LearningValidationError("All trusted scope fields are required")

    @property
    def key(self) -> str:
        return hashlib.sha256(canonical(asdict(self)).encode()).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1, max_length=256)
    conversation_id: str = Field(min_length=1, max_length=256)
    event_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(min_length=1, max_length=1000)
    source_revision: str = Field(min_length=1, max_length=256)
    content_digest: str = Field(pattern="^[0-9a-f]{64}$")
    source_ref: str = Field(min_length=1, max_length=2048)
    context_event_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def distinct_events(self):
        if any(not value.strip() for value in (self.source_id, self.conversation_id, self.source_revision, self.source_ref)):
            raise ValueError("Evidence source identity and reference must be nonblank")
        for values in (self.event_ids, self.context_event_ids):
            if any(not value.strip() for value in values) or len(set(values)) != len(values):
                raise ValueError("Evidence events must be nonempty and unique")
        if set(self.event_ids).intersection(self.context_event_ids):
            raise ValueError("Contributing and supporting events must be disjoint")
        return self


class LearningSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    submission_id: str = Field(min_length=1, max_length=256)
    trajectory: Trajectory
    processing_profile: ProfileReference
    evidence: EvidenceReference

    @model_validator(mode="after")
    def bounded_identity(self):
        if self.trajectory.batch is None:
            raise ValueError("Durable learning requires a batch identity")
        batch = self.trajectory.batch
        if batch.aliases or batch.alias_revisions:
            raise ValueError("Durable learning does not yet accept batch aliases; submit one canonical contribution identity")
        if (self.evidence.source_id, self.evidence.conversation_id, self.evidence.source_revision) != (
            batch.source,
            batch.conversation_id,
            batch.revision,
        ):
            raise ValueError("Evidence and batch source identity must agree")
        if len(self.trajectory.messages) + len(self.trajectory.context_messages) > 2000:
            raise ValueError("Too many input messages")
        reserved = {
            "tenant_id",
            "namespace_id",
            "user_id",
            "owner_id",
            "agent_id",
            "application_id",
            "processing",
            "learning",
            "visibility",
            "legal_hold",
        }
        if reserved.intersection(self.trajectory.metadata):
            raise ValueError("Input metadata cannot override identity or protection")
        return self


JobStatus = Literal["queued", "running", "retry_wait", "succeeded", "failed", "cancelled", "expired"]


class ResultReference(BaseModel):
    entity_id: str
    processor_id: str


class JobReceipt(BaseModel):
    job_id: str
    status: JobStatus
    accepted_at: datetime
    profile_id: str
    profile_revision: int
    batch: TrajectoryBatch
    input_expires_at: datetime
    deduplicated: bool = False


ResultStatus = Literal["pending_evidence", "verified", "withdrawn", "mixed", "empty"]


class JobView(JobReceipt):
    evidence: EvidenceReference
    result_status: ResultStatus = "pending_evidence"
    result_states: dict[str, str] = Field(default_factory=dict)
    revision: int
    attempts: int
    max_attempts: int
    completed_processors: list[str] = Field(default_factory=list)
    result_refs: list[ResultReference] = Field(default_factory=list)
    error_code: str | None = None
    finished_at: datetime | None = None
