"""Administrator-bound Langfuse v2 observations; never ingest child span copies."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit, quote

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from altk_evolve.learning.evidence import SourceEvent, SourceSnapshot, snapshot_digest
from altk_evolve.learning.models import EvidenceReference, LearningForbidden, LearningScope, canonical
from altk_evolve.processing.models import ProfileReference, TrajectoryOutcome


class SourceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_user_id: str = Field(min_length=1)
    source_application_id: str | None = Field(default=None, min_length=1)
    tenant_id: str = Field(min_length=1)
    namespace_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    application_id: str = Field(min_length=1)

    @property
    def scope(self):
        return LearningScope(**self.model_dump(exclude={"source_user_id", "source_application_id"}))


class LangfuseSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_id: str = Field(min_length=1, max_length=256)
    base_url: str
    project_id: str = Field(min_length=1)
    application_metadata_key: str = Field(default="application_id", min_length=1, max_length=128)
    project_application_id: str | None = Field(default=None, min_length=1)
    public_key: SecretStr
    secret_key: SecretStr
    bindings: list[SourceBinding] = Field(min_length=1)
    processing_profile: ProfileReference
    outcome_score_name: str | None = Field(default=None, min_length=1, max_length=256)
    allow_http: bool = False
    inactivity_seconds: int = Field(default=60, ge=1, le=86400)
    max_batch_age_seconds: int = Field(default=300, ge=1, le=86400)
    max_batch_events: int = Field(default=200, ge=2, le=1000)
    poll_seconds: int = Field(default=30, ge=1, le=3600)
    watch_limit: int = Field(default=10, ge=1, le=100)
    overlap_seconds: int = Field(default=300, ge=0, le=86400)
    lease_seconds: int = Field(default=60, ge=10, le=600)
    max_response_bytes: int = Field(default=4194304, ge=16384, le=16777216)

    @model_validator(mode="after")
    def admin_binding(self):
        url = urlsplit(self.base_url)
        if (
            url.scheme not in ({"https", "http"} if self.allow_http else {"https"})
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Source URL must be an administrator-defined HTTP(S) origin without credentials/query")
        if len({(b.source_user_id, b.source_application_id or b.application_id) for b in self.bindings}) != len(self.bindings):
            raise ValueError("Source user/application pairs must have one explicit scope mapping")
        for binding in self.bindings:
            binding.scope  # Validate trusted identity fields, including whitespace.
        return self

    @property
    def fingerprint(self):
        data = self.model_dump(mode="json", exclude={"public_key", "secret_key"})
        return hashlib.sha256(canonical(data).encode()).hexdigest()


class SourceUnavailable(RuntimeError):
    """Sanitized operational failure, with no response, credential or input content."""


def root_events(observation: dict[str, Any]) -> list[SourceEvent]:
    """Canonical root output only. Stable native message IDs are mandatory."""
    if observation.get("parentObservationId") and not observation.get("isRootObservation"):
        raise ValueError("Only root observations can provide canonical messages")
    output = observation.get("output")
    if isinstance(output, str):
        output = json.loads(output)
    messages = output.get("messages", []) if isinstance(output, dict) else []
    events = []
    seen = set()
    for raw in messages:
        role = raw.get("role") or {"human": "user", "ai": "assistant"}.get(raw.get("type"), raw.get("type"))
        identity = raw.get("id")
        if not isinstance(identity, str) or not identity or identity in seen:
            raise ValueError("Canonical messages require unique stable source IDs")
        seen.add(identity)
        message = {"role": role, "content": raw.get("content", "")}
        for key in ("tool_calls", "tool_call_id", "name"):
            if raw.get(key):
                message[key] = raw[key]
        events.append(SourceEvent(id=identity, message=message, source_pointer=str(observation["id"])))
    return events


def complete_units(events: list[SourceEvent]) -> list[list[SourceEvent]]:
    """Do not split assistant calls from results or ingest an incomplete turn."""
    units, current, pending = [], [], set()
    for event in events:
        message = event.message
        current.append(event)
        if message["role"] == "assistant":
            calls = message.get("tool_calls", [])
            for call in calls:
                if not call.get("id") or call["id"] in pending:
                    raise ValueError("Tool calls require unique IDs")
                pending.add(call["id"])
            if not calls and not pending:
                units.append(current)
                current = []
        elif message["role"] == "tool":
            identity = message.get("tool_call_id")
            if identity not in pending:
                raise ValueError("Tool result has no corresponding call")
            pending.remove(identity)
    return units


def input_context_count(observation, events):
    """Completed turns in root input are supporting context, not fresh work."""
    raw = observation.get("input")
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict) or not isinstance(raw.get("messages"), list):
        return 0
    prefix = root_events({**observation, "output": raw})
    if len(prefix) > len(events) or any(a.id != b.id or a.message != b.message for a, b in zip(prefix, events)):
        raise ValueError("Root input must be an exact prefix of canonical output")
    return sum(map(len, complete_units(prefix)))


class LangfuseSource:
    def __init__(self, config: LangfuseSourceConfig, http_client=None, deletion_lookup=None, outcome_observer=None):
        import httpx

        self.config = config
        self.deletion_lookup = deletion_lookup
        self.outcome_observer = outcome_observer
        self.http = http_client or httpx.Client(timeout=30, follow_redirects=False)
        self.bindings = {(b.source_user_id, b.source_application_id or b.application_id): b for b in config.bindings}

    def close(self):
        self.http.close()

    def _get(self, params, path="/api/public/v2/observations"):
        params = dict(params)
        if path == "/api/public/v2/observations":
            params["fields"] = params.get("fields", "basic") + ",metadata"
            params["expandMetadata"] = self.config.application_metadata_key + ",conversation_url"
        try:
            with self.http.stream(
                "GET",
                self.config.base_url.rstrip("/") + path,
                params=params,
                auth=(self.config.public_key.get_secret_value(), self.config.secret_key.get_secret_value()),
                follow_redirects=False,
            ) as response:
                if response.is_error:
                    raise SourceUnavailable(f"source_http_{response.status_code}")
                response.raise_for_status()
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > self.config.max_response_bytes:
                        raise SourceUnavailable("source_response_too_large")
                    chunks.append(chunk)
                result = json.loads(b"".join(chunks))
                if not isinstance(result.get("data"), list):
                    raise SourceUnavailable("invalid_source_response")
                return result
        except SourceUnavailable:
            raise
        except Exception:
            raise SourceUnavailable("source_fetch_failed") from None

    def discover(self, *, since: str | None = None, until: str | None = None, cursor: str | None = None):
        params = {"limit": 100, "fields": "basic,time", "isRootObservation": "true"}
        for key, value in (("fromStartTime", since), ("toStartTime", until), ("cursor", cursor)):
            if value:
                params[key] = value
        return self._get(params)

    def observation(self, identity: str):
        # ClickHouse can expose several physical revisions until background merge.
        # Follow every matching page and select the latest consistent source version.
        params = {
            "limit": 1000,
            "fields": "basic,io,time",
            "filter": json.dumps([{"column": "id", "operator": "=", "type": "string", "value": identity}]),
        }
        matches: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(100):
            result = self._get(params)
            matches.extend(row for row in result["data"] if row.get("id") == identity)
            cursor = result.get("meta", {}).get("cursor")
            if not cursor:
                break
            if cursor in seen:
                raise SourceUnavailable("invalid_source_cursor")
            seen.add(cursor)
            params["cursor"] = cursor
        else:
            raise SourceUnavailable("source_history_too_large")
        if not matches:
            return None
        if len({(r.get("traceId"), r.get("projectId")) for r in matches}) != 1:
            raise SourceUnavailable("ambiguous_source_identity")
        version = max(str(r.get("updatedAt") or r.get("createdAt") or "") for r in matches)
        latest = [r for r in matches if str(r.get("updatedAt") or r.get("createdAt") or "") == version]
        keys = ("userId", "metadata", "sessionId", "input", "output", "endTime", "parentObservationId", "isRootObservation")
        if len({canonical({key: r.get(key) for key in keys}) for r in latest}) != 1:
            raise SourceUnavailable("ambiguous_source_revision")
        return latest[0]

    def conversation_url(self, observation):
        """Agent-supplied navigation metadata on the scoped root observation."""
        from altk_evolve.learning.models import validate_conversation_url

        metadata = observation.get("metadata") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                return None
        value = metadata.get("conversation_url") if isinstance(metadata, dict) else None
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError("Invalid conversation URL metadata")
        return validate_conversation_url(value)

    def outcome(self, observation):
        """Only a configured Boolean trace score is authoritative; absence is unknown."""
        if not self.config.outcome_score_name:
            return None
        result = self._get(
            {
                "traceId": observation["traceId"],
                "name": self.config.outcome_score_name,
                "dataType": "BOOLEAN",
                "fields": "subject",
                "limit": 100,
            },
            "/api/public/v3/scores",
        )
        if result.get("meta", {}).get("cursor"):
            raise SourceUnavailable("ambiguous_outcome_score")
        scores = [
            s
            for s in result["data"]
            if s.get("projectId") == self.config.project_id
            and s.get("name") == self.config.outcome_score_name
            and s.get("dataType") == "BOOLEAN"
            and s.get("subject", {}).get("kind") == "trace"
            and s["subject"].get("id") == observation["traceId"]
        ]
        if not scores:
            if self.outcome_observer:
                self.outcome_observer(self.config.source_id, observation["id"], self.config.outcome_score_name, None)
            return None
        if len(scores) != 1 or not isinstance(scores[0].get("value"), bool):
            raise SourceUnavailable("ambiguous_outcome_score")
        if self.outcome_observer:
            self.outcome_observer(self.config.source_id, observation["id"], self.config.outcome_score_name, scores[0]["value"])
        return TrajectoryOutcome(success=scores[0]["value"])

    def _execute_deletion(self, operation, *, confirmer=None):
        """Retry an already authorized durable intent; HTTP failure is not success."""
        try:
            # A retry may follow a long outage: refuse newly arrived/foreign roots.
            # Empty results are allowed only because this durable intent already
            # captured verified ownership before the first DELETE attempt.
            scope = LearningScope(**operation["scope_json"])
            allowed = {r["id"]: r["sessionId"] for r in operation["roots"]}
            cursor, seen = None, set()
            for _ in range(100):
                params = {"traceId": operation["trace_id"], "fields": "basic", "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                page = self._get(params)
                for row in page["data"]:
                    if row.get("traceId") != operation["trace_id"] or row.get("projectId") != self.config.project_id:
                        raise LearningForbidden("Source returned a foreign trace")
                    if row.get("isRootObservation") or not row.get("parentObservationId"):
                        if row["id"] not in allowed or row.get("sessionId") != allowed[row["id"]] or self.binding(row).scope != scope:
                            raise LearningForbidden("Trace ownership changed after deletion intent")
                cursor = page.get("meta", {}).get("cursor")
                if not cursor:
                    break
                if cursor in seen:
                    raise SourceUnavailable("invalid_source_cursor")
                seen.add(cursor)
            else:
                raise SourceUnavailable("trace_too_large_to_authorize_deletion")
            with self.http.stream(
                "DELETE",
                self.config.base_url.rstrip("/") + "/api/public/traces/" + quote(operation["trace_id"], safe=""),
                auth=(self.config.public_key.get_secret_value(), self.config.secret_key.get_secret_value()),
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                # A successful source deletion acknowledgement is authoritative;
                # data disappearance can lag asynchronously and is not the proof.
                if not 200 <= response.status_code < 300:
                    raise SourceUnavailable("source_deletion_unconfirmed")
            if confirmer is not None:
                confirmer(operation)
            else:
                self.source_store.confirm_deletion(operation)
            return {"operation_id": operation["operation_id"], "status": "confirmed", "affected_observations": len(operation["roots"])}
        except Exception:
            raise SourceUnavailable("source_deletion_unconfirmed") from None

    def delete_reference(self, scope, reference, receipt_id, *, confirmer=None):
        """Admin-only host action. The receipt ID is idempotency, never caller proof."""
        if not isinstance(receipt_id, str) or not receipt_id.strip() or len(receipt_id) > 256:
            raise ValueError("Deletion operation ID must contain 1..256 characters")
        if reference.source_id != self.config.source_id or scope not in [b.scope for b in self.config.bindings]:
            raise LearningForbidden("Source deletion scope is not authorized")
        operation = self.source_store.deletion_operation(self.config.source_id, scope, receipt_id)
        if operation is not None:
            if operation["reference_json"] != reference.model_dump(mode="json"):
                raise LearningForbidden("Deletion operation refers to different evidence")
            if operation["status"] == "confirmed":
                return {"operation_id": receipt_id, "status": "confirmed", "affected_observations": len(operation["roots"])}
            return self._execute_deletion(operation, confirmer=confirmer)
        root = self.observation(reference.source_ref)
        if root is None:
            raise SourceUnavailable("source_deletion_unconfirmed")
        if self.binding(root).scope != scope or root.get("sessionId") != reference.conversation_id:
            raise LearningForbidden("Source deletion scope does not match evidence")
        trace_id = root.get("traceId")
        if not isinstance(trace_id, str) or not trace_id or len(trace_id) > 256:
            raise SourceUnavailable("invalid_source_trace")
        roots, cursor, seen = [], None, set()
        for _ in range(100):
            params = {"traceId": trace_id, "fields": "basic", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            page = self._get(params)
            for row in page["data"]:
                if row.get("traceId") != trace_id or row.get("projectId") != self.config.project_id:
                    raise LearningForbidden("Source returned a foreign trace")
                if row.get("isRootObservation") or not row.get("parentObservationId"):
                    if self.binding(row).scope != scope or not row.get("sessionId"):
                        raise LearningForbidden("Trace has foreign or unknown root ownership")
                    roots.append({"id": row["id"], "sessionId": row["sessionId"]})
            cursor = page.get("meta", {}).get("cursor")
            if not cursor:
                break
            if cursor in seen:
                raise SourceUnavailable("invalid_source_cursor")
            seen.add(cursor)
        else:
            raise SourceUnavailable("trace_too_large_to_authorize_deletion")
        if not any(r["id"] == reference.source_ref for r in roots):
            raise SourceUnavailable("source_deletion_unconfirmed")
        roots = list({root["id"]: root for root in roots}.values())
        operation = self.source_store.prepare_deletion(self.config.source_id, scope, reference, receipt_id, trace_id, roots)
        return self._execute_deletion(operation, confirmer=confirmer)

    def retry_deletions(self, *, confirmer=None):
        for operation in self.source_store.pending_deletions(self.config.source_id):
            self._execute_deletion(operation, confirmer=confirmer)

    def binding(self, observation):
        # A project-scoped API key is necessary, but also require explicit returned project.
        if observation.get("projectId") != self.config.project_id:
            raise LearningForbidden("Source project does not match configured project")
        metadata = observation.get("metadata") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = {}
        source_app = self.config.project_application_id
        if source_app is None:
            source_app = metadata.get(self.config.application_metadata_key) if isinstance(metadata, dict) else None
        if not isinstance(source_app, str) or not source_app.strip():
            raise LearningForbidden("Source application attribution is required")
        binding = self.bindings.get((observation.get("userId"), source_app))
        if binding is None:
            raise LearningForbidden("Source identity has no administrator mapping")
        return binding

    def assert_current(self, scope, reference, conn):
        """Same-DB publication fence for confirmed receipts; never network I/O."""
        from altk_evolve.learning.models import LearningConflict

        if reference.source_id != self.config.source_id or scope not in [b.scope for b in self.config.bindings]:
            raise LearningForbidden("Evidence source is not authorized for scope")
        conn.execute("SELECT 1 FROM evolve_sources WHERE source_id=%s FOR SHARE", (reference.source_id,))
        row = conn.execute(
            """SELECT 1 FROM evolve_source_deletions WHERE source_id=%s AND scope_key=%s
            AND observation_id=%s AND conversation_id=%s""",
            (reference.source_id, scope.key, reference.source_ref, reference.conversation_id),
        ).fetchone()
        if row:
            raise LearningConflict("Source was authoritatively deleted before publication")
        current = conn.execute(
            """SELECT digest FROM evolve_source_ranges WHERE source_id=%s AND scope_key=%s
            AND observation_id=%s AND range_key=%s""",
            (reference.source_id, scope.key, reference.source_ref, self.source_store.range_key(reference)),
        ).fetchone()
        digest = current["digest"] if isinstance(current, dict) else current[0] if current else None
        if digest != reference.content_digest:
            raise LearningConflict("Known source revision changed before publication")

    def fetch(self, scope: LearningScope, reference: EvidenceReference) -> SourceSnapshot:
        if reference.source_id != self.config.source_id or scope not in [b.scope for b in self.config.bindings]:
            raise LearningForbidden("Evidence source is not authorized for this scope")
        if self.deletion_lookup:
            receipt = self.deletion_lookup(reference.source_id, scope, reference.source_ref, reference.conversation_id)
            if receipt:
                return SourceSnapshot(
                    status="deleted", source_id=reference.source_id, conversation_id=reference.conversation_id, revision=receipt
                )
        unavailable = SourceSnapshot(
            status="unavailable",
            source_id=reference.source_id,
            conversation_id=reference.conversation_id,
            revision=reference.source_revision,
        )
        try:
            observation = self.observation(reference.source_ref)
            if observation is None:
                return unavailable  # Absence is NOT authoritative deletion.
            if self.binding(observation).scope != scope or observation.get("sessionId") != reference.conversation_id:
                raise LearningForbidden("Evidence identity does not match trusted scope")
            ids = set(reference.event_ids + reference.context_event_ids)
            events = root_events(observation)
            selected = [e for e in events if e.id in ids]
            if {e.id for e in selected} != ids:
                return unavailable
            outcome = self.outcome(observation)
            if hasattr(self, "source_store") and not self.source_store.observe_root(
                reference.source_id, scope, observation, events, outcome, reference
            ):
                return unavailable
            digest = snapshot_digest(selected, outcome)
            return SourceSnapshot(
                status="available",
                source_id=reference.source_id,
                conversation_id=reference.conversation_id,
                revision=digest,
                events=selected,
                outcome=outcome,
            )
        except (SourceUnavailable, ValueError, KeyError, TypeError):
            return unavailable
