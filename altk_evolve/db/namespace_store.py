"""Pluggable namespace metadata, independent of vector/entity storage.

Stores own no long-lived connection. PostgreSQL is imported only when selected;
SQLite keeps the existing schema and path precedence.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from altk_evolve.schema.core import Namespace
from altk_evolve.schema.exceptions import EvolveException
from altk_evolve.db.sqlite_manager import SQLiteManager

if TYPE_CHECKING:
    import psycopg
    from altk_evolve.config.postgres import PostgresDBSettings


class NamespaceMetadataMigrationRequired(EvolveException):
    """Existing entity allocation requires explicit metadata import/adoption."""


class NamespaceStore(Protocol):
    def create_namespace(self, namespace_id: str) -> Namespace: ...
    def get_namespace(self, namespace_id: str) -> Namespace | None: ...
    def search_namespaces(self, limit: int = 10) -> list[Namespace]: ...
    def delete_namespace(self, namespace_id: str) -> None: ...


class SQLiteNamespaceStore:
    def __init__(self, path: str | None = None):
        self.path = path

    def create_namespace(self, namespace_id: str) -> Namespace:
        with SQLiteManager(self.path) as manager:
            return manager.create_namespace(namespace_id)

    def get_namespace(self, namespace_id: str) -> Namespace | None:
        with SQLiteManager(self.path) as manager:
            return manager.get_namespace(namespace_id)

    def search_namespaces(self, limit: int = 10) -> list[Namespace]:
        with SQLiteManager(self.path) as manager:
            return manager.search_namespaces(limit)

    def delete_namespace(self, namespace_id: str) -> None:
        with SQLiteManager(self.path) as manager:
            manager.delete_namespace(namespace_id)


class PostgresNamespaceStore:
    """Shared catalog using operation-local connections and transactional DDL.

    The connection factory must return a fresh connection. No existing SQLite
    catalog or entity tables are scanned/imported implicitly.
    """

    def __init__(self, connect: Callable[[], "psycopg.Connection"]):
        self._connect = connect
        with self._connect() as connection, connection.transaction():
            self._ensure_schema(connection)

    @classmethod
    def from_settings(cls, settings: "PostgresDBSettings") -> "PostgresNamespaceStore":
        def connect():
            import psycopg

            return psycopg.connect(
                host=settings.host, port=settings.port, user=settings.user, password=settings.password, dbname=settings.dbname
            )

        return cls(connect)

    @staticmethod
    def _ensure_schema(connection):
        # Lock covers PostgreSQL catalog races, including simultaneous first use.
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("evolve.namespace_metadata.schema",))
        connection.execute("CREATE TABLE IF NOT EXISTS evolve_namespaces (id TEXT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL)")

    def create_namespace(self, namespace_id: str) -> Namespace:
        from altk_evolve.schema.exceptions import NamespaceAlreadyExistsException

        with self._connect() as connection, connection.transaction():
            row = connection.execute(
                "INSERT INTO evolve_namespaces (id, created_at) VALUES (%s, clock_timestamp()) "
                "ON CONFLICT (id) DO NOTHING RETURNING id, created_at",
                (namespace_id,),
            ).fetchone()
            if row is None:
                raise NamespaceAlreadyExistsException(f'Namespace "{namespace_id}" already exists.')
            return Namespace(id=row[0], created_at=row[1])

    def get_namespace(self, namespace_id: str) -> Namespace | None:
        with self._connect() as connection, connection.transaction():
            row = connection.execute("SELECT id, created_at FROM evolve_namespaces WHERE id=%s", (namespace_id,)).fetchone()
            return Namespace(id=row[0], created_at=row[1]) if row else None

    def search_namespaces(self, limit: int = 10) -> list[Namespace]:
        with self._connect() as connection, connection.transaction():
            rows = connection.execute("SELECT id, created_at FROM evolve_namespaces ORDER BY id LIMIT %s", (limit,)).fetchall()
            return [Namespace(id=row[0], created_at=row[1]) for row in rows]

    def delete_namespace(self, namespace_id: str) -> None:
        with self._connect() as connection, connection.transaction():
            connection.execute("DELETE FROM evolve_namespaces WHERE id=%s", (namespace_id,))
