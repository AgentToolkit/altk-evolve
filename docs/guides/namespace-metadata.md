# Pluggable namespace metadata

Namespace metadata (identifier and creation timestamp) is separate from entity/vector storage. `EvolveClient` accepts an optional `namespace_store` implementing `NamespaceStore` from `altk_evolve.db.namespace_store`.

Existing callers need no changes: PostgreSQL and Milvus continue using the existing SQLite catalog, including its schema and path settings. Filesystem namespaces remain in their atomic JSON files; passing an external namespace store for the filesystem backend is rejected rather than silently ignored. Retention catalogs and processing-profile repositories are unchanged in this slice.

## Shared PostgreSQL catalog

For a new PostgreSQL-backed allocation:

```python
from altk_evolve.config.evolve import EvolveConfig
from altk_evolve.config.postgres import PostgresDBSettings
from altk_evolve.db.namespace_store import PostgresNamespaceStore
from altk_evolve.frontend.client.evolve_client import EvolveClient

settings = PostgresDBSettings()  # configured EVOLVE_PG_* settings
metadata = PostgresNamespaceStore.from_settings(settings)
client = EvolveClient(
    EvolveConfig(backend="postgres", settings=settings),
    namespace_store=metadata,
)
client.ensure_namespace("my-memory")
```

The metadata store's database must already exist. Its constructor initializes `evolve_namespaces` with serialized, transactional schema creation. Each operation uses a fresh connection; clients have no shared transaction/session state. The metadata role needs schema/table privileges. `from_settings` uses psycopg/libpq connection defaults, including configured TLS environment settings; it does not silently weaken TLS verification. For explicit TLS, pooling or different connection configuration, pass a factory returning an independently owned connection to `PostgresNamespaceStore(connect)` instead. This interface currently closes each returned connection; do not return a connection borrowed from a pool without an ownership-compatible adapter.

The store has no dependency on the entity backend. An application may inject the same implementation into Milvus, with separately configured PostgreSQL settings. **This does not make Milvus horizontally safe:** its entity metadata mutation lock and default profile/retention storage still have their own persistence requirements. Those paths must be qualified separately.

## SQLite and custom stores

`SQLiteNamespaceStore(path)` wraps the existing SQLiteManager using operation-local connections. Omitting the path preserves `EVOLVE_SQLITE_PATH`, `EVOLVE_SQLITE_URI`, then `entities.sqlite.db` precedence. The legacy schema/epoch timestamp precision are preserved. Local use does not import psycopg through the metadata store module and requires no PostgreSQL server.

A custom namespace store implements `create_namespace`, `get_namespace`, `search_namespaces`, and `delete_namespace`. Creation returns `Namespace` and raises `NamespaceAlreadyExistsException` for duplicates; lookup returns `None` if absent; deleting an absent metadata record is idempotent. Counts are computed by the entity backend, not stored in the catalog. A shared implementation must define its own transactional concurrency guarantees; the protocol alone does not guarantee HA.

## Switching an existing installation

No automatic import runs. An explicitly selected catalog that lacks a record for an existing PostgreSQL namespace table or Milvus collection causes `create_namespace`/`ensure_namespace` to raise `NamespaceMetadataMigrationRequired`. Reads requiring namespace details remain unavailable until metadata has been imported. Ordinary entity queries are not a migration/admission barrier; deployers must perform a maintenance cutover instead of mixing old and new configurations.

A complete migration tool is not included yet. The required procedure is: stop writers; back up entity and metadata state; copy selected namespace IDs and timestamps to the chosen store; validate correspondence with entity storage; switch every client together; verify discovery and operations; retain the original SQLite catalog until recovery is verified. Vectors and entity contents do not need rewriting merely to move namespace metadata.

Entity storage and an independently supplied metadata store are not a distributed transaction. A crash between namespace creation/deletion and its metadata update can require explicit repair. In particular, a table created before metadata registration fails must not be silently adopted on retry. PostgreSQL's explicit-store path serializes namespace lifecycle DDL across cooperating replicas; normal entity requests keep their existing transaction behavior. This is not a claim of complete replicated-runtime readiness.
