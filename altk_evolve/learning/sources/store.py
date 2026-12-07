"""Shared PostgreSQL discovery leases and accepted event checkpoints.

No source message bodies are retained here. Queue acceptance is idempotent and
precedes the fenced checkpoint transaction, allowing replay after worker death.
"""

from contextlib import contextmanager
from dataclasses import dataclass

from altk_evolve.db.postgres_schema import schema_initialization
from altk_evolve.learning.models import LearningConflict, LostClaim, canonical


@dataclass(frozen=True)
class SourceClaim:
    source_id: str
    worker: str
    epoch: int


class PostgresSourceStore:
    def __init__(self, connect):
        self.connect = connect
        with self.transaction() as conn, schema_initialization(conn):
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('evolve.sources.v1'))")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_sources (
                source_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                worker TEXT, epoch BIGINT NOT NULL DEFAULT 0, lease_until TIMESTAMPTZ,
                cursor JSONB NOT NULL DEFAULT '{}', error_code TEXT,
                checked_at TIMESTAMPTZ, next_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_events (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id),scope_key TEXT NOT NULL,
                conversation_id TEXT NOT NULL,event_id TEXT NOT NULL,digest TEXT NOT NULL,
                job_id TEXT NOT NULL,PRIMARY KEY(source_id,scope_key,conversation_id,event_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_watches (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id), observation_id TEXT NOT NULL,
                checked_at TIMESTAMPTZ NOT NULL DEFAULT 'epoch',
                PRIMARY KEY(source_id,observation_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_deletions (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id),scope_key TEXT NOT NULL,
                observation_id TEXT NOT NULL,conversation_id TEXT NOT NULL,receipt_id TEXT NOT NULL,
                PRIMARY KEY(source_id,scope_key,observation_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_outcomes (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id),observation_id TEXT NOT NULL,
                score_name TEXT NOT NULL,value BOOLEAN NOT NULL,
                PRIMARY KEY(source_id,observation_id,score_name))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_delete_operations (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id), scope_key TEXT NOT NULL,
                operation_id TEXT NOT NULL, scope_json JSONB NOT NULL, reference_json JSONB NOT NULL,
                trace_id TEXT NOT NULL, roots JSONB NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                PRIMARY KEY(source_id,scope_key,operation_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_roots (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id),scope_key TEXT NOT NULL,
                observation_id TEXT NOT NULL,version TEXT NOT NULL,digest TEXT NOT NULL,
                PRIMARY KEY(source_id,scope_key,observation_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_ranges (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id),scope_key TEXT NOT NULL,
                observation_id TEXT NOT NULL,range_key TEXT NOT NULL,event_ids JSONB NOT NULL,digest TEXT,
                PRIMARY KEY(source_id,scope_key,observation_id,range_key))""")
            conn.execute("ALTER TABLE evolve_source_roots ADD COLUMN IF NOT EXISTS conversation_id TEXT")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_source_corrections (
                source_id TEXT NOT NULL REFERENCES evolve_sources(source_id),scope_key TEXT NOT NULL,
                observation_id TEXT NOT NULL,digest TEXT NOT NULL,PRIMARY KEY(source_id,scope_key,observation_id,digest))""")

    @staticmethod
    def range_key(reference):
        import hashlib

        return hashlib.sha256(canonical(sorted(reference.event_ids + reference.context_event_ids)).encode()).hexdigest()

    @staticmethod
    def _root_state(conn, identity):
        row = conn.execute(
            "SELECT version,digest FROM evolve_source_roots WHERE source_id=%s AND scope_key=%s AND observation_id=%s", identity
        ).fetchone()
        return row if row is None or isinstance(row, dict) else dict(zip(("version", "digest"), row))

    def plan_observation(self, source_id, scope, observation, events, outcome):
        from altk_evolve.learning.evidence import snapshot_digest

        identity = (source_id, scope.key, observation["id"])
        with self.transaction() as conn:
            expected = self._root_state(conn, identity)
            invalidated = {
                r["digest"]
                for r in conn.execute(
                    "SELECT digest FROM evolve_source_corrections WHERE source_id=%s AND scope_key=%s AND observation_id=%s", identity
                ).fetchall()
            }
            for row in conn.execute(
                "SELECT event_ids,digest FROM evolve_source_ranges WHERE source_id=%s AND scope_key=%s AND observation_id=%s", identity
            ).fetchall():
                ids = set(row["event_ids"])
                selected = [e for e in events if e.id in ids]
                current = snapshot_digest(selected, outcome) if {e.id for e in selected} == ids else None
                if row["digest"] is not None and current != row["digest"]:
                    invalidated.add(row["digest"])
            return {"expected": expected, "invalidated_digests": sorted(invalidated)}

    def acknowledge_corrections(self, conn, source_id, scope, observation_id, expected, handled):
        identity = (source_id, scope.key, observation_id)
        conn.execute("SELECT 1 FROM evolve_sources WHERE source_id=%s FOR UPDATE", (source_id,))
        if self._root_state(conn, identity) != expected:
            raise LearningConflict("Source changed during correction withdrawal; retry")
        for digest in handled:
            conn.execute(
                "DELETE FROM evolve_source_corrections WHERE source_id=%s AND scope_key=%s AND observation_id=%s AND digest=%s",
                (*identity, digest),
            )

    def pending_corrections(self, source_id):
        with self.transaction() as conn:
            return conn.execute(
                """SELECT r.scope_key,r.observation_id,r.conversation_id,r.version,r.digest,
                array_agg(c.digest) AS invalidated_digests FROM evolve_source_roots r
                JOIN evolve_source_corrections c USING(source_id,scope_key,observation_id)
                WHERE r.source_id=%s GROUP BY r.scope_key,r.observation_id,r.conversation_id,r.version,r.digest
                ORDER BY r.observation_id LIMIT 100""",
                (source_id,),
            ).fetchall()

    def observe_root(self, source_id, scope, observation, events, outcome, reference=None, *, conn=None, plan=None):
        """SQL-only with caller conn; source fence and serving correction can commit together."""
        from contextlib import nullcontext
        from altk_evolve.learning.evidence import snapshot_digest

        version = str(observation.get("updatedAt") or observation.get("createdAt") or "")
        digest = snapshot_digest(events, outcome)
        identity = (source_id, scope.key, observation["id"])
        with nullcontext(conn) if conn is not None else self.transaction() as active:
            active.execute("SELECT 1 FROM evolve_sources WHERE source_id=%s FOR UPDATE", (source_id,))
            if active.execute(
                "SELECT 1 FROM evolve_source_deletions WHERE source_id=%s AND scope_key=%s AND observation_id=%s", identity
            ).fetchone():
                if plan is not None:
                    raise LearningConflict("Source deleted during correction withdrawal")
                return False
            old = self._root_state(active, identity)
            if plan is not None and old != plan["expected"]:
                raise LearningConflict("Source changed during correction withdrawal; retry")
            if old and (old["version"] > version or (reference is not None and old["version"] == version and old["digest"] != digest)):
                if plan is not None:
                    raise LearningConflict("Source correction plan is stale")
                return False
            active.execute(
                """INSERT INTO evolve_source_roots
                (source_id,scope_key,observation_id,version,digest,conversation_id) VALUES(%s,%s,%s,%s,%s,%s)
                ON CONFLICT(source_id,scope_key,observation_id) DO UPDATE SET version=excluded.version,
                digest=excluded.digest,conversation_id=excluded.conversation_id""",
                (*identity, version, digest, observation.get("sessionId")),
            )
            rows = active.execute(
                "SELECT range_key,event_ids,digest FROM evolve_source_ranges WHERE source_id=%s AND scope_key=%s AND observation_id=%s",
                identity,
            ).fetchall()
            for raw in rows:
                row = raw if isinstance(raw, dict) else dict(zip(("range_key", "event_ids", "digest"), raw))
                ids = set(row["event_ids"])
                selected = [e for e in events if e.id in ids]
                current = snapshot_digest(selected, outcome) if {e.id for e in selected} == ids else None
                if row["digest"] is not None and current != row["digest"]:
                    active.execute(
                        "INSERT INTO evolve_source_corrections VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING", (*identity, row["digest"])
                    )
                active.execute(
                    "UPDATE evolve_source_ranges SET digest=%s WHERE source_id=%s AND scope_key=%s AND observation_id=%s AND range_key=%s",
                    (current, *identity, row["range_key"]),
                )
            if reference is not None:
                ids = set(reference.event_ids + reference.context_event_ids)
                selected = [e for e in events if e.id in ids]
                current = snapshot_digest(selected, outcome) if {e.id for e in selected} == ids else None
                active.execute(
                    """INSERT INTO evolve_source_ranges VALUES(%s,%s,%s,%s,%s::jsonb,%s)
                    ON CONFLICT(source_id,scope_key,observation_id,range_key) DO UPDATE SET digest=excluded.digest""",
                    (*identity, self.range_key(reference), canonical(sorted(ids)), current),
                )
            if plan is not None:
                self.acknowledge_corrections(
                    active, source_id, scope, observation["id"], {"version": version, "digest": digest}, plan["invalidated_digests"]
                )
            return True

    def deletion_operation(self, source_id, scope, operation_id):
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT * FROM evolve_source_delete_operations WHERE source_id=%s
                AND scope_key=%s AND operation_id=%s""",
                (source_id, scope.key, operation_id),
            ).fetchone()
            return row

    def prepare_deletion(self, source_id, scope, reference, operation_id, trace_id, roots):
        from dataclasses import asdict

        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO evolve_source_delete_operations
                (source_id,scope_key,operation_id,scope_json,reference_json,trace_id,roots)
                VALUES(%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                (
                    source_id,
                    scope.key,
                    operation_id,
                    canonical(asdict(scope)),
                    canonical(reference.model_dump(mode="json")),
                    trace_id,
                    canonical(roots),
                ),
            )
        existing = self.deletion_operation(source_id, scope, operation_id)
        if existing["reference_json"] != reference.model_dump(mode="json"):
            raise LearningConflict("Deletion operation identity already used for another reference")
        return existing

    def confirm_deletion(self, operation):
        with self.transaction() as conn:
            conn.execute("SELECT 1 FROM evolve_sources WHERE source_id=%s FOR UPDATE", (operation["source_id"],))
            for root in operation["roots"]:
                conn.execute(
                    "DELETE FROM evolve_source_corrections WHERE source_id=%s AND scope_key=%s AND observation_id=%s",
                    (operation["source_id"], operation["scope_key"], root["id"]),
                )
                conn.execute(
                    """INSERT INTO evolve_source_deletions VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT(source_id,scope_key,observation_id) DO UPDATE SET receipt_id=excluded.receipt_id""",
                    (operation["source_id"], operation["scope_key"], root["id"], root["sessionId"], operation["operation_id"]),
                )
            conn.execute(
                """UPDATE evolve_source_delete_operations SET status='confirmed'
                WHERE source_id=%s AND scope_key=%s AND operation_id=%s""",
                (operation["source_id"], operation["scope_key"], operation["operation_id"]),
            )

    def pending_deletions(self, source_id, limit=10):
        with self.transaction() as conn:
            return conn.execute(
                "SELECT * FROM evolve_source_delete_operations WHERE source_id=%s AND status='pending' ORDER BY operation_id LIMIT %s",
                (source_id, limit),
            ).fetchall()

    def observe_outcome(self, source_id, observation_id, score_name, value):
        """Missing a previously read score is unavailability, not a correction."""
        from .langfuse import SourceUnavailable

        with self.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (source_id + ":" + observation_id + ":" + score_name,))
            row = conn.execute(
                "SELECT value FROM evolve_source_outcomes WHERE source_id=%s AND observation_id=%s AND score_name=%s",
                (source_id, observation_id, score_name),
            ).fetchone()
            if value is None:
                if row is not None:
                    raise SourceUnavailable("previous_outcome_unavailable")
                return
            conn.execute(
                """INSERT INTO evolve_source_outcomes VALUES(%s,%s,%s,%s)
                ON CONFLICT(source_id,observation_id,score_name) DO UPDATE SET value=excluded.value""",
                (source_id, observation_id, score_name, value),
            )

    def write_deletion(self, conn, source_id, scope, observation_id, conversation_id, receipt_id):
        """Caller holds namespace transaction; acquire source fence second."""
        if not receipt_id.strip() or len(receipt_id) > 256:
            raise ValueError("Authoritative deletion receipt ID is required")
        conn.execute("SELECT 1 FROM evolve_sources WHERE source_id=%s FOR UPDATE", (source_id,))
        conn.execute(
            "DELETE FROM evolve_source_corrections WHERE source_id=%s AND scope_key=%s AND observation_id=%s",
            (source_id, scope.key, observation_id),
        )
        conn.execute(
            """INSERT INTO evolve_source_deletions VALUES(%s,%s,%s,%s,%s)
            ON CONFLICT(source_id,scope_key,observation_id) DO UPDATE SET
            conversation_id=excluded.conversation_id,receipt_id=excluded.receipt_id""",
            (source_id, scope.key, observation_id, conversation_id, receipt_id),
        )

    def record_deletion(self, source_id, scope, observation_id, conversation_id, receipt_id):
        """ADMIN ONLY: authenticated source receipt, never discovery absence.

        Serving hosts should use write_deletion inside EvidenceService's namespace
        transaction to also withdraw memories and purge/fence matching jobs.
        """
        with self.transaction() as conn:
            self.write_deletion(conn, source_id, scope, observation_id, conversation_id, receipt_id)

    def deletion(self, source_id, scope, observation_id, conversation_id):
        with self.transaction() as conn:
            row = conn.execute(
                """SELECT receipt_id FROM evolve_source_deletions WHERE source_id=%s
                AND scope_key=%s AND observation_id=%s AND conversation_id=%s""",
                (source_id, scope.key, observation_id, conversation_id),
            ).fetchone()
            return row["receipt_id"] if row else None

    @contextmanager
    def transaction(self):
        from psycopg.rows import dict_row

        with self.connect() as conn:
            conn.row_factory = dict_row
            with conn.transaction():
                yield conn

    def register(self, source_id, fingerprint):
        with self.transaction() as conn:
            conn.execute("INSERT INTO evolve_sources(source_id,fingerprint) VALUES(%s,%s) ON CONFLICT DO NOTHING", (source_id, fingerprint))
            row = conn.execute("SELECT fingerprint FROM evolve_sources WHERE source_id=%s", (source_id,)).fetchone()
            if row["fingerprint"] != fingerprint:
                raise LearningConflict("Source configuration changed; explicit source migration required")

    def claim(self, source_id, worker, seconds):
        with self.transaction() as conn:
            row = conn.execute(
                """UPDATE evolve_sources SET worker=%s,epoch=epoch+1,
                lease_until=clock_timestamp()+(%s * interval '1 second')
                WHERE source_id=%s AND (lease_until IS NULL OR lease_until<clock_timestamp())
                AND next_at<=clock_timestamp() RETURNING epoch""",
                (worker, seconds, source_id),
            ).fetchone()
            return SourceClaim(source_id, worker, row["epoch"]) if row else None

    def _fence(self, conn, claim):
        row = conn.execute(
            """SELECT 1 FROM evolve_sources WHERE source_id=%s AND worker=%s AND epoch=%s
             AND lease_until>clock_timestamp() FOR UPDATE""",
            (claim.source_id, claim.worker, claim.epoch),
        ).fetchone()
        if not row:
            raise LostClaim("Source lease lost")

    def renew(self, claim, seconds):
        with self.transaction() as conn:
            self._fence(conn, claim)
            conn.execute(
                "UPDATE evolve_sources SET lease_until=clock_timestamp()+(%s * interval '1 second') WHERE source_id=%s",
                (seconds, claim.source_id),
            )

    def state(self, source_id):
        with self.transaction() as conn:
            return conn.execute(
                "SELECT cursor,error_code,checked_at,next_at FROM evolve_sources WHERE source_id=%s", (source_id,)
            ).fetchone()

    def hashes(self, source_id, scope, conversation_id):
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT event_id,digest FROM evolve_source_events WHERE source_id=%s AND scope_key=%s AND conversation_id=%s",
                (source_id, scope.key, conversation_id),
            ).fetchall()
            return {r["event_id"]: r["digest"] for r in rows}

    def accepted(self, claim, scope, conversation_id, hashes, job_id):
        with self.transaction() as conn:
            self._fence(conn, claim)
            for event_id, digest in hashes.items():
                conn.execute(
                    """INSERT INTO evolve_source_events VALUES(%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(source_id,scope_key,conversation_id,event_id)
                    DO UPDATE SET digest=excluded.digest,job_id=excluded.job_id""",
                    (claim.source_id, scope.key, conversation_id, event_id, digest, job_id),
                )

    def watch(self, claim, observation_id):
        with self.transaction() as conn:
            self._fence(conn, claim)
            conn.execute(
                """INSERT INTO evolve_source_watches VALUES(%s,%s,clock_timestamp())
                ON CONFLICT(source_id,observation_id) DO UPDATE SET checked_at=excluded.checked_at""",
                (claim.source_id, observation_id),
            )

    def watches(self, source_id, limit=100):
        with self.transaction() as conn:
            return [
                r["observation_id"]
                for r in conn.execute(
                    "SELECT observation_id FROM evolve_source_watches WHERE source_id=%s ORDER BY checked_at,observation_id LIMIT %s",
                    (source_id, limit),
                ).fetchall()
            ]

    def checkpoint(self, claim, cursor):
        with self.transaction() as conn:
            self._fence(conn, claim)
            conn.execute("UPDATE evolve_sources SET cursor=%s::jsonb WHERE source_id=%s", (canonical(cursor), claim.source_id))

    def release(self, claim, error_code=None, delay_seconds=1):
        with self.transaction() as conn:
            self._fence(conn, claim)
            conn.execute(
                """UPDATE evolve_sources SET worker=NULL,lease_until=NULL,checked_at=clock_timestamp(),
                error_code=%s,next_at=clock_timestamp()+(%s * interval '1 second') WHERE source_id=%s""",
                (error_code, max(60, delay_seconds) if error_code else delay_seconds, claim.source_id),
            )
