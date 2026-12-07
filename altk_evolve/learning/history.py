"""Evolve-managed source history using the same PostgreSQL learning engine."""

from __future__ import annotations

from altk_evolve.db.postgres_schema import schema_initialization

from datetime import UTC, datetime

from altk_evolve.learning.evidence import SourceEvent, SourceSnapshot
from altk_evolve.learning.models import EvidenceReference, LearningNotFound, LearningSubmission


class ManagedHistoryService:
    def __init__(self, store, learning, evidence, *, source_id="managed"):
        self.store, self.learning, self.evidence, self.source_id = store, learning, evidence, source_id
        with store.transaction() as conn, schema_initialization(conn):
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_managed_history (
                scope_key TEXT NOT NULL, conversation_id TEXT NOT NULL, batch_id TEXT NOT NULL,
                revision TEXT NOT NULL, snapshot JSONB, deleted BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                PRIMARY KEY(scope_key,conversation_id,batch_id))""")
        evidence.registry.register(source_id, self)

    def save(self, scope, submission, *, client):
        """Archive and accept atomically. Source identity/digest are server-owned.

        Contributing/context event IDs are supplied in message order. The source
        archive retains explicit caller-reported outcome; it never infers success.
        """
        submission = LearningSubmission.model_validate(submission).model_copy(deep=True)
        batch = submission.trajectory.batch
        assert batch is not None
        reference = submission.evidence
        trajectory = submission.trajectory
        if len(reference.event_ids) != len(trajectory.messages) or len(reference.context_event_ids) != len(trajectory.context_messages):
            raise ValueError("Managed event IDs must map one-to-one to messages and context")
        events = [
            SourceEvent(id=identity, message=message, source_pointer=f"/messages/{index}")
            for index, (identity, message) in enumerate(zip(reference.event_ids, trajectory.messages))
        ]
        events += [
            SourceEvent(id=identity, message=message, source_pointer=f"/context_messages/{index}")
            for index, (identity, message) in enumerate(zip(reference.context_event_ids, trajectory.context_messages))
        ]
        snapshot = SourceSnapshot(
            status="available",
            source_id=self.source_id,
            conversation_id=batch.conversation_id,
            revision=batch.revision,
            events=events,
            outcome=trajectory.outcome,
        )
        submission.trajectory.batch = batch.model_copy(update={"source": self.source_id})
        submission.evidence = reference.model_copy(
            update={"source_id": self.source_id, "source_ref": batch.batch_id, "content_digest": snapshot.content_digest}
        )

        observed, updates = self._prepare_correction(scope, batch.conversation_id, batch.batch_id, snapshot, client)

        def archive(conn):
            from psycopg import sql
            from altk_evolve.learning.models import LearningConflict
            from altk_evolve.learning.verification import _fingerprint

            conn.execute(
                sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.Identifier(client.backend._table_name(scope.namespace_id)))
            )
            from psycopg.rows import tuple_row

            old_factory = conn.row_factory
            conn.row_factory = tuple_row
            token = client.backend._transaction_connection.set(conn)
            try:
                current = {entity.id: _fingerprint(entity) for entity in self._records(scope, client)}
                if current != observed:
                    raise LearningConflict("Memories changed during source correction; retry")
                for entity, patch in updates:
                    client.backend._update_entity_metadata_impl(scope.namespace_id, entity.id, patch)
                    from altk_evolve.learning.verification import record_result_state

                    record_result_state(conn, scope, entity.id, patch["learning"])
            finally:
                client.backend._transaction_connection.reset(token)
                conn.row_factory = old_factory
            conn.execute(
                """INSERT INTO evolve_managed_history(scope_key,conversation_id,batch_id,revision,snapshot)
                VALUES (%s,%s,%s,%s,%s::jsonb) ON CONFLICT(scope_key,conversation_id,batch_id)
                DO UPDATE SET revision=excluded.revision,snapshot=excluded.snapshot,deleted=FALSE,updated_at=clock_timestamp()""",
                (scope.key, batch.conversation_id, batch.batch_id, batch.revision, snapshot.model_dump_json()),
            )

        result = self.learning._submit(scope, submission, client=client, on_accept=archive)
        # A correction changes the authoritative range and immediately revalidates
        # prior derived memories. Worker polling repeats this after crash recovery.
        self.evidence.revalidate_source(scope, self.source_id, batch.conversation_id, client=client)
        return result

    def _records(self, scope, client):
        records = client.backend.scan_entities(
            scope.namespace_id,
            filters={"metadata.owner_id": scope.subject_id, "metadata.application_id": scope.application_id},
            limit=10001,
        )
        if len(records) > 10000:
            raise ValueError("Managed source mutation exceeds the bounded memory set")
        result = []
        for entity in records:
            if "learning" not in entity.metadata:
                continue
            try:
                self.evidence._entity(scope, entity.id, client)
            except LearningNotFound:
                continue
            result.append(entity)
        return result

    def _prepare_correction(self, scope, conversation_id, batch_id, snapshot, client):
        from altk_evolve.learning.verification import _fingerprint
        from altk_evolve.hooks.manager import dispatch_memory_pre_metadata_patch

        records = self._records(scope, client)
        observed = {entity.id: _fingerprint(entity) for entity in records}
        updates = []
        for entity in records:
            supports = self.evidence._supports(entity)
            changed = False
            for index, support in enumerate(supports):
                ref = support.reference
                if (ref.source_id, ref.conversation_id, ref.source_ref) == (self.source_id, conversation_id, batch_id) and (
                    ref.source_revision != snapshot.revision or ref.content_digest != snapshot.content_digest
                ):
                    supports[index] = support.model_copy(
                        update={"state": "corrected", "spans": [], "checked_at": datetime.now(UTC).isoformat()}
                    )
                    changed = True
            if changed:
                learning = {
                    **entity.metadata["learning"],
                    "supports": [s.model_dump(mode="json") for s in supports],
                    "verification": "corrected",
                }
                if learning["verification"] == "verified" and entity.metadata["learning"]["verification"] != "verified":
                    learning["verification"] = "pending"
                if learning.get("consolidated_into"):
                    learning["verification"] = "withdrawn"
                patch = dispatch_memory_pre_metadata_patch(client.backend, scope.namespace_id, entity.id, {"learning": learning})
                updates.append((entity, patch))
        return observed, updates

    def fetch(self, scope, reference: EvidenceReference):
        if reference.source_id != self.source_id:
            raise LearningNotFound("Managed source not found")
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM evolve_managed_history WHERE scope_key=%s AND conversation_id=%s AND batch_id=%s",
                (scope.key, reference.conversation_id, reference.source_ref),
            ).fetchone()
        if row is None:
            # Missing scoped history is never proof that someone else's source was deleted.
            raise LearningNotFound("Managed source not found")
        if row["deleted"]:
            return SourceSnapshot(
                status="deleted", source_id=self.source_id, conversation_id=reference.conversation_id, revision=row["revision"]
            )
        return SourceSnapshot.model_validate(row["snapshot"])

    def assert_current(self, scope, reference, conn):
        from altk_evolve.learning.models import LearningConflict

        row = conn.execute(
            "SELECT snapshot,deleted FROM evolve_managed_history WHERE scope_key=%s AND conversation_id=%s AND batch_id=%s FOR SHARE",
            (scope.key, reference.conversation_id, reference.source_ref),
        ).fetchone()
        # Entity backend connections use tuple rows; store connections use dict rows.
        snapshot, deleted = (row["snapshot"], row["deleted"]) if isinstance(row, dict) else row if row else (None, True)
        if deleted or snapshot is None:
            raise LearningConflict("Managed source changed before publication")
        current = SourceSnapshot.model_validate(snapshot)
        if current.revision != reference.source_revision or current.content_digest != reference.content_digest:
            raise LearningConflict("Managed source changed before publication")

    def get(self, scope, conversation_id):
        with self.store.transaction() as conn:
            rows = conn.execute(
                "SELECT snapshot FROM evolve_managed_history WHERE scope_key=%s AND conversation_id=%s AND NOT deleted ORDER BY updated_at,batch_id",
                (scope.key, conversation_id),
            ).fetchall()
        if not rows:
            raise LearningNotFound("Managed conversation not found")
        return [SourceSnapshot.model_validate(row["snapshot"]) for row in rows]

    def list(self, scope, *, limit=50, offset=0):
        with self.store.transaction() as conn:
            rows = conn.execute(
                """SELECT conversation_id,count(*) AS batches,max(updated_at) AS updated_at FROM evolve_managed_history
                WHERE scope_key=%s AND NOT deleted GROUP BY conversation_id ORDER BY max(updated_at),conversation_id LIMIT %s OFFSET %s""",
                (scope.key, max(1, min(100, limit)), max(0, offset)),
            ).fetchall()
        return [
            {"conversation_id": row["conversation_id"], "batches": row["batches"], "updated_at": row["updated_at"].isoformat()}
            for row in rows
        ]

    def delete(self, scope, conversation_id, *, client):
        """Confirmed deletion and serving withdrawal share one entity transaction.

        Raw archive payload is physically cleared; minimal tombstones remain.
        Legal-hold/retention policy for derived memories remains separate.
        """
        from altk_evolve.hooks.manager import dispatch_memory_pre_metadata_patch
        from altk_evolve.learning.verification import _fingerprint
        from altk_evolve.learning.models import LearningConflict

        updates = []
        observed = {}
        for entity in self._records(scope, client):
            observed[entity.id] = _fingerprint(entity)
            supports = self.evidence._supports(entity)
            changed = False
            for index, support in enumerate(supports):
                if support.reference.source_id == self.source_id and support.reference.conversation_id == conversation_id:
                    supports[index] = support.model_copy(
                        update={"state": "deleted", "spans": [], "checked_at": datetime.now(UTC).isoformat()}
                    )
                    changed = True
            if changed:
                learning = {
                    **entity.metadata["learning"],
                    "supports": [s.model_dump(mode="json") for s in supports],
                    "verification": self.evidence._state(supports),
                }
                if learning["verification"] == "verified" and entity.metadata["learning"]["verification"] != "verified":
                    learning["verification"] = "pending"
                if learning.get("consolidated_into"):
                    learning["verification"] = "withdrawn"
                patch = dispatch_memory_pre_metadata_patch(client.backend, scope.namespace_id, entity.id, {"learning": learning})
                updates.append((entity, patch))
        with client.backend.transaction(scope.namespace_id):
            current = {entity.id: _fingerprint(entity) for entity in self._records(scope, client)}
            if current != observed:
                raise LearningConflict("Memories changed during history deletion; retry")
            for entity, patch in updates:
                if _fingerprint(self.evidence._entity(scope, entity.id, client)) != _fingerprint(entity):
                    raise LearningConflict("Memory changed during history deletion")
                client.backend._update_entity_metadata_impl(scope.namespace_id, entity.id, patch)
                from altk_evolve.learning.verification import record_result_state

                record_result_state(client.backend.conn, scope, entity.id, patch["learning"])
            result = client.backend.conn.execute(
                "UPDATE evolve_managed_history SET snapshot=NULL,deleted=TRUE,updated_at=clock_timestamp() WHERE scope_key=%s AND conversation_id=%s",
                (scope.key, conversation_id),
            )
            # Accepted raw input is a second retained copy; purge/fence it too.
            client.backend.conn.execute(
                """UPDATE evolve_learning_jobs SET payload=NULL,epoch=epoch+1,revision=revision+1,
                status=CASE WHEN status IN ('queued','running','retry_wait') THEN 'cancelled' ELSE status END,
                finished_at=COALESCE(finished_at,clock_timestamp()),worker_id=NULL,lease_until=NULL
                WHERE scope_key=%s AND batch->>'source'=%s AND batch->>'conversation_id'=%s""",
                (scope.key, self.source_id, conversation_id),
            )
        return {"conversation_id": conversation_id, "deleted_batches": result.rowcount}
