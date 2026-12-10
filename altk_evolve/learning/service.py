"""Durable service around the existing ProcessingManager; no alternate pipeline."""

from collections.abc import Callable, Collection
from contextlib import contextmanager
import hashlib
import threading
from typing import Any

from altk_evolve.learning.models import (
    LearningScope,
    LearningSubmission,
    LearningForbidden,
    LearningValidationError,
    LostClaim,
    canonical,
)
from altk_evolve.learning.store import PostgresLearningStore
from altk_evolve.processing.models import ProfileReference, ProcessingError


class _ClaimGuard:
    def __init__(self, store, claim, preference_check=None):
        self.store, self.claim = store, claim
        self.preference_check = preference_check

    def before_commit(self, backend, namespace_id):
        from altk_evolve.backend.postgres import PostgresEntityBackend

        if not isinstance(backend, PostgresEntityBackend) or not backend.in_transaction or namespace_id != self.claim.scope.namespace_id:
            raise LearningValidationError("Learning requires its scoped PostgreSQL entity transaction")
        self.store.assert_claim(backend.conn, self.claim)
        if self.preference_check:
            self.preference_check(backend.conn, self.claim.scope, True)

    def after_commit(self, backend, namespace_id, checkpoint, updates, *, duplicate):
        if checkpoint is None or "processor_id" not in checkpoint[1]:
            raise LearningValidationError("Durable learning requires a processor checkpoint")
        processor = checkpoint[1]["processor_id"]
        refs = [
            {"entity_id": str(update.id), "processor_id": processor}
            for update in updates
            if update.id is not None and update.event != "DELETE"
        ]
        # Preserve a prior commit's references when recovery discovers its marker.
        backend.conn.execute(
            """UPDATE evolve_learning_jobs SET progress =
            CASE WHEN progress ? %s THEN progress ELSE progress || %s::jsonb END,revision=revision+1
            WHERE job_id=%s""",
            (processor, canonical({processor: refs}), self.claim.job_id),
        )


class LearningService:
    """Host-supplied clients are exclusive, preinitialized and remain host-owned.

    An optional factory is a standalone convenience: its clients are closed after
    each operation. Serving hosts should supply client= instead to avoid resetting
    process-global hook configuration by constructing clients during admission.
    """

    def __init__(
        self,
        store: PostgresLearningStore,
        client_factory: Callable[[LearningScope], Any] | None = None,
        *,
        allowed_profiles: Collection[str],
        profile_authorizer: Callable[[LearningScope, str], bool] | None = None,
        input_ttl_seconds=86400,
        max_attempts=3,
        lease_seconds=60,
        max_input_bytes=1048576,
        preference_check=None,
    ):
        if (
            not 1 <= input_ttl_seconds <= 604800
            or not 1 <= max_attempts <= 10
            or not 1 <= lease_seconds <= 600
            or not 1 <= max_input_bytes <= 16777216
        ):
            raise LearningValidationError("Invalid learning execution bounds")
        self.store, self.client_factory = store, client_factory
        self.preference_check = preference_check
        self.allowed_profiles = frozenset(allowed_profiles)
        self.profile_authorizer = profile_authorizer
        self.input_ttl_seconds, self.max_attempts = input_ttl_seconds, max_attempts
        self.lease_seconds, self.max_input_bytes = lease_seconds, max_input_bytes

    @contextmanager
    def _client(self, scope, supplied):
        if supplied is not None:
            yield supplied
            return
        if self.client_factory is None:
            raise LearningValidationError("An exclusively owned initialized client is required")
        client = self.client_factory(scope)
        try:
            yield client
        finally:
            client.backend.close()

    def submit(self, scope: LearningScope, submission: LearningSubmission | dict, *, client=None):
        return self._submit(scope, submission, client=client)

    def _profile_allowed(self, scope, profile_id):
        return profile_id in self.allowed_profiles or bool(self.profile_authorizer and self.profile_authorizer(scope, profile_id))

    def _submit(self, scope, submission, *, client=None, on_accept=None):
        submission = LearningSubmission.model_validate(submission).model_copy(deep=True)
        if not self._profile_allowed(scope, submission.processing_profile.id):
            raise LearningForbidden("Processing profile is not allowed")
        assert submission.trajectory.batch is not None
        submission.trajectory.batch = submission.trajectory.batch.model_copy(update={"scope": scope.key})
        payload = canonical(submission.model_dump(mode="json"))
        if len(payload.encode()) > self.max_input_bytes:
            raise LearningValidationError("Learning input is too large")
        digest = hashlib.sha256(payload.encode()).hexdigest()
        contribution = submission.model_dump(mode="json", exclude={"submission_id", "processing_profile"})
        contribution_digest = hashlib.sha256(canonical(contribution).encode()).hexdigest()
        batch = submission.trajectory.batch
        contribution_key = hashlib.sha256(
            canonical([scope.key, batch.source, batch.conversation_id, batch.batch_id, batch.revision]).encode()
        ).hexdigest()
        existing = self.store.duplicate(scope, submission.submission_id, digest, contribution_key, contribution_digest)
        if existing is not None:
            return existing
        with self._client(scope, client) as executor:
            from altk_evolve.backend.postgres import PostgresEntityBackend

            if not isinstance(executor.backend, PostgresEntityBackend):
                raise LearningValidationError("Durable learning currently requires PostgreSQL")
            if self.preference_check and on_accept is None:
                self.preference_check(executor.backend.conn, scope, False)
            plan = executor.processing.resolve(submission.processing_profile)
            if not plan.processor_types:
                raise LearningValidationError("Learning profile must contain a processor")

            def admission(conn):
                if not self.preference_check:
                    return True
                from altk_evolve.preferences import MemoryDisabled

                try:
                    self.preference_check(conn, scope, False)
                except MemoryDisabled:
                    if on_accept is None:
                        raise
                    return False  # Local history still archives; no learning is queued.
                return True

            return self.store.accept(
                scope,
                submission,
                digest,
                contribution_key,
                contribution_digest,
                plan.manifest(),
                plan.revision,
                ttl_seconds=self.input_ttl_seconds,
                max_attempts=self.max_attempts,
                on_accept=on_accept,
                admission=admission,
            )

    def get(self, scope, job_id):
        self.store.purge_expired()
        return self.store.get(scope, job_id)

    def list(self, scope, *, limit=50, offset=0):
        self.store.purge_expired()
        return self.store.list(scope, limit=limit, offset=offset)

    def cancel(self, scope, job_id, expected_revision):
        return self.store.cancel(scope, job_id, expected_revision)

    def retry(self, scope, job_id, expected_revision):
        return self.store.retry(scope, job_id, expected_revision, additional_attempts=self.max_attempts)

    def run_once(self, worker_id: str, *, client=None):
        if not worker_id.strip():
            raise LearningValidationError("Worker identity is required")
        claim = self.store.claim(worker_id, lease_seconds=self.lease_seconds)
        if claim is None:
            return None
        stopped, lost = threading.Event(), threading.Event()

        def heartbeat():
            while not stopped.wait(self.lease_seconds / 3):
                try:
                    if not self.store.renew(claim, lease_seconds=self.lease_seconds):
                        lost.set()
                        return
                except Exception:
                    lost.set()
                    return

        thread = threading.Thread(target=heartbeat, name="evolve-learning-heartbeat", daemon=True)
        thread.start()
        try:
            with self._client(claim.scope, client) as executor:
                self.execute_claim(claim, executor, lost=lost)
        except LostClaim:
            pass  # A replacement owner/cancellation is authoritative.
        except Exception as exc:
            import psycopg
            from altk_evolve.backend.base import ConcurrentEntityUpdate

            from litellm import RateLimitError, Timeout, ServiceUnavailableError, APIConnectionError

            retryable = isinstance(
                exc,
                (
                    psycopg.OperationalError,
                    psycopg.InterfaceError,
                    psycopg.errors.SerializationFailure,
                    psycopg.errors.DeadlockDetected,
                    ConcurrentEntityUpdate,
                    RateLimitError,
                    Timeout,
                    ServiceUnavailableError,
                    APIConnectionError,
                ),
            )
            from altk_evolve.preferences import MemoryDisabled

            code = "memory_disabled" if isinstance(exc, MemoryDisabled) else ("transient_failure" if retryable else "processing_failed")
            self.store.fail(claim, retryable=retryable, error_code=code, backoff_seconds=min(60, 2 ** min(claim.epoch, 6)))
        finally:
            stopped.set()
            thread.join(timeout=10)
        return self.get(claim.scope, claim.job_id)

    def execute_claim(self, claim, client, *, lost=None):
        """Internal worker entry; exposed for deterministic takeover/fault tests."""
        if self.preference_check:
            self.preference_check(client.backend.conn, claim.scope, False)
        submission = LearningSubmission.model_validate(claim.payload)
        trajectory = submission.trajectory
        assert trajectory.batch is not None
        if not self._profile_allowed(claim.scope, claim.profile_id):
            raise LearningForbidden("Processing profile is no longer allowed")
        plan = client.processing.resolve(ProfileReference(id=claim.profile_id, revision=claim.profile_revision))
        if plan.manifest() != claim.manifest:
            raise ProcessingError("Accepted processing plan changed")
        client.backend.validate_namespace(claim.scope.namespace_id)
        guard = _ClaimGuard(self.store, claim, self.preference_check)
        skipped = set()
        for processor in plan.manifest()["processors"]:
            keys = trajectory.batch.checkpoint_keys(processor["id"])
            if any(client.backend.get_processing_checkpoint(claim.scope.namespace_id, key) is not None for key in keys):
                # Alias registration is a write too; always fence it.
                client.backend.commit_prepared(
                    claim.scope.namespace_id,
                    [],
                    checkpoint=(keys[0], {"processor_id": processor["id"]}),
                    checkpoint_aliases=tuple(keys[1:]),
                    commit_guard=guard,
                )
                skipped.add(processor["id"])
        generated = client.processing.generate(trajectory, plan=plan, skipped=skipped)
        if lost is not None and lost.is_set():
            raise LostClaim("Heartbeat lost")
        for result, stamp in generated.batches:
            # Evidence-pending candidates are append-only. Reconciliation belongs
            # to the later verified-publication step, never this staging commit.
            result.enable_conflict_resolution = False
            for entity in result.entities:
                entity.metadata = {
                    **{
                        key: value
                        for key, value in entity.metadata.items()
                        if key not in {"owner_id", "agent_id", "visibility", "tenant_id", "namespace_id", "legal_hold"}
                    },
                    "user_id": claim.scope.subject_id,
                    "owner_id": claim.scope.subject_id,
                    "agent_id": claim.scope.application_id,
                    "visibility": "private",
                    "application_id": claim.scope.application_id,
                    "learning": {
                        "job_id": claim.job_id,
                        "verification": "pending",
                        "evidence": submission.evidence.model_dump(mode="json"),
                    },
                }
        client.processing.persist(generated, client=client, namespace_id=claim.scope.namespace_id, commit_guard=guard)
        # Every processor already committed atomically with its receipt progress.
        # Finalization can crash and recover from those checkpoints without replay.
        with client.backend.transaction(claim.scope.namespace_id):
            guard.before_commit(client.backend, claim.scope.namespace_id)
            for processor in plan.manifest()["processors"]:
                if (
                    client.backend.get_processing_checkpoint(claim.scope.namespace_id, trajectory.batch.checkpoint_key(processor["id"]))
                    is None
                ):
                    raise LearningValidationError("Processor checkpoint missing at completion")
            client.backend.conn.execute(
                """UPDATE evolve_learning_jobs SET status='succeeded',revision=revision+1,
                finished_at=clock_timestamp(),worker_id=NULL,lease_until=NULL WHERE job_id=%s""",
                (claim.job_id,),
            )
