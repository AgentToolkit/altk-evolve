from altk_evolve.db.postgres_schema import schema_initialization

from altk_evolve.telemetry import operation as telemetry_operation
import datetime
import json
import logging
import uuid
import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable, Sequence
from typing import Any

import psycopg
from psycopg import sql
from pgvector.psycopg import register_vector
from altk_evolve.embeddings import EmbeddingModel, get_embedding_model

from altk_evolve.backend.base import BaseEntityBackend, BaseSettings
from altk_evolve.config.postgres import PostgresDBSettings, postgres_db_settings
from altk_evolve.db.namespace_store import NamespaceStore, SQLiteNamespaceStore, NamespaceMetadataMigrationRequired
from altk_evolve.schema.core import Namespace, RecordedEntity
from altk_evolve.schema.exceptions import EvolveException, NamespaceNotFoundException
from altk_evolve.utils.utils import deserialize_content, serialize_content

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("entities-db.pgvector")


def _entity_row_factory(cursor: psycopg.Cursor[Any]) -> Callable[[Sequence[Any]], RecordedEntity]:
    """Row factory that produces RecordedEntity instances directly from query results."""
    cols = [col.name for col in cursor.description] if cursor.description else []

    def make_row(values: Sequence[Any]) -> RecordedEntity:
        row = dict(zip(cols, values))
        return RecordedEntity(
            id=str(row["id"]),
            type=row["type"],
            content=deserialize_content(row["content"]),
            created_at=datetime.datetime.fromtimestamp(row["created_at"], datetime.UTC),
            metadata=row.get("metadata", {}),
        )

    return make_row


def _scored_row_factory(cursor):
    from altk_evolve.schema.core import ScoredEntity

    entity_factory = _entity_row_factory(cursor)
    columns = [column.name for column in cursor.description]
    score_index = columns.index("similarity")

    def make_row(values):
        return ScoredEntity(entity=entity_factory(values), similarity=max(-1.0, min(1.0, values[score_index])))

    return make_row


class PostgresEntityBackend(BaseEntityBackend):
    supports_atomic_writes = True
    _conn: psycopg.Connection
    embedding_model: EmbeddingModel
    embedding_dim: int
    _settings: PostgresDBSettings
    _schema_filter_fields = {"id", "type", "content", "created_at"}
    _metadata_filter_prefix = "metadata."

    def __init__(self, config: BaseSettings | None = None, *, namespace_store: NamespaceStore | None = None):
        super().__init__(config)
        self._settings = config if isinstance(config, type(postgres_db_settings)) else postgres_db_settings
        self._transaction_connection: ContextVar[psycopg.Connection | None] = ContextVar("postgres_transaction", default=None)
        self._prepared_embeddings: ContextVar[dict | None] = ContextVar("postgres_prepared_embeddings", default=None)
        self.conn = self._connect_target_db()
        self._explicit_namespace_store = namespace_store is not None
        self.namespace_store = namespace_store if namespace_store is not None else SQLiteNamespaceStore()
        try:
            self._ensure_pgvector_extension()
            register_vector(self.conn)
            self.embedding_model = get_embedding_model(self._settings.embedding_model)
            embedding_dim = self.embedding_model.get_sentence_embedding_dimension()
            if embedding_dim is None or embedding_dim <= 0:
                raise EvolveException(
                    f"Embedding model '{self._settings.embedding_model}' reported an invalid dimension: {embedding_dim!r}"
                )
            self.embedding_dim = embedding_dim
        except Exception:
            if not self.conn.closed:
                self.conn.close()
            raise

    def profile_repository(self):
        """Use the same PostgreSQL database/settings as entity storage."""
        from altk_evolve.processing.repository import PostgresProfileRepository

        return PostgresProfileRepository(lambda: self._connect(self._settings.dbname))

    @property
    def conn(self) -> psycopg.Connection:
        return self._transaction_connection.get() or self._conn

    @conn.setter
    def conn(self, value: psycopg.Connection):
        self._conn = value

    @property
    def in_transaction(self) -> bool:
        return self._transaction_connection.get() is not None

    @contextmanager
    def transaction(self, namespace_id: str):
        """Serialize the short output/checkpoint commit on a dedicated connection."""
        if self.in_transaction:
            raise EvolveException("Nested processing transactions are not supported")
        with self._connect(self._settings.dbname) as connection:
            register_vector(connection)
            with connection.transaction():
                connection.execute(
                    sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.Identifier(self._table_name(namespace_id)))
                )
                token = self._transaction_connection.set(connection)
                try:
                    yield
                finally:
                    self._transaction_connection.reset(token)

    def get_processing_checkpoint(self, namespace_id: str, key: str) -> dict | None:
        row = self.conn.execute("SELECT value FROM processing_checkpoints WHERE namespace_id=%s AND key=%s", (namespace_id, key)).fetchone()
        return row[0] if row else None

    def _save_processing_checkpoint(self, namespace_id: str, key: str, value: dict) -> None:
        self.conn.execute(
            "INSERT INTO processing_checkpoints (namespace_id, key, value) VALUES (%s, %s, %s::jsonb) ON CONFLICT (namespace_id, key) DO NOTHING",
            (namespace_id, key, json.dumps(value)),
        )

    def _prepare_storage(self, prepared):
        prepared.storage = {
            serialize_content(update.content): self.embedding_model.encode(serialize_content(update.content)).tolist()
            for update in prepared.updates
            if update.event in ("ADD", "UPDATE")
        }

    def _apply_prepared(self, namespace_id, prepared):
        token = self._prepared_embeddings.set(prepared.storage)
        try:
            return super()._apply_prepared(namespace_id, prepared)
        finally:
            self._prepared_embeddings.reset(token)

    def _embedding(self, content):
        cached = self._prepared_embeddings.get()
        return cached[content] if cached is not None else self.embedding_model.encode(content).tolist()

    def _connect(self, dbname: str) -> psycopg.Connection:
        return psycopg.connect(
            host=self._settings.host,
            port=self._settings.port,
            user=self._settings.user,
            password=self._settings.password,
            dbname=dbname,
            autocommit=True,
        )

    def _is_missing_database_error(self, error: Exception) -> bool:
        # Check for SQL state code 3D000 (invalid catalog name)
        if getattr(error, "sqlstate", None) == "3D000":
            return True
        # Also check error message for database does not exist
        error_msg = str(error).lower()
        return "database" in error_msg and "does not exist" in error_msg

    def _create_database(self) -> None:
        logger.info(
            "Database '%s' not found; attempting bootstrap via '%s'",
            self._settings.dbname,
            self._settings.bootstrap_db,
        )

        # Try multiple common administrative databases as fallbacks
        bootstrap_candidates = [
            self._settings.bootstrap_db,  # User-configured (default: "postgres")
            "template1",  # PostgreSQL default template database
            self._settings.user,  # User's default database (often created automatically)
        ]

        # Remove duplicates while preserving order
        seen = set()
        bootstrap_dbs = []
        for db in bootstrap_candidates:
            if db not in seen:
                seen.add(db)
                bootstrap_dbs.append(db)

        last_error = None
        for bootstrap_db in bootstrap_dbs:
            try:
                logger.debug("Attempting to connect to bootstrap database: %s", bootstrap_db)
                admin_conn = self._connect(bootstrap_db)
                try:
                    with admin_conn.cursor() as cur:
                        cur.execute(sql.SQL("CREATE DATABASE {dbname}").format(dbname=sql.Identifier(self._settings.dbname)))
                    logger.info("Successfully created database '%s' using bootstrap database '%s'", self._settings.dbname, bootstrap_db)
                    return
                except Exception as create_error:
                    # Check if database already exists (race condition with another process)
                    sqlstate = getattr(create_error, "sqlstate", None)
                    if sqlstate == "42P04":  # duplicate_database
                        logger.debug("Database '%s' already exists (created by another process)", self._settings.dbname)
                        return  # Treat as success
                    raise  # Re-raise other errors
                finally:
                    if not admin_conn.closed:
                        admin_conn.close()
            except Exception as e:
                last_error = e
                logger.debug("Failed to use bootstrap database '%s': %s", bootstrap_db, e)
                continue

        # If all bootstrap databases failed, raise the last error with helpful message
        raise EvolveException(
            f"Failed to create database '{self._settings.dbname}'. "
            f"Tried bootstrap databases: {', '.join(bootstrap_dbs)}. "
            f"Last error: {last_error}"
        )

    def _connect_target_db(self) -> psycopg.Connection:
        try:
            return self._connect(self._settings.dbname)
        except Exception as e:
            if not self._settings.auto_create_db or not self._is_missing_database_error(e):
                raise
            self._create_database()
            return self._connect(self._settings.dbname)

    def _ensure_pgvector_extension(self):
        """Ensure the pgvector extension is installed."""
        with schema_initialization(self.conn), self.conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute(
                "CREATE TABLE IF NOT EXISTS processing_checkpoints ("
                "namespace_id TEXT NOT NULL, key TEXT NOT NULL, value JSONB NOT NULL, PRIMARY KEY(namespace_id, key))"
            )

    def _table_name(self, namespace_id: str) -> str:
        """Return a safe table name for a namespace."""
        return f"ns_{namespace_id}"

    def _table_exists(self, namespace_id: str) -> bool:
        """Check if the table for a namespace exists."""
        table = self._table_name(namespace_id)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT FROM information_schema.tables WHERE table_name = %s)",
                (table,),
            )
            row = cur.fetchone()
            return row[0] if row else False

    def _validate_namespace(self, namespace_id: str):
        if not self._table_exists(namespace_id):
            raise NamespaceNotFoundException(f"Namespace `{namespace_id}` not found")

    def ready(self) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("SELECT 1")
        return True

    def details(self) -> dict:
        """Return details about the backend."""
        return {"backend": "postgres", "host": self._settings.host, "port": self._settings.port}

    def create_namespace(self, namespace_id: str | None = None) -> Namespace:
        """Create a new namespace (PostgreSQL table) for entities."""
        if self._transaction_connection.get() is not None:
            raise EvolveException("Cannot create a namespace inside an entity transaction")
        namespace_id = namespace_id or "ns_" + str(uuid.uuid4()).replace("-", "_")
        if not self._explicit_namespace_store:
            return self._create_namespace_with_metadata(namespace_id)
        # Serialize lifecycle DDL across replicas. This lock does not serialize
        # ordinary requests or replace entity transaction concurrency controls.
        with self._connect(self._settings.dbname) as guard:
            guard.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", ("evolve.namespace:" + namespace_id,))
            if self._table_exists(namespace_id) and self.namespace_store.get_namespace(namespace_id) is None:
                raise NamespaceMetadataMigrationRequired(
                    "Existing entity namespace has no record in the selected metadata store; explicit import is required"
                )
            namespace = self._create_namespace_with_metadata(namespace_id, indexes=False)
        # CONCURRENTLY waits for old snapshots: never run it while holding a
        # lifecycle lock that another SQL statement is waiting to acquire.
        self.create_search_indexes(namespace_id)
        return namespace

    def _create_namespace_with_metadata(self, namespace_id: str, *, indexes: bool = True) -> Namespace:
        table = self._table_name(namespace_id)

        with schema_initialization(self.conn), self.conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    """
                    CREATE TABLE IF NOT EXISTS {table} (
                        id          BIGSERIAL PRIMARY KEY,
                        type        VARCHAR(128) NOT NULL,
                        content     TEXT NOT NULL,
                        created_at  BIGINT NOT NULL,
                        embedding   vector({dim}),
                        metadata    JSONB DEFAULT '{{}}'::jsonb
                    )
                    """
                ).format(table=sql.Identifier(table), dim=sql.Literal(self.embedding_dim))
            )

        if indexes:
            self.create_search_indexes(namespace_id)
        return self.namespace_store.create_namespace(namespace_id)

    def create_search_indexes(self, namespace_id: str, *, approximate: bool = False) -> None:
        """Add indexes without changing stored data or blocking ordinary writes.

        New namespaces get type and JSON containment indexes. Call this explicitly
        for existing namespaces; approximate=True also opts into HNSW cosine search
        for unfiltered queries. Filtered queries remain exact to avoid losing rare
        matches to an approximate candidate limit. Index construction is maintenance
        work and must run outside entity transactions.
        """
        if self.in_transaction:
            raise EvolveException("Create search indexes outside entity transactions")
        if approximate and self.embedding_dim > 2000:
            raise EvolveException("HNSW vector indexes support at most 2000 dimensions")
        table = self._table_name(namespace_id)
        suffix = hashlib.sha256(table.encode()).hexdigest()[:24]
        indexes = [("type", "btree (type)"), ("metadata", "gin (metadata jsonb_path_ops)")]
        if approximate:
            indexes.append(("vector", "hnsw (embedding vector_cosine_ops)"))
        # A dedicated autocommit connection permits CONCURRENTLY. The session
        # advisory lock serializes overlapping maintenance calls; close releases it.
        with self._connect(self._settings.dbname) as connection:
            connection.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", ("evolve:index:" + table,))
            for kind, definition in indexes:
                name = f"evolve_{kind}_{suffix}"
                existing = connection.execute("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(%s)", (name,)).fetchone()
                if existing is not None and existing[0] is False:
                    # An interrupted CONCURRENTLY build leaves an unusable index;
                    # IF NOT EXISTS alone would silently keep it forever.
                    connection.execute(sql.SQL("DROP INDEX CONCURRENTLY {}").format(sql.Identifier(name)))
                connection.execute(
                    sql.SQL("CREATE INDEX CONCURRENTLY IF NOT EXISTS {} ON {} USING " + definition).format(
                        sql.Identifier(name), sql.Identifier(table)
                    )
                )
            connection.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))

    def validate_namespace(self, namespace_id: str) -> None:
        self._validate_namespace(namespace_id)
        if self.namespace_store.get_namespace(namespace_id) is None:
            raise NamespaceNotFoundException(f"Namespace {namespace_id} not found")

    def get_namespace_details(self, namespace_id: str) -> Namespace:
        self._validate_namespace(namespace_id)
        table = self._table_name(namespace_id)

        namespace = self.namespace_store.get_namespace(namespace_id)
        if namespace is None:
            raise NamespaceNotFoundException(f"Namespace {namespace_id} not found")

        with self.conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT COUNT(*) FROM {table}").format(table=sql.Identifier(table)))
            row = cur.fetchone()
            namespace.num_entities = row[0] if row else 0
        return namespace

    def search_namespaces(self, limit: int = 10) -> list[Namespace]:
        namespaces = []
        for namespace in self.namespace_store.search_namespaces(limit):
            table = self._table_name(namespace.id)
            if self._table_exists(namespace.id):
                with self.conn.cursor() as cur:
                    cur.execute(sql.SQL("SELECT COUNT(*) FROM {table}").format(table=sql.Identifier(table)))
                    row = cur.fetchone()
                    namespace.num_entities = row[0] if row else 0
            else:
                namespace.num_entities = 0
            namespaces.append(namespace)
        return namespaces

    def _delete_namespace_impl(self, namespace_id: str):
        """Delete a namespace and its table."""
        if self._transaction_connection.get() is not None:
            raise EvolveException("Cannot delete a namespace inside an entity transaction")
        if self._explicit_namespace_store:
            with self._connect(self._settings.dbname) as guard:
                guard.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", ("evolve.namespace:" + namespace_id,))
                self._delete_namespace_with_metadata(namespace_id)
        else:
            self._delete_namespace_with_metadata(namespace_id)

    def _delete_namespace_with_metadata(self, namespace_id: str) -> None:
        table = self._table_name(namespace_id)
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {table}").format(table=sql.Identifier(table)))
            cur.execute("DELETE FROM processing_checkpoints WHERE namespace_id=%s", (namespace_id,))

        self.namespace_store.delete_namespace(namespace_id)

    # ── update_entities hooks ────────────────────────────────────────

    def _add_entity(self, namespace_id: str, entity_type: str, content_str: str, timestamp: int, metadata: dict) -> str:
        table = self._table_name(namespace_id)
        embedding = self._embedding(content_str)
        metadata_json = json.dumps(metadata)
        with self.conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "INSERT INTO {table} (type, content, created_at, embedding, metadata) "
                    "VALUES (%s, %s, %s, %s::vector, %s::jsonb) RETURNING id"
                ).format(table=sql.Identifier(table)),
                (entity_type, content_str, timestamp, str(embedding), metadata_json),
            )
            row = cur.fetchone()
            if row is None:
                raise EvolveException(f"INSERT into namespace '{namespace_id}' returned no row; entity was not created.")
            return str(row[0])

    def _update_entity(self, namespace_id: str, entity_id: str, entity_type: str, content_str: str, timestamp: int, metadata: dict) -> None:
        table = self._table_name(namespace_id)
        embedding = self._embedding(content_str)
        metadata_json = json.dumps(metadata)
        with self.conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "UPDATE {table} SET type = %s, content = %s, created_at = %s, "
                    "embedding = %s::vector, metadata = %s::jsonb WHERE id = %s"
                ).format(table=sql.Identifier(table)),
                (entity_type, content_str, timestamp, str(embedding), metadata_json, int(entity_id)),
            )

    def _delete_entity(self, namespace_id: str, entity_id: str) -> None:
        self._delete_entity_by_id_impl(namespace_id=namespace_id, entity_id=entity_id)

    def _update_entity_metadata_impl(self, namespace_id: str, entity_id: str, metadata_patch: dict) -> RecordedEntity:
        try:
            entity_id_int = int(entity_id)
        except ValueError:
            raise EvolveException(f"Invalid entity ID '{entity_id}': must be numeric.")
        self._validate_namespace(namespace_id)
        table = self._table_name(namespace_id)
        with self.conn.cursor(row_factory=_entity_row_factory) as cur:
            cur.execute(
                sql.SQL(
                    "UPDATE {table} SET metadata = metadata || %s::jsonb WHERE id = %s RETURNING id, type, content, created_at, metadata"
                ).format(table=sql.Identifier(table)),
                (json.dumps(metadata_patch), entity_id_int),
            )
            results = cur.fetchall()
        if not results:
            raise EvolveException(f"Entity '{entity_id}' not found in namespace '{namespace_id}'")
        return results[0]

    # ── search / delete ──────────────────────────────────────────────

    def _search_scored_impl(self, namespace_id, query, filters, limit):
        return self._search_entities_impl(namespace_id, query, filters, limit, _serving_only=True, _scored=True)

    def _search_serving_entities(self, namespace_id, query, filters, limit):
        return self._search_entities_impl(namespace_id, query, filters, limit, _serving_only=True)

    def _search_entities_impl(
        self,
        namespace_id: str,
        query: str | None = None,
        filters: dict | None = None,
        limit: int = 10,
        *,
        _serving_only: bool = False,
        _scored: bool = False,
    ) -> list[RecordedEntity]:
        self._validate_namespace(namespace_id)
        table = self._table_name(namespace_id)
        filters = filters or {}

        where_parts: list[sql.Composable] = []
        if _serving_only:
            where_parts.append(sql.SQL("(NOT (metadata ? 'learning') OR metadata #>> '{learning,verification}' = 'verified')"))
        params: list[Any] = []
        for key, value in filters.items():
            if value is None:
                continue

            if key in self._schema_filter_fields:
                where_parts.append(sql.SQL("{} = %s").format(sql.Identifier(key)))
                params.append(value)
                continue

            if not key.startswith(self._metadata_filter_prefix):
                accepted_keys = sorted(self._schema_filter_fields)
                logger.error(
                    "Invalid Postgres search filter key %r. Accepted schema keys: %s. "
                    "Metadata filters must be prefixed with %r. filters=%r metadata_key=%r where_parts=%r params=%r",
                    key,
                    accepted_keys,
                    self._metadata_filter_prefix,
                    filters,
                    None,
                    [repr(part) for part in where_parts],
                    params,
                )
                raise ValueError(
                    f"Invalid filter key '{key}'. Accepted schema keys: {accepted_keys}. "
                    f"Metadata filters must use the '{self._metadata_filter_prefix}<key>' form."
                )

            metadata_key = key.split(".", 1)[1]
            where_parts.append(sql.SQL("metadata @> %s::jsonb"))
            params.append(json.dumps({metadata_key: value}))
        where_clause = sql.SQL(" AND ").join(where_parts) if where_parts else sql.SQL("TRUE")

        if query is None:
            stmt = sql.SQL("SELECT id, type, content, created_at, metadata FROM {table} WHERE {where} LIMIT %s").format(
                table=sql.Identifier(table), where=where_clause
            )
            query_params = params + [limit]
        else:
            with telemetry_operation("evolve.embedding.encode"):
                query_embedding = self.embedding_model.encode(query).tolist()
            # Adding zero prevents the approximate index from applying its
            # candidate limit before selective predicates. PostgreSQL can still
            # use the scalar/JSON indexes to find the exact filtered population.
            distance = "(embedding <=> %s::vector) + 0" if where_parts else "embedding <=> %s::vector"
            stmt = sql.SQL(
                "SELECT id, type, content, created_at, metadata FROM {table} WHERE {where} ORDER BY " + distance + " LIMIT %s"
            ).format(table=sql.Identifier(table), where=where_clause)
            query_params = params + [str(query_embedding), limit]
            if _scored:
                # Exact ranking within the authorized, verified population.
                stmt = sql.SQL(
                    "SELECT id, type, content, created_at, metadata, "
                    "1 - (embedding <=> %s::vector) AS similarity FROM {table} "
                    "WHERE {where} AND embedding IS NOT NULL "
                    "ORDER BY (embedding <=> %s::vector) + 0, id LIMIT %s"
                ).format(table=sql.Identifier(table), where=where_clause)
                query_params = [str(query_embedding)] + params + [str(query_embedding), limit]

        with self.conn.cursor(row_factory=_scored_row_factory if _scored else _entity_row_factory) as cur:
            with telemetry_operation("evolve.db.search", namespace_id=namespace_id):
                cur.execute(stmt, query_params)
                results: list[RecordedEntity] = cur.fetchall()
            return results

    def _delete_entity_by_id_impl(self, namespace_id: str, entity_id: str):
        try:
            entity_id_int = int(entity_id)
        except ValueError:
            raise EvolveException(f"Invalid entity ID: {entity_id}. Entity IDs must be numeric.")
        self._validate_namespace(namespace_id)
        table = self._table_name(namespace_id)

        with self.conn.cursor() as cur:
            cur.execute(
                sql.SQL("DELETE FROM {table} WHERE id = %s").format(table=sql.Identifier(table)),
                (entity_id_int,),
            )

    def close(self):
        """Close PostgreSQL connection."""
        try:
            if hasattr(self, "_conn") and self._conn and not self._conn.closed:
                self._conn.close()
        except Exception as e:
            logger.warning(f"Error closing PostgreSQL connection: {e}")
