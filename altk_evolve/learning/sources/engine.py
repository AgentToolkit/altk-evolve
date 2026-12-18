"""Automatic bounded ingestion with queue-first, fenced source checkpoints."""

from datetime import datetime, timedelta, timezone
import hashlib
import threading

from altk_evolve.learning.evidence import snapshot_digest
from altk_evolve.learning.models import EvidenceReference, LearningForbidden, LearningSubmission, LostClaim, canonical
from altk_evolve.processing.models import Trajectory, TrajectoryBatch
from .langfuse import SourceUnavailable, complete_units, root_events, input_context_count


def event_hash(event, outcome=None, context=()):
    return hashlib.sha256(
        canonical(
            {
                "message": event.message,
                "outcome": outcome.model_dump(mode="json") if outcome else None,
                "context": [{"id": e.id, "message": e.message} for e in context],
            }
        ).encode()
    ).hexdigest()


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class SourceIngestor:
    def __init__(self, source, store, learning_service, client, *, deletion_confirmer=None, correction_handler=None):
        self.source, self.store, self.learning_service, self.client = source, store, learning_service, client
        self.deletion_confirmer = deletion_confirmer
        self.correction_handler = correction_handler
        self.store.register(source.config.source_id, source.config.fingerprint)
        self.source.source_store = store
        self.source.deletion_lookup = store.deletion
        self.source.outcome_observer = store.observe_outcome

    def _observation(self, claim, observation, now):
        config = self.source.config
        if observation.get("projectId") != config.project_id:
            raise SourceUnavailable("source_project_mismatch")
        try:
            binding = self.source.binding(observation)
        except LearningForbidden:
            return 0  # Explicitly unmapped source identities are outside this deployment.
        conversation = observation.get("sessionId")
        if not conversation:
            return 0
        if self.store.deletion(config.source_id, binding.scope, observation["id"], conversation):
            return 0
        events = root_events(observation)
        units = complete_units(events)
        context_count = input_context_count(observation, events)
        changed_at = timestamp(observation.get("updatedAt") or observation["startTime"])
        started = timestamp(observation["startTime"])
        ready = (
            bool(observation.get("endTime"))
            or (now - changed_at).total_seconds() >= config.inactivity_seconds
            or (now - started).total_seconds() >= config.max_batch_age_seconds
            or sum(map(len, units)) >= config.max_batch_events
        )
        # Watches retain only IDs, and independently revisit old observations forever.
        self.store.watch(claim, observation["id"])
        if not ready:
            return 0
        outcome = self.source.outcome(observation)
        plan = self.store.plan_observation(config.source_id, binding.scope, observation, events, outcome)
        if self.correction_handler is not None and plan["invalidated_digests"]:

            def on_change(conn):
                self.store.observe_root(config.source_id, binding.scope, observation, events, outcome, conn=conn, plan=plan)

            self.correction_handler(
                binding.scope, config.source_id, conversation, observation["id"], plan["invalidated_digests"], on_change
            )
        elif not self.store.observe_root(config.source_id, binding.scope, observation, events, outcome):
            raise SourceUnavailable("stale_source_revision")
        known = self.store.hashes(config.source_id, binding.scope, conversation)
        accepted = 0
        previous = []
        offset = 0
        for unit in units:
            offset += len(unit)
            if offset <= context_count:
                previous = unit
                continue
            if len(unit) > config.max_batch_events:
                raise SourceUnavailable("source_tool_unit_too_large")
            # Whole completed turns preserve tool call/result causality. Context is
            # a bounded prior completed turn, never an independently repeated chunk.
            context = previous if len(previous) <= 1000 and len(previous) + len(unit) <= 2000 else []
            context = [e for e in context if e.id not in {x.id for x in unit}]
            if all(known.get(e.id) == event_hash(e, outcome, context) for e in unit):
                previous = unit
                continue
            selected = context + unit
            revision = snapshot_digest(selected, outcome)
            batch_id = hashlib.sha256(canonical([e.id for e in unit]).encode()).hexdigest()
            submission = LearningSubmission(
                submission_id=hashlib.sha256(
                    canonical([config.source_id, binding.scope.key, conversation, batch_id, revision]).encode()
                ).hexdigest(),
                processing_profile=config.processing_profile,
                evidence=EvidenceReference(
                    source_id=config.source_id,
                    conversation_id=conversation,
                    event_ids=[e.id for e in unit],
                    context_event_ids=[e.id for e in context],
                    source_revision=revision,
                    content_digest=revision,
                    source_ref=observation["id"],
                    conversation_url=self.source.conversation_url(observation),
                ),
                trajectory=Trajectory(
                    outcome=outcome,
                    messages=[e.message for e in unit],
                    context_messages=[e.message for e in context],
                    batch=TrajectoryBatch(source=config.source_id, conversation_id=conversation, batch_id=batch_id, revision=revision),
                ),
            )
            # Register accepted-input evidence ranges as well as verified ranges,
            # so later corrections can purge/fence still-queued old input.
            if not self.store.observe_root(config.source_id, binding.scope, observation, events, outcome, submission.evidence):
                raise SourceUnavailable("stale_source_revision")
            # No source checkpoint is advanced before this durable acceptance.
            receipt = self.learning_service.submit(binding.scope, submission, client=self.client)
            hashes = {e.id: event_hash(e, outcome, context) for e in unit}
            self.store.accepted(claim, binding.scope, conversation, hashes, receipt.job_id)
            known.update(hashes)
            previous = unit
            accepted += 1
        return accepted

    def retry_corrections(self):
        if self.correction_handler is None:
            return
        scopes = {b.scope.key: b.scope for b in self.source.config.bindings}
        for pending in self.store.pending_corrections(self.source.config.source_id):
            scope = scopes.get(pending["scope_key"])
            if scope is None:
                raise LearningForbidden("Pending correction scope is no longer mapped")

            def on_change(conn, pending=pending, scope=scope):
                self.store.acknowledge_corrections(
                    conn,
                    self.source.config.source_id,
                    scope,
                    pending["observation_id"],
                    {"version": pending["version"], "digest": pending["digest"]},
                    pending["invalidated_digests"],
                )

            self.correction_handler(
                scope,
                self.source.config.source_id,
                pending["conversation_id"],
                pending["observation_id"],
                pending["invalidated_digests"],
                on_change,
            )

    def run_once(self, worker_id):
        config = self.source.config
        claim = self.store.claim(config.source_id, worker_id, config.lease_seconds)
        if claim is None:
            return 0
        stop, lost = threading.Event(), threading.Event()

        def heartbeat():
            while not stop.wait(config.lease_seconds / 3):
                try:
                    self.store.renew(claim, config.lease_seconds)
                except Exception:
                    lost.set()
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        count, error = 0, None
        try:
            self.retry_corrections()
            self.source.retry_deletions(confirmer=self.deletion_confirmer)
            now = datetime.now(timezone.utc)
            for identity in self.store.watches(config.source_id, limit=config.watch_limit):
                if lost.is_set():
                    raise LostClaim("Source lease lost")
                try:
                    observation = self.source.observation(identity)
                    if observation is not None:
                        count += self._observation(claim, observation, now)
                    else:
                        error = "source_ingestion_failed"
                except LostClaim:
                    raise
                except Exception:
                    error = "source_ingestion_failed"
                # Round-robin fairness also applies to failed/missing observations.
                self.store.watch(claim, identity)
            state = self.store.state(config.source_id)["cursor"]
            until = state.get("until") or now.isoformat()
            page = self.source.discover(since=state.get("since"), until=until, cursor=state.get("page"))
            page_failed = False
            discovered = {row["id"]: row for row in page["data"]}
            for observation in sorted(discovered.values(), key=lambda o: (o.get("startTime", ""), o["id"])):
                if lost.is_set():
                    raise LostClaim("Source lease lost")
                try:
                    current = self.source.observation(observation["id"])
                    if current is None:
                        raise SourceUnavailable("source_observation_unavailable")
                    count += self._observation(claim, current, now)
                except LostClaim:
                    raise
                except Exception:
                    page_failed = True
                    error = "source_ingestion_failed"
            cursor = page.get("meta", {}).get("cursor")
            next_state = (
                {"since": state.get("since"), "until": until, "page": cursor}
                if cursor
                else {"since": (timestamp(until) - timedelta(seconds=config.overlap_seconds)).isoformat()}
            )
            if not page_failed:
                self.store.checkpoint(claim, next_state)
        except LostClaim:
            lost.set()
        except Exception:
            error = "source_ingestion_failed"  # No source content or credentials in operational health.
        finally:
            stop.set()
            thread.join()
            if not lost.is_set():
                self.store.release(claim, error, delay_seconds=config.poll_seconds)
        return count
