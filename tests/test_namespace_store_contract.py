"""Namespace metadata contract for legacy SQLite and shared PostgreSQL."""

import datetime as dt
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from altk_evolve.db.namespace_store import PostgresNamespaceStore, SQLiteNamespaceStore
from altk_evolve.schema.exceptions import NamespaceAlreadyExistsException


@pytest.fixture(params=[pytest.param("sqlite", marks=pytest.mark.unit), pytest.param("postgres", marks=pytest.mark.e2e)])
def stores(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        path = str(tmp_path / "metadata.sqlite")
        yield SQLiteNamespaceStore(path), SQLiteNamespaceStore(path)
        return
    dsn = os.environ.get("EVOLVE_TEST_SCHEDULE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set EVOLVE_TEST_SCHEDULE_POSTGRES_DSN to disposable PostgreSQL")
    import psycopg
    from psycopg import sql

    schema = "metadata_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:

            def connect():
                return psycopg.connect(dsn, options=f"-csearch_path={schema}")

            # Concurrent first initialization must tolerate PostgreSQL catalog races.
            with ThreadPoolExecutor(max_workers=2) as pool:
                pair = list(pool.map(lambda _: PostgresNamespaceStore(connect), range(2)))
            yield pair
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_namespace_crud_across_clients(stores):
    first, second = stores
    name = "tenant-'quoted.namespace"
    created = first.create_namespace(name)
    loaded = second.get_namespace(name)
    assert loaded is not None
    assert loaded.id == name
    # SQLite's legacy schema stores epoch seconds; preserve that precision.
    assert int(loaded.created_at.timestamp()) == int(created.created_at.timestamp())
    assert loaded.created_at.tzinfo is not None
    assert second.search_namespaces()[0].id == name
    with pytest.raises(NamespaceAlreadyExistsException):
        second.create_namespace(name)
    # A duplicate must not poison later operations.
    second.create_namespace("other")
    second.delete_namespace(name)
    assert first.get_namespace(name) is None
    first.delete_namespace(name)
    assert [n.id for n in first.search_namespaces()] == ["other"]


def test_competing_creates_have_one_winner(stores):
    def create(store):
        try:
            store.create_namespace("contended")
            return True
        except NamespaceAlreadyExistsException:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(create, stores)) == 1
    assert len(stores[0].search_namespaces()) == 1


@pytest.mark.unit
def test_sqlite_preserves_existing_schema_and_path_default(tmp_path, monkeypatch):
    import sqlite3

    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE namespaces (id TEXT PRIMARY KEY, created_at TIMESTAMP NOT NULL)")
        connection.execute("INSERT INTO namespaces VALUES ('legacy', 1700000000)")
    monkeypatch.setenv("EVOLVE_SQLITE_PATH", str(path))
    store = SQLiteNamespaceStore()
    loaded = store.get_namespace("legacy")
    assert loaded.created_at == dt.datetime.fromtimestamp(1700000000, dt.UTC)
    with sqlite3.connect(path) as connection:
        assert [row[1] for row in connection.execute("PRAGMA table_info(namespaces)")] == ["id", "created_at"]


@pytest.mark.unit
def test_filesystem_rejects_unsupported_catalog_without_creating_data(tmp_path):
    from altk_evolve.config.evolve import EvolveConfig
    from altk_evolve.config.filesystem import FilesystemSettings
    from altk_evolve.frontend.client.evolve_client import EvolveClient

    path = tmp_path / "not-created"
    with pytest.raises(ValueError, match="Filesystem namespaces"):
        EvolveClient(
            EvolveConfig(backend="filesystem", settings=FilesystemSettings(data_dir=str(path))),
            namespace_store=SQLiteNamespaceStore(str(tmp_path / "metadata.sqlite")),
        )
    assert not path.exists()
