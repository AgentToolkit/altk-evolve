import datetime
import json
import logging
import os
import uuid
import sqlite3
from contextlib import contextmanager

from altk_evolve.backend.base import BaseEntityBackend, BaseSettings
from altk_evolve.config.milvus import MilvusDBSettings, milvus_client_settings
from altk_evolve.db.namespace_store import NamespaceStore, SQLiteNamespaceStore, NamespaceMetadataMigrationRequired
from altk_evolve.schema.core import Namespace, RecordedEntity
from altk_evolve.schema.exceptions import EvolveException, NamespaceNotFoundException
from altk_evolve.utils.utils import deserialize_content
from pymilvus import CollectionSchema, DataType, FieldSchema, MilvusClient
from pymilvus.client.types import LoadState
from pymilvus.milvus_client.index import IndexParams
from altk_evolve.embeddings import EmbeddingModel, get_embedding_model

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("entities-db.milvus")


class MilvusEntityBackend(BaseEntityBackend):
    milvus: MilvusClient
    embedding_model: EmbeddingModel
    _schema_filter_fields = {"id", "type", "content", "created_at"}

    def profile_repository(self):
        from altk_evolve.processing.repository import SQLiteProfileRepository

        return SQLiteProfileRepository(self.sqlite_uri)

    def __init__(self, config: BaseSettings | None = None, *, namespace_store: NamespaceStore | None = None):
        super().__init__(config)
        resolved_config = config if isinstance(config, MilvusDBSettings) else milvus_client_settings
        self.config = resolved_config
        self.sqlite_uri = os.getenv("EVOLVE_SQLITE_PATH") or self.config.sqlite_uri
        self._explicit_namespace_store = namespace_store is not None
        self.namespace_store = namespace_store if namespace_store is not None else SQLiteNamespaceStore(self.sqlite_uri)
        self.milvus = MilvusClient(
            uri=self.config.uri,
            user=self.config.user,
            password=self.config.password,
            db_name=self.config.db_name,
            token=self.config.token,
            timeout=self.config.timeout,
        )
        self.embedding_model = get_embedding_model(self.config.embedding_model)
        self.metric_type = "COSINE"
        # Namespaces this process has seen loaded. Nothing here releases a collection,
        # so the state only moves forward and the probe runs once per namespace.
        self._loaded: set[str] = set()

    @contextmanager
    def _metadata_write(self):
        """Coordinate read/merge/upsert through the deployment's shared metadata DB.

        All Evolve workers writing the same Milvus database must share sqlite_uri.
        This excludes direct Milvus writers and hosts with independent SQLite files;
        Milvus itself has no atomic JSON-key merge. No hooks or models run here.
        """
        if self.sqlite_uri == ":memory:":
            raise EvolveException("Milvus metadata updates require a shared, file-backed sqlite_uri")
        connection = sqlite3.connect(self.sqlite_uri, timeout=30)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield
        finally:
            connection.close()

    def _build_filter_expr(self, filters: dict | None, base_conditions: list[str] | None = None) -> str:
        base_conditions = base_conditions or []
        expressions = list(base_conditions)
        for key, value in (filters or {}).items():
            if value is None:
                continue
            if key == "id":
                try:
                    value = int(value)
                except (TypeError, ValueError) as exc:
                    raise EvolveException("Entity IDs must be numeric") from exc
            literal = json.dumps(value)
            if key.startswith("metadata."):
                metadata_key = key.split(".", 1)[1]
                expressions.append(f"metadata[{json.dumps(metadata_key)}] == {literal}")
            elif key in self._schema_filter_fields:
                expressions.append(f"{key} == {literal}")
            else:
                expressions.append(f"metadata[{json.dumps(str(key))}] == {literal}")
        return " and ".join(expressions)

    def _split_filters(self, filters: dict | None) -> tuple[dict, dict]:
        schema_filters: dict = {}
        metadata_filters: dict = {}
        for key, value in (filters or {}).items():
            if value is None:
                continue
            if key in self._schema_filter_fields:
                schema_filters[key] = value
            elif key.startswith("metadata."):
                metadata_filters[key.split(".", 1)[1]] = value
            else:
                metadata_filters[str(key)] = value
        return schema_filters, metadata_filters

    @staticmethod
    def _entity_matches_filter(entity: RecordedEntity, schema_filters: dict, metadata_filters: dict) -> bool:
        for key, value in schema_filters.items():
            entity_value = getattr(entity, key, None)
            if key == "id":
                if str(entity_value) != str(value):
                    return False
            elif key == "created_at":
                if isinstance(entity_value, datetime.datetime):
                    entity_epoch_seconds = int(entity_value.timestamp())
                    entity_epoch_milliseconds = int(entity_value.timestamp() * 1000)
                else:
                    if not isinstance(entity_value, (int, float, str)):
                        return False
                    try:
                        entity_epoch_seconds = int(entity_value)
                    except (TypeError, ValueError):
                        return False
                    entity_epoch_milliseconds = entity_epoch_seconds * 1000

                try:
                    filter_epoch = int(value)
                except (TypeError, ValueError):
                    return False

                if filter_epoch not in {entity_epoch_seconds, entity_epoch_milliseconds}:
                    return False
            elif entity_value != value:
                return False

        metadata = entity.metadata or {}
        for key, value in metadata_filters.items():
            if metadata.get(key) != value:
                return False

        return True

    @staticmethod
    def _extract_vector_score(result: dict) -> float | None:
        for key in ("score", "distance", "_distance", "similarity"):
            value = result.get(key)
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return None

    @classmethod
    def _sort_vector_results(cls, results: list[dict], metric_type: str = "COSINE") -> list[dict]:
        if not results:
            return results

        with_scores = []
        without_scores = []
        for idx, result in enumerate(results):
            score = cls._extract_vector_score(result)
            if score is None:
                without_scores.append((idx, result))
            else:
                with_scores.append((score, idx, result))

        if not with_scores:
            return results

        reverse = metric_type.upper() != "L2"
        with_scores.sort(key=lambda item: item[0], reverse=reverse)

        sorted_results = [item[2] for item in with_scores]
        sorted_results.extend(item[1] for item in sorted(without_scores, key=lambda item: item[0]))
        return sorted_results

    @staticmethod
    def _flatten_search_results(results: list) -> list:
        if not results:
            return []
        if isinstance(results[0], list):
            return list(results[0])
        return list(results)

    @staticmethod
    def _normalize_search_hit(hit) -> dict:
        if hasattr(hit, "to_dict"):
            try:
                hit = hit.to_dict()
            except Exception:
                pass

        if not isinstance(hit, dict):
            normalized = {}
            for attr in ("id", "distance", "score"):
                if hasattr(hit, attr):
                    normalized[attr] = getattr(hit, attr)
            entity_attr = getattr(hit, "entity", None)
            if entity_attr is not None and hasattr(entity_attr, "to_dict"):
                try:
                    entity_attr = entity_attr.to_dict()
                except Exception:
                    entity_attr = None
            if isinstance(entity_attr, dict):
                normalized.update(entity_attr)
            return normalized

        entity = hit.get("entity")
        normalized = {}
        if isinstance(entity, dict):
            normalized.update(entity)
        normalized.update(hit)
        normalized.pop("entity", None)
        return normalized

    def ready(self) -> bool:
        _ = self.milvus.list_collections()
        return True

    def details(self) -> dict:
        return {"metric_type": self.metric_type}

    def _validate_namespace(self, namespace_id: str):
        exists = self.milvus.has_collection(namespace_id)
        if exists and self._explicit_namespace_store and self.namespace_store.get_namespace(namespace_id) is None:
            raise NamespaceMetadataMigrationRequired(
                "Existing collection has no record in the selected metadata store; explicit import is required"
            )
        if not exists:
            raise NamespaceNotFoundException(f"Namespace `{namespace_id}` not found")

    def _ensure_embedding_index(self, namespace_id: str) -> bool:
        """Create the embedding index if it is missing, then load. True if it created one."""
        try:
            existing_indexes = self.milvus.list_indexes(collection_name=namespace_id, field_name="embedding")
            if existing_indexes:
                return False
            logger.warning(
                "Missing embedding index for namespace=%s; creating AUTOINDEX (%s)",
                namespace_id,
                self.metric_type,
            )
            index_params = IndexParams()
            index_params.add_index(
                field_name="embedding",
                index_type="AUTOINDEX",
                index_name="embedding_auto_idx",
                metric_type=self.metric_type,
            )
            self.milvus.create_index(collection_name=namespace_id, index_params=index_params)
            self.milvus.load_collection(collection_name=namespace_id, timeout=self.config.timeout)
            return True
        except Exception as exc:
            raise EvolveException(f"Failed to ensure embedding index for namespace={namespace_id}: {exc}") from exc

    def _ensure_loaded(self, namespace_id: str) -> None:
        """Load the collection before reading it.

        A process that opens an existing namespace finds its collection released, and
        milvus-lite >= 3 rejects reads on it (code=101). Check the load state first:
        ``load_collection`` always sends a Load request, which read-only credentials
        (``CollectionReadOnly``) may not issue. The index is ensured either way, because
        milvus-lite reports a collection with no index as loaded and would otherwise
        brute-force it forever; creating one loads the collection, so no second Load.

        If the state cannot be read, nothing is done and the read itself reports the
        problem. Only ``Loaded`` skips the Load: a ``Loading`` collection still rejects reads.
        """
        if namespace_id in self._loaded:
            return
        try:
            state = self.milvus.get_load_state(collection_name=namespace_id)["state"]
        except Exception as exc:
            logger.warning("Could not read load state for namespace=%s: %s", namespace_id, exc)
            return
        if state == LoadState.NotExist:
            raise NamespaceNotFoundException(f"Namespace `{namespace_id}` not found")
        created = self._ensure_embedding_index(namespace_id)
        if state != LoadState.Loaded and not created:
            self.milvus.load_collection(collection_name=namespace_id, timeout=self.config.timeout)
        self._loaded.add(namespace_id)

    def create_namespace(self, namespace_id: str | None = None) -> Namespace:
        namespace_id = namespace_id or "ns_" + str(uuid.uuid4()).replace("-", "_")

        if not self.milvus.has_collection(namespace_id):
            self.milvus.create_collection(collection_name=namespace_id, dimension=384, auto_id=False, schema=entity_schema)
        self._ensure_embedding_index(namespace_id)

        return self.namespace_store.create_namespace(namespace_id)

    def get_namespace_details(self, namespace_id: str) -> Namespace:
        self._validate_namespace(namespace_id)

        namespace = self.namespace_store.get_namespace(namespace_id)
        if namespace is None:
            raise NamespaceNotFoundException(f"Namespace {namespace_id} not found")
        try:
            namespace.num_entities = self.milvus.get_collection_stats(namespace_id)["row_count"]
        except Exception as e:
            logger.exception(f"Failed to get collection stats for namespace {namespace_id}: {e}")
            namespace.num_entities = 0
        return namespace

    def search_namespaces(self, limit: int = 10) -> list[Namespace]:
        namespaces = []
        for namespace in self.namespace_store.search_namespaces(limit):
            try:
                namespace.num_entities = self.milvus.get_collection_stats(namespace.id)["row_count"]
            except Exception as e:
                logger.exception(f"Failed to get collection stats for namespace {namespace.id}: {e}")
                namespace.num_entities = 0
            namespaces.append(namespace)
        return namespaces

    def _delete_namespace_impl(self, namespace_id: str):
        self.milvus.drop_collection(collection_name=namespace_id)
        self._loaded.discard(namespace_id)

        self.namespace_store.delete_namespace(namespace_id)

    # ── update_entities hooks ────────────────────────────────────────

    def _add_entity(self, namespace_id: str, entity_type: str, content_str: str, timestamp: int, metadata: dict) -> str:
        return str(
            self.milvus.insert(
                collection_name=namespace_id,
                data={
                    "type": entity_type,
                    "content": content_str,
                    "created_at": timestamp,
                    "embedding": self.embedding_model.encode(content_str),
                    "metadata": metadata,
                },
            )["ids"][0]
        )

    def _update_entity(self, namespace_id: str, entity_id: str, entity_type: str, content_str: str, timestamp: int, metadata: dict) -> None:
        embedding = self.embedding_model.encode(content_str)
        with self._metadata_write():
            self.milvus.upsert(
                collection_name=namespace_id,
                data={
                    "type": entity_type,
                    "id": int(entity_id),
                    "content": content_str,
                    "created_at": timestamp,
                    "embedding": embedding,
                    "metadata": metadata,
                },
                partial_update=True,
            )

    def _delete_entity(self, namespace_id: str, entity_id: str) -> None:
        self._delete_entity_by_id_impl(namespace_id=namespace_id, entity_id=entity_id)

    def _update_entity_metadata_impl(self, namespace_id: str, entity_id: str, metadata_patch: dict) -> RecordedEntity:
        return self._patch_metadata(namespace_id, entity_id, metadata_patch)

    def _reaffirm_entity(self, namespace_id: str, entity_id: str, metadata: dict, expected: RecordedEntity) -> None:
        self._patch_metadata(namespace_id, entity_id, metadata, expected=expected)

    def _patch_metadata(
        self, namespace_id: str, entity_id: str, metadata_patch: dict, *, expected: RecordedEntity | None = None
    ) -> RecordedEntity:
        try:
            entity_id_int = int(entity_id)
        except ValueError:
            raise EvolveException(f"Invalid entity ID '{entity_id}': must be numeric.")
        self._validate_namespace(namespace_id)
        self._ensure_loaded(namespace_id)
        with self._metadata_write():
            results = self.milvus.query(
                collection_name=namespace_id,
                filter=f"id == {entity_id_int}",
                output_fields=["id", "type", "content", "created_at", "metadata", "embedding"],
                limit=1,
                consistency_level="Strong",
            )
            if not results:
                raise EvolveException(f"Entity '{entity_id}' not found in namespace '{namespace_id}'")
            raw = dict(results[0])
            entity = parse_milvus_entity(raw)
            if expected is not None:
                before = expected.model_copy(update={"metadata": {k: v for k, v in expected.metadata.items() if k != "last_accessed"}})
                after = entity.model_copy(update={"metadata": {k: v for k, v in entity.metadata.items() if k != "last_accessed"}})
                if before != after:
                    # Milvus cannot roll back earlier batch writes: never trigger
                    # the whole-batch automatic retry used by atomic backends.
                    raise EvolveException("Entity changed during provenance preparation; Milvus batch may be partially applied")
                metadata_patch = {k: v for k, v in metadata_patch.items() if k != "last_accessed"}
            merged = {**entity.metadata, **metadata_patch}
            # Reuse the stored vector: metadata changes must not recompute embeddings.
            self.milvus.upsert(collection_name=namespace_id, data={**raw, "metadata": merged}, partial_update=True)
            self._post_update(namespace_id)
            return entity.model_copy(update={"metadata": merged})

    def _post_update(self, namespace_id: str) -> None:
        self.milvus.flush(namespace_id)
        self.milvus.load_collection(namespace_id, timeout=self.config.timeout)

    # ── search / delete ──────────────────────────────────────────────

    def _search_entities_impl(
        self, namespace_id: str, query: str | None = None, filters: dict | None = None, limit: int = 10
    ) -> list[RecordedEntity]:
        self._validate_namespace(namespace_id)
        filters = filters or {}
        schema_filters, metadata_filters = self._split_filters(filters)
        fetch_limit = limit
        self._ensure_loaded(namespace_id)

        if query is None:
            results = self.milvus.query(
                collection_name=namespace_id,
                filter=self._build_filter_expr(filters, base_conditions=["id > 0"]),
                output_fields=["id", "type", "content", "created_at", "metadata"],
                limit=fetch_limit,
                consistency_level="Strong",
            )
        else:
            try:
                raw_results = self.milvus.search(
                    collection_name=namespace_id,
                    anns_field="embedding",
                    data=[self.embedding_model.encode(query)],
                    filter=self._build_filter_expr(filters),
                    limit=fetch_limit,
                    output_fields=["*"],
                    search_params={"metric_type": self.metric_type},
                    consistency_level="Strong",
                )
            except Exception as exc:
                if "index not found" in str(exc).lower():
                    self._ensure_embedding_index(namespace_id)
                    raw_results = self.milvus.search(
                        collection_name=namespace_id,
                        anns_field="embedding",
                        data=[self.embedding_model.encode(query)],
                        filter=self._build_filter_expr(filters),
                        limit=fetch_limit,
                        output_fields=["*"],
                        search_params={"metric_type": self.metric_type},
                        consistency_level="Strong",
                    )
                else:
                    raise
            flat_results = self._flatten_search_results(raw_results)
            normalized = [self._normalize_search_hit(hit) for hit in flat_results]
            results = self._sort_vector_results(normalized, metric_type=self.metric_type)
        parsed = [parse_milvus_entity(i) for i in results]
        filtered = [entity for entity in parsed if self._entity_matches_filter(entity, schema_filters, metadata_filters)]
        return filtered[:limit]

    def _delete_entity_by_id_impl(self, namespace_id: str, entity_id: str):
        try:
            entity_id_int = int(entity_id)
        except ValueError as exc:
            raise EvolveException(f"Invalid entity ID: {entity_id}. Entity IDs must be numeric.") from exc
        self._validate_namespace(namespace_id)
        with self._metadata_write():
            self.milvus.delete(collection_name=namespace_id, ids=[entity_id_int])

    def close(self):
        try:
            if hasattr(self, "milvus"):
                self.milvus.close()
        except Exception as exc:
            logger.warning("Error closing Milvus client: %s", exc)


entity_schema = CollectionSchema(
    fields=[
        FieldSchema(name="id", is_primary=True, auto_id=True, dtype=DataType.INT64),
        FieldSchema(name="type", dtype=DataType.VARCHAR, max_length=128),
        FieldSchema(name="content", dtype=DataType.VARCHAR, max_length=65535),
        FieldSchema(name="created_at", dtype=DataType.INT64),
        FieldSchema(name="embedding", dtype=DataType.FLOAT_VECTOR, dim=384),
        FieldSchema(name="metadata", dtype=DataType.JSON),
    ]
)


def parse_milvus_entity(entity: dict) -> RecordedEntity:
    metadata = entity.get("metadata", {}) or {}
    created_at_value = entity.get("created_at")
    if created_at_value is not None and created_at_value != "":
        try:
            created_at = datetime.datetime.fromtimestamp(int(created_at_value), datetime.UTC)
        except (TypeError, ValueError, OSError):
            created_at = datetime.datetime.now(datetime.UTC)
    else:
        created_at = datetime.datetime.now(datetime.UTC)

    return RecordedEntity.model_validate(
        {
            **entity,
            "id": str(entity["id"]),
            "content": deserialize_content(entity.get("content", "")),
            "metadata": metadata,
            "created_at": created_at,
        }
    )
