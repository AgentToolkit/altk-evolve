"""Durable application and personal memory preferences for PostgreSQL hosts.

Identity and permission checks belong to the authenticated host. This service
accepts only its trusted namespace/application/subject, never token claims from
an untrusted request body. Disabling preserves data; it does not delete memory.
"""


class MemoryDisabled(ValueError):
    pass


class PreferenceConflict(ValueError):
    pass


class MemoryPreferences:
    def __init__(self, conn, *, initialize=True):
        self.conn = conn
        if initialize:
            conn.execute("""CREATE TABLE IF NOT EXISTS evolve_memory_preferences (
                namespace_id TEXT NOT NULL, application_id TEXT NOT NULL,
                subject_id TEXT NOT NULL, enabled BOOLEAN NOT NULL,
                revision BIGINT NOT NULL, updated_by TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                PRIMARY KEY(namespace_id,application_id,subject_id))""")

    def lock(self, namespace, application):
        # The same lock is used by updates and learning commit guards.
        self.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("memory-preferences:" + repr((namespace, application)),))

    def get(self, namespace, application, subject):
        rows = self.conn.execute(
            """SELECT subject_id,enabled,revision FROM evolve_memory_preferences
            WHERE namespace_id=%s AND application_id=%s AND subject_id=ANY(%s)""",
            (namespace, application, ["", subject]),
        ).fetchall()
        values = {
            (row["subject_id"] if isinstance(row, dict) else row[0]): (
                (row["enabled"], row["revision"]) if isinstance(row, dict) else (row[1], row[2])
            )
            for row in rows
        }
        instance, ir = values.get("", (True, 0))
        user, ur = values.get(subject, (True, 0))
        return dict(
            instance_enabled=instance, user_enabled=user, effective_enabled=instance and user, instance_revision=ir, user_revision=ur
        )

    def put(self, namespace, application, subject, *, enabled, expected_revision, actor, instance=False):
        with self.conn.transaction():
            self.lock(namespace, application)
            current = self.get(namespace, application, subject)
            revision = current["instance_revision" if instance else "user_revision"]
            if revision != expected_revision:
                raise PreferenceConflict("Preference revision conflict")
            self.conn.execute(
                """INSERT INTO evolve_memory_preferences
                (namespace_id,application_id,subject_id,enabled,revision,updated_by)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT(namespace_id,application_id,subject_id) DO UPDATE
                SET enabled=EXCLUDED.enabled,revision=EXCLUDED.revision,
                    updated_by=EXCLUDED.updated_by,updated_at=clock_timestamp()""",
                (namespace, application, "" if instance else subject, enabled, revision + 1, actor),
            )
            return self.get(namespace, application, subject)

    def require_enabled(self, scope, *, lock=False):
        if lock:
            self.lock(scope.namespace_id, scope.application_id)
        if not self.get(scope.namespace_id, scope.application_id, scope.subject_id)["effective_enabled"]:
            raise MemoryDisabled("Memory is disabled")
