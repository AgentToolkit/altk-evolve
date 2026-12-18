"""Independent processes initialize the same fresh PostgreSQL catalogs."""

import multiprocessing
import os
import uuid
from contextvars import ContextVar

import pytest

pytestmark = pytest.mark.e2e


def _initialize(dsn, barrier, outcomes):
    import psycopg
    from altk_evolve.backend.postgres import PostgresEntityBackend
    from altk_evolve.learning.store import PostgresLearningStore
    from altk_evolve.learning.evidence import SourceRegistry
    from altk_evolve.learning.verification import EvidenceService
    from altk_evolve.learning.history import ManagedHistoryService
    from altk_evolve.learning.sources.store import PostgresSourceStore
    from altk_evolve.processing.repository import PostgresProfileRepository

    try:
        barrier.wait(timeout=60)
        # Exercise the exact production DDL path without downloading embeddings.
        with psycopg.connect(dsn, autocommit=True) as conn:
            backend = object.__new__(PostgresEntityBackend)
            backend._transaction_connection = ContextVar("test_transaction", default=None)
            backend.conn = conn
            backend._ensure_pgvector_extension()
        PostgresProfileRepository(lambda: psycopg.connect(dsn))
        store = PostgresLearningStore(lambda: psycopg.connect(dsn))
        evidence = EvidenceService(store, SourceRegistry(), None)
        ManagedHistoryService(store, None, evidence)
        PostgresSourceStore(lambda: psycopg.connect(dsn))
        outcomes.put(None)
    except Exception as exc:
        outcomes.put(type(exc).__name__)  # Never expose connection credentials.


def test_concurrent_fresh_schema_initializers():
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    dsn = os.environ.get("EVOLVE_LEARNING_TEST_DSN")
    if not dsn:
        pytest.skip("Set EVOLVE_LEARNING_TEST_DSN to a disposable PostgreSQL admin database")
    database = "schema_test_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    processes = []
    try:
        target = make_conninfo(dsn, dbname=database)
        context = multiprocessing.get_context("spawn")
        barrier, outcomes = context.Barrier(6), context.Queue()
        processes = [context.Process(target=_initialize, args=(target, barrier, outcomes)) for _ in range(6)]
        for process in processes:
            process.start()
        assert [outcomes.get(timeout=120) for _ in processes] == [None] * len(processes)
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
        from altk_evolve.db.postgres_schema import schema_initialization

        with psycopg.connect(target, autocommit=True) as conn:
            with pytest.raises(RuntimeError, match="failed migration"):
                with schema_initialization(conn):
                    conn.execute("CREATE TABLE rolled_back_schema (id INT)")
                    raise RuntimeError("failed migration")
            assert conn.execute("SELECT to_regclass('rolled_back_schema')").fetchone()[0] is None
        with psycopg.connect(target, autocommit=True) as conn:
            conn.execute("SET lock_timeout = '2s'")
            with schema_initialization(conn):
                conn.execute("CREATE TABLE recovered_schema (id INT)")
        with psycopg.connect(target) as conn:
            for name in (
                "processing_checkpoints",
                "processing_profiles",
                "evolve_learning_jobs",
                "evolve_evidence_checks",
                "evolve_managed_history",
                "evolve_sources",
                "evolve_source_corrections",
            ):
                assert conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] == name
            assert (
                conn.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND database=(SELECT oid FROM pg_database WHERE datname=current_database())"
                ).fetchone()[0]
                == 0
            )
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
