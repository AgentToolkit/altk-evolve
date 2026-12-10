"""PostgreSQL job receipts and bounded plaintext input snapshots.

Input is NOT application-encrypted. Deployments must explicitly provide database,
volume and backup protection; TTL purge does not erase historic backups or WAL.
"""

from altk_evolve.db.postgres_schema import schema_initialization

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Callable, Any, cast
import uuid

from altk_evolve.learning.models import LearningScope, LearningConflict, LearningNotFound, LostClaim, JobView, ResultStatus, canonical


@dataclass(frozen=True)
class Claim:
    job_id: str
    scope: LearningScope
    epoch: int
    worker_id: str
    payload: dict
    manifest: dict
    profile_id: str
    profile_revision: int


class PostgresLearningStore:
    def __init__(self, connect: Callable[[], Any]):
        self.connect = connect
        with self.transaction() as conn, schema_initialization(conn):
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('evolve.learning.schema.v1'))")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_learning_jobs (
                job_id TEXT PRIMARY KEY, scope_key TEXT NOT NULL, scope_json JSONB NOT NULL,
                submission_id TEXT NOT NULL, input_digest TEXT NOT NULL,
                manifest JSONB NOT NULL, profile_id TEXT NOT NULL, profile_revision INTEGER NOT NULL,
                batch JSONB NOT NULL, evidence JSONB NOT NULL, payload JSONB,
                status TEXT NOT NULL DEFAULT 'queued', revision BIGINT NOT NULL DEFAULT 1,
                attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
                epoch BIGINT NOT NULL DEFAULT 0, worker_id TEXT, lease_until TIMESTAMPTZ,
                next_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                accepted_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), input_expires_at TIMESTAMPTZ NOT NULL,
                finished_at TIMESTAMPTZ, error_code TEXT, progress JSONB NOT NULL DEFAULT '{}',
                UNIQUE(scope_key, submission_id))""")
            conn.execute("ALTER TABLE evolve_learning_jobs ADD COLUMN IF NOT EXISTS evidence_results JSONB NOT NULL DEFAULT '{}'")
            conn.execute("CREATE INDEX IF NOT EXISTS evolve_learning_ready ON evolve_learning_jobs(status,next_at)")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_learning_contributions (
                scope_key TEXT NOT NULL, contribution_key TEXT NOT NULL, digest TEXT NOT NULL,
                job_id TEXT NOT NULL REFERENCES evolve_learning_jobs(job_id), PRIMARY KEY(scope_key,contribution_key))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_learning_deliveries (
                scope_key TEXT NOT NULL, submission_id TEXT NOT NULL, digest TEXT NOT NULL,
                job_id TEXT NOT NULL REFERENCES evolve_learning_jobs(job_id), PRIMARY KEY(scope_key,submission_id))""")
            if conn.execute("""SELECT 1 FROM evolve_learning_jobs j
                LEFT JOIN evolve_learning_deliveries d ON d.scope_key=j.scope_key AND d.submission_id=j.submission_id AND d.job_id=j.job_id
                LEFT JOIN evolve_learning_contributions c ON c.scope_key=j.scope_key AND c.job_id=j.job_id
                WHERE d.job_id IS NULL OR c.job_id IS NULL LIMIT 1""").fetchone():
                raise LearningConflict("Existing learning jobs require an explicit contribution-identity migration")

    @contextmanager
    def transaction(self):
        from psycopg.rows import dict_row

        with self.connect() as conn:
            conn.row_factory = dict_row
            with conn.transaction():
                yield conn

    @staticmethod
    def view(row: dict, *, deduplicated=False) -> JobView:
        progress = row["progress"]
        references = [ref for refs in progress.values() for ref in refs]
        states = {ref["entity_id"]: row.get("evidence_results", {}).get(ref["entity_id"], "pending") for ref in references}
        categories = {
            "verified" if state == "verified" else "pending_evidence" if state == "pending" else "withdrawn" for state in states.values()
        }
        result_status = (
            next(iter(categories))
            if len(categories) == 1
            else "mixed"
            if categories
            else "empty"
            if row["status"] == "succeeded"
            else "pending_evidence"
        )
        return JobView(
            job_id=row["job_id"],
            status=row["status"],
            accepted_at=row["accepted_at"],
            profile_id=row["profile_id"],
            profile_revision=row["profile_revision"],
            batch=row["batch"],
            evidence=row["evidence"],
            input_expires_at=row["input_expires_at"],
            deduplicated=deduplicated,
            revision=row["revision"],
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            completed_processors=sorted(progress),
            result_refs=references,
            result_states=states,
            result_status=cast(ResultStatus, result_status),
            error_code=row["error_code"],
            finished_at=row["finished_at"],
        )

    @staticmethod
    def _lock_identities(conn, scope, submission_id, contribution_key):
        # Resolution happens outside this short transaction. Acceptance locks
        # both identities in a stable order before checking either binding.
        for key in sorted(("delivery:" + scope.key + ":" + submission_id, "contribution:" + scope.key + ":" + contribution_key)):
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))

    def _duplicate(self, conn, scope, submission_id, digest, contribution_key, contribution_digest):
        self._lock_identities(conn, scope, submission_id, contribution_key)
        delivery = conn.execute(
            "SELECT digest,job_id FROM evolve_learning_deliveries WHERE scope_key=%s AND submission_id=%s", (scope.key, submission_id)
        ).fetchone()
        if delivery is not None:
            if delivery["digest"] != digest:
                raise LearningConflict("Submission identity already has different input")
            row = conn.execute("SELECT * FROM evolve_learning_jobs WHERE job_id=%s", (delivery["job_id"],)).fetchone()
            return self.view(row, deduplicated=True)
        contribution = conn.execute(
            "SELECT digest,job_id FROM evolve_learning_contributions WHERE scope_key=%s AND contribution_key=%s",
            (scope.key, contribution_key),
        ).fetchone()
        if contribution is None:
            return None
        if contribution["digest"] != contribution_digest:
            raise LearningConflict("Contribution revision already has different input; use a new source revision")
        # Remember every delivery, even when it aliases an existing receipt, so
        # that its identity cannot later be reused with changed content.
        conn.execute(
            "INSERT INTO evolve_learning_deliveries(scope_key,submission_id,digest,job_id) VALUES (%s,%s,%s,%s)",
            (scope.key, submission_id, digest, contribution["job_id"]),
        )
        row = conn.execute("SELECT * FROM evolve_learning_jobs WHERE job_id=%s", (contribution["job_id"],)).fetchone()
        return self.view(row, deduplicated=True)

    def duplicate(self, scope, submission_id, digest, contribution_key, contribution_digest):
        with self.transaction() as conn:
            return self._duplicate(conn, scope, submission_id, digest, contribution_key, contribution_digest)

    def accept(
        self,
        scope,
        submission,
        digest,
        contribution_key,
        contribution_digest,
        manifest,
        profile_revision,
        *,
        ttl_seconds,
        max_attempts,
        on_accept=None,
        admission=None,
    ):
        with self.transaction() as conn:
            existing = self._duplicate(conn, scope, submission.submission_id, digest, contribution_key, contribution_digest)
            if existing is not None:
                return existing
            enabled = admission(conn) if admission else True
            row = conn.execute(
                """INSERT INTO evolve_learning_jobs
                (job_id,scope_key,scope_json,submission_id,input_digest,manifest,profile_id,profile_revision,batch,evidence,payload,input_expires_at,max_attempts)
                VALUES (%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,clock_timestamp()+(%s * interval '1 second'),%s)
                RETURNING *""",
                (
                    str(uuid.uuid4()),
                    scope.key,
                    canonical(asdict(scope)),
                    submission.submission_id,
                    digest,
                    canonical(manifest),
                    submission.processing_profile.id,
                    profile_revision,
                    submission.trajectory.batch.model_dump_json(),
                    submission.evidence.model_dump_json(),
                    submission.model_dump_json(),
                    ttl_seconds,
                    max_attempts,
                ),
            ).fetchone()
            conn.execute(
                "INSERT INTO evolve_learning_contributions(scope_key,contribution_key,digest,job_id) VALUES (%s,%s,%s,%s)",
                (scope.key, contribution_key, contribution_digest, row["job_id"]),
            )
            conn.execute(
                "INSERT INTO evolve_learning_deliveries(scope_key,submission_id,digest,job_id) VALUES (%s,%s,%s,%s)",
                (scope.key, submission.submission_id, digest, row["job_id"]),
            )
            if on_accept is not None:
                on_accept(conn)
            if not enabled:
                row = conn.execute(
                    """UPDATE evolve_learning_jobs SET status='cancelled',
                    error_code='memory_disabled',payload=NULL,finished_at=clock_timestamp(),revision=revision+1
                    WHERE job_id=%s RETURNING *""",
                    (row["job_id"],),
                ).fetchone()
            return self.view(row)

    def get(self, scope, job_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM evolve_learning_jobs WHERE scope_key=%s AND job_id=%s", (scope.key, job_id)).fetchone()
        if row is None:
            raise LearningNotFound("Learning job not found")
        return self.view(row)

    def list(self, scope, *, limit=50, offset=0):
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM evolve_learning_jobs WHERE scope_key=%s ORDER BY accepted_at,job_id LIMIT %s OFFSET %s",
                (scope.key, max(1, min(100, limit)), max(0, offset)),
            ).fetchall()
        return [self.view(row) for row in rows]

    def purge_expired(self):
        with self.transaction() as conn:
            result = conn.execute("""UPDATE evolve_learning_jobs SET payload=NULL, epoch=epoch+1, revision=revision+1,
                status=CASE WHEN status IN ('queued','running','retry_wait') THEN 'expired' ELSE status END,
                error_code=CASE WHEN status IN ('queued','running','retry_wait') THEN 'input_expired' ELSE error_code END,
                finished_at=COALESCE(finished_at,clock_timestamp()),worker_id=NULL,lease_until=NULL
                WHERE input_expires_at <= clock_timestamp() AND payload IS NOT NULL""")
            return result.rowcount

    def claim(self, worker_id, *, lease_seconds):
        self.purge_expired()
        with self.transaction() as conn:
            # Expired attempts at their budget cannot remain running forever.
            conn.execute("""UPDATE evolve_learning_jobs SET status='failed',error_code='attempts_exhausted',
                finished_at=clock_timestamp(),epoch=epoch+1,revision=revision+1,worker_id=NULL,lease_until=NULL
                WHERE status='running' AND lease_until <= clock_timestamp() AND attempts >= max_attempts""")
            row = conn.execute("""SELECT * FROM evolve_learning_jobs
                WHERE payload IS NOT NULL AND input_expires_at > clock_timestamp() AND attempts < max_attempts
                AND ((status IN ('queued','retry_wait') AND next_at <= clock_timestamp())
                  OR (status='running' AND lease_until <= clock_timestamp()))
                ORDER BY accepted_at,job_id FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
            if row is None:
                return None
            row = conn.execute(
                """UPDATE evolve_learning_jobs SET status='running',worker_id=%s,epoch=epoch+1,
                attempts=attempts+1,revision=revision+1,lease_until=clock_timestamp()+(%s * interval '1 second'),error_code=NULL
                WHERE job_id=%s RETURNING *""",
                (worker_id, lease_seconds, row["job_id"]),
            ).fetchone()
            return Claim(
                row["job_id"],
                LearningScope(**row["scope_json"]),
                row["epoch"],
                worker_id,
                row["payload"],
                row["manifest"],
                row["profile_id"],
                row["profile_revision"],
            )

    def renew(self, claim, *, lease_seconds):
        with self.transaction() as conn:
            cursor = conn.execute(
                """UPDATE evolve_learning_jobs SET lease_until=clock_timestamp()+(%s * interval '1 second')
                WHERE job_id=%s AND epoch=%s AND worker_id=%s AND status='running'
                AND lease_until > clock_timestamp() AND input_expires_at > clock_timestamp()""",
                (lease_seconds, claim.job_id, claim.epoch, claim.worker_id),
            )
            return cursor.rowcount == 1

    @staticmethod
    def assert_claim(conn, claim):
        # Caller MUST supply the entity transaction's own connection. Do not open
        # a second connection between this locked check and publishing outputs.
        row = conn.execute(
            "SELECT epoch,worker_id,status,lease_until,input_expires_at,scope_key FROM evolve_learning_jobs WHERE job_id=%s FOR UPDATE",
            (claim.job_id,),
        ).fetchone()
        values = tuple(row.values()) if isinstance(row, dict) else tuple(row or ())
        if len(values) != 6 or values[:3] != (claim.epoch, claim.worker_id, "running") or values[5] != claim.scope.key:
            raise LostClaim("Learning claim is no longer current")
        # Read DB time after acquiring the row lock, not before a potential wait.
        clock = conn.execute("SELECT clock_timestamp() AS now").fetchone()
        now = clock["now"] if isinstance(clock, dict) else clock[0]
        if values[3] is None or values[3] <= now or values[4] <= now:
            raise LostClaim("Learning claim or input expired")

    def fail(self, claim, *, retryable, error_code, backoff_seconds):
        with self.transaction() as conn:
            conn.execute(
                """UPDATE evolve_learning_jobs SET
                status=CASE WHEN %s AND attempts < max_attempts AND input_expires_at > clock_timestamp() THEN 'retry_wait' ELSE 'failed' END,
                next_at=clock_timestamp()+(%s * interval '1 second'),error_code=%s,revision=revision+1,
                finished_at=CASE WHEN %s AND attempts < max_attempts AND input_expires_at > clock_timestamp() THEN NULL ELSE clock_timestamp() END,
                worker_id=NULL,lease_until=NULL
                WHERE job_id=%s AND epoch=%s AND worker_id=%s AND status='running' AND lease_until>clock_timestamp()""",
                (retryable, backoff_seconds, error_code, retryable, claim.job_id, claim.epoch, claim.worker_id),
            )

    def cancel(self, scope, job_id, expected_revision):
        with self.transaction() as conn:
            row = self._owned_locked(conn, scope, job_id, expected_revision)
            if row["status"] in ("succeeded", "failed", "cancelled", "expired"):
                return self.view(row)
            row = conn.execute(
                """UPDATE evolve_learning_jobs SET status='cancelled',epoch=epoch+1,revision=revision+1,
                finished_at=clock_timestamp(),worker_id=NULL,lease_until=NULL WHERE job_id=%s RETURNING *""",
                (job_id,),
            ).fetchone()
            return self.view(row)

    def retry(self, scope, job_id, expected_revision, *, additional_attempts):
        self.purge_expired()
        with self.transaction() as conn:
            row = self._owned_locked(conn, scope, job_id, expected_revision)
            if row["status"] not in ("failed", "cancelled") or row["payload"] is None:
                raise LearningConflict("Job cannot be retried with its retained input")
            row = conn.execute(
                """UPDATE evolve_learning_jobs SET status='queued',revision=revision+1,epoch=epoch+1,
                max_attempts=attempts+%s,next_at=clock_timestamp(),error_code=NULL,finished_at=NULL
                WHERE job_id=%s RETURNING *""",
                (additional_attempts, job_id),
            ).fetchone()
            return self.view(row)

    @staticmethod
    def _owned_locked(conn, scope, job_id, expected_revision):
        row = conn.execute("SELECT * FROM evolve_learning_jobs WHERE scope_key=%s AND job_id=%s FOR UPDATE", (scope.key, job_id)).fetchone()
        if row is None:
            raise LearningNotFound("Learning job not found")
        if row["revision"] != expected_revision:
            raise LearningConflict("Job revision changed")
        return row
