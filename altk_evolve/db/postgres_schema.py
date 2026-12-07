"""Serialize PostgreSQL catalog changes across independent Evolve processes."""

from contextlib import contextmanager


@contextmanager
def schema_initialization(connection):
    """Hold a database-local lock until the schema transaction commits.

    IF NOT EXISTS does not serialize PostgreSQL catalog inserts. Use a single
    transaction-scoped advisory lock for all core schema initialization, including
    autocommit connections. Exceptions roll back DDL and release the lock; no
    session lock can leak into a connection pool. Nested callers retain the lock
    until their outer transaction commits.
    """
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("evolve.schema.initialization.v1",))
        yield connection
