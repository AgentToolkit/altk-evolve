"""
Unit tests for MilvusEntityBackend.
Tests all methods with mocked Milvus client, SQLiteManager, and embedding model.
"""

import datetime
import pytest
from unittest.mock import Mock, MagicMock, patch

from altk_evolve.backend.milvus import MilvusEntityBackend, parse_milvus_entity
from altk_evolve.schema.core import Entity, Namespace, RecordedEntity
from altk_evolve.schema.conflict_resolution import EntityUpdate
from altk_evolve.schema.exceptions import NamespaceNotFoundException, EvolveException


@pytest.fixture
def milvus_backend(tmp_path_factory) -> MilvusEntityBackend:
    """Create a MilvusEntityBackend instance for testing."""
    with patch("altk_evolve.backend.milvus.MilvusClient"), patch("altk_evolve.backend.milvus.get_embedding_model"):
        backend = MilvusEntityBackend()
        backend.sqlite_uri = str(tmp_path_factory.mktemp("milvus-metadata") / "metadata.db")
        return backend


@pytest.fixture(autouse=True)
def fresh_load_memo(milvus_backend: MilvusEntityBackend):
    """The backend is shared by the module; each test starts as a freshly opened process would."""
    milvus_backend._loaded.clear()


@pytest.fixture
def db_manager():
    """Create a mock SQLiteManager for testing."""

    def create_namespace(namespace_id: str) -> Namespace:
        return Namespace(id=namespace_id, created_at=datetime.datetime.now(datetime.UTC))

    manager = MagicMock()
    manager.__enter__ = Mock(return_value=manager)
    manager.__exit__ = Mock(return_value=False)
    manager.create_namespace = create_namespace
    return manager


def always_has_collection(collection_name: str):
    return True


def never_has_collection(collection_name: str):
    return False


def noop_create_collection(collection_name: str, dimension, auto_id, schema):
    pass


def arbitrary_namespace(namespace_id: str) -> Namespace:
    return Namespace(id=namespace_id, created_at=datetime.datetime.now(datetime.UTC))


def arbitrary_collection_stats(collection_name: str):
    return {"row_count": 42}


def arbitrary_embedding(text: str):
    return [0.1] * 384


@pytest.mark.unit
def test_ready(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test the ready() health check method."""

    def list_collections():
        return ["collection1", "collection2"]

    monkeypatch.setattr(milvus_backend.milvus, "list_collections", list_collections)
    assert milvus_backend.ready()


@pytest.mark.unit
def test_create_namespace(milvus_backend: MilvusEntityBackend, db_manager, monkeypatch):
    """Test creating a new namespace."""
    namespace_id = "test_namespace"
    monkeypatch.setattr(milvus_backend.milvus, "has_collection", never_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "create_collection", noop_create_collection)

    with patch("altk_evolve.db.namespace_store.SQLiteManager", return_value=db_manager):
        result = milvus_backend.create_namespace(namespace_id=namespace_id)

    assert result.id == namespace_id
    assert isinstance(result.created_at, datetime.datetime)

    # create a namespace with auto-generated id
    with patch("altk_evolve.db.namespace_store.SQLiteManager", return_value=db_manager):
        result = milvus_backend.create_namespace()

    assert result.id.startswith("ns_")
    assert isinstance(result.created_at, datetime.datetime)


@pytest.mark.unit
def test_get_namespace_details(milvus_backend: MilvusEntityBackend, db_manager, monkeypatch):
    """Test retrieving namespace details."""
    monkeypatch.setattr(milvus_backend.milvus, "has_collection", never_has_collection)

    # Test nonexistent namespace
    with pytest.raises(NamespaceNotFoundException):
        milvus_backend.get_namespace_details(namespace_id="nonexistent_namespace")

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "get_collection_stats", arbitrary_collection_stats)
    db_manager.get_namespace = arbitrary_namespace

    # Test existing namespace
    with patch("altk_evolve.db.namespace_store.SQLiteManager", return_value=db_manager):
        result = milvus_backend.get_namespace_details(namespace_id="test_namespace")

    assert result.id == "test_namespace"
    assert isinstance(result.created_at, datetime.datetime)
    assert result.num_entities == 42


@pytest.mark.unit
def test_search_namespaces(milvus_backend: MilvusEntityBackend, db_manager, monkeypatch):
    """Test searching for namespaces."""
    created_at = datetime.datetime.now(datetime.UTC)

    db_manager.search_namespaces = Mock(
        return_value=[Namespace(id="namespace1", created_at=created_at), Namespace(id="namespace2", created_at=created_at)]
    )

    monkeypatch.setattr(milvus_backend.milvus, "get_collection_stats", arbitrary_collection_stats)

    with patch("altk_evolve.db.namespace_store.SQLiteManager", return_value=db_manager):
        result = milvus_backend.search_namespaces(limit=10)

    assert len(result) == 2
    assert result[0].id == "namespace1"
    assert result[0].num_entities == 42
    assert result[1].id == "namespace2"
    assert result[1].num_entities == 42


@pytest.mark.unit
def test_delete_namespace(milvus_backend: MilvusEntityBackend, db_manager, monkeypatch):
    """Test deleting a namespace."""
    namespace_id = "test_namespace"
    drop_collection = Mock()
    db_manager.delete_namespace = Mock()
    monkeypatch.setattr(milvus_backend.milvus, "drop_collection", drop_collection)

    with patch("altk_evolve.db.namespace_store.SQLiteManager", return_value=db_manager):
        milvus_backend.delete_namespace(namespace_id=namespace_id)

    drop_collection.assert_called_once_with(collection_name=namespace_id)
    db_manager.delete_namespace.assert_called_once_with(namespace_id)


@pytest.mark.unit
def test_update_entities(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test updating entities."""
    entity_update = EntityUpdate(id="Unprocessed_Entity_0", type="Test entity content", content="fact", event="ADD")

    # No potential conflicts to resolve
    def _search_entities_impl(self, namespace_id, query, filters=None, limit=10):
        return []

    def insert(collection_name, data):
        return {"ids": [12345]}

    def resolve_conflicts(old_entities, new_entities):
        return [entity_update]

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "insert", insert)
    monkeypatch.setattr(milvus_backend.embedding_model, "encode", arbitrary_embedding)
    monkeypatch.setattr(milvus_backend, "_search_entities_impl", _search_entities_impl.__get__(milvus_backend, MilvusEntityBackend))

    with patch("altk_evolve.llm.conflict_resolution.conflict_resolution.resolve_conflicts", resolve_conflicts):
        entities = [Entity(type=entity_update.type, content=entity_update.content, metadata={"key": "value"})]
        result = milvus_backend.update_entities(namespace_id="test_namespace", entities=entities, enable_conflict_resolution=True)

    assert len(result) == 1
    assert result[0] == entity_update.model_copy(update={"id": "12345", "metadata": {"key": "value"}})
    assert entity_update.metadata == {}


@pytest.mark.unit
def test_update_entities_mixed_types_raises_exception(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test that updating entities with mixed types raises an exception."""
    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)

    with pytest.raises(EvolveException, match="All entities must have the same type"):
        milvus_backend.update_entities(
            namespace_id="test_namespace",
            entities=[Entity(type="fact", content="Content 1"), Entity(type="guideline", content="Content 2")],
            enable_conflict_resolution=False,
        )


@pytest.mark.unit
def test_search_entities(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test searching entities with a query string."""

    def query(collection_name, filter="", output_fields=None, timeout=None, ids=None, partition_names=None, **kwargs):
        return [
            {
                "id": 123,
                "type": "fact",
                "content": "Test content",
                "created_at": int(datetime.datetime.now(datetime.UTC).timestamp()),
                "metadata": {},
            }
        ]

    def search(collection_name, data, filter=None, limit=None, output_fields=None, search_params=None, **kwargs):
        # This mocks the vector search
        return [
            [
                {
                    "id": 123,
                    "type": "fact",
                    "content": "Test content",
                    "created_at": int(datetime.datetime.now(datetime.UTC).timestamp()),
                    "metadata": {},
                    "distance": 0.0,
                }
            ]
        ]

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "query", query)
    monkeypatch.setattr(milvus_backend.milvus, "search", search)
    monkeypatch.setattr(milvus_backend.embedding_model, "encode", arbitrary_embedding)

    # Test searching entities with a query (list all).
    result = milvus_backend.search_entities(namespace_id="test_namespace", query="test query", limit=10)

    assert len(result) == 1
    assert result[0].id == "123"
    assert result[0].type == "fact"
    assert result[0].content == "Test content"

    # Test searching entities without a query (list all).
    result_2: list[RecordedEntity] = milvus_backend.search_entities(namespace_id="test_namespace", query=None)

    assert len(result_2) == 1
    assert result_2[0].id == "123"
    assert result_2[0].type == "fact"
    assert result_2[0].content == "Test content"

    # Test searching entities with filters.
    result_3 = milvus_backend.search_entities(namespace_id="test_namespace", query="test_query", filters={"type": "fact"}, limit=10)

    assert len(result_3) == 1
    assert result_3[0].id == "123"
    assert result_3[0].type == "fact"
    assert result_3[0].content == "Test content"


@pytest.mark.unit
def test_split_filters_skips_none_values(milvus_backend: MilvusEntityBackend):
    """Test _split_filters ignores None values while preserving schema/metadata routing."""
    schema_filters, metadata_filters = milvus_backend._split_filters(
        {
            "type": "trajectory",
            "created_at": None,
            "metadata.task_id": "123",
            "metadata.source_task_id": None,
            "task_id": "123",
            "source_span_id": None,
        }
    )

    assert schema_filters == {"type": "trajectory"}
    assert metadata_filters == {"task_id": "123"}


@pytest.mark.unit
@pytest.mark.parametrize("filter_value", [1700000000, "1700000000", 1700000000000, "1700000000000"])
def test_entity_matches_filter_normalizes_created_at(filter_value):
    entity = RecordedEntity(
        id="1",
        type="trajectory",
        content="message",
        metadata={},
        created_at=datetime.datetime.fromtimestamp(1700000000, datetime.UTC),
    )

    assert MilvusEntityBackend._entity_matches_filter(entity, {"created_at": filter_value}, {})


@pytest.mark.unit
def test_entity_matches_filter_created_at_rejects_non_numeric_filter():
    entity = RecordedEntity(
        id="1",
        type="trajectory",
        content="message",
        metadata={},
        created_at=datetime.datetime.fromtimestamp(1700000000, datetime.UTC),
    )

    assert not MilvusEntityBackend._entity_matches_filter(entity, {"created_at": "not-an-epoch"}, {})


@pytest.mark.unit
def test_search_entities_filters_metadata_in_python(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test metadata filtering is applied even if backend returns mixed records."""

    def query(collection_name, filter="", output_fields=None, timeout=None, ids=None, partition_names=None, **kwargs):
        now = int(datetime.datetime.now(datetime.UTC).timestamp())
        return [
            {
                "id": 1,
                "type": "trajectory",
                "content": "message one",
                "created_at": now,
                "metadata": {"task_id": "123"},
            },
            {
                "id": 2,
                "type": "guideline",
                "content": "guideline",
                "created_at": now,
                "metadata": {"source_task_id": "123"},
            },
            {
                "id": 3,
                "type": "trajectory",
                "content": "message two",
                "created_at": now,
                "metadata": {"task_id": "other"},
            },
        ]

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "query", query)

    result = milvus_backend.search_entities(
        namespace_id="test_namespace",
        query=None,
        filters={"type": "trajectory", "task_id": "123"},
        limit=100,
    )

    assert len(result) == 1
    assert result[0].id == "1"
    assert result[0].type == "trajectory"
    assert (result[0].metadata or {}).get("task_id") == "123"


@pytest.mark.unit
def test_search_entities_filters_in_database_before_limit(milvus_backend: MilvusEntityBackend, monkeypatch):
    """The engine receives the full predicate and only the requested limit."""

    def query(collection_name, filter="", output_fields=None, timeout=None, ids=None, partition_names=None, limit=10, **kwargs):
        now = int(datetime.datetime.now(datetime.UTC).timestamp())
        records = [
            {
                "id": i,
                "type": "trajectory",
                "content": f"trajectory {i}",
                "created_at": now,
                "metadata": {"task_id": "123"},
            }
            for i in range(1, 20)
        ]
        records.extend(
            [
                {
                    "id": 100 + i,
                    "type": "guideline",
                    "content": f"guideline {i}",
                    "created_at": now,
                    "metadata": {"source_task_id": "123"},
                }
                for i in range(1, 6)
            ]
        )
        assert filter == 'id > 0 and type == "guideline"'
        assert limit == 10
        return [record for record in records if record["type"] == "guideline"][:limit]

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "query", query)

    result = milvus_backend.search_entities(
        namespace_id="test_namespace",
        query=None,
        filters={"type": "guideline"},
        limit=10,
    )

    assert len(result) == 5
    assert all(entity.type == "guideline" for entity in result)


@pytest.mark.unit
def test_delete_entity_by_id(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test deleting an entity by ID."""
    delete = Mock()

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "delete", delete)

    milvus_backend.delete_entity_by_id(namespace_id="test_namespace", entity_id="12345")

    # Milvus uses integers for its IDs, so the backend converted it.
    delete.assert_called_once_with(collection_name="test_namespace", ids=[12345])


@pytest.mark.unit
def test_delete_entity_nonexistent_namespace(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Test deleting an entity from a non-existent namespace."""
    monkeypatch.setattr(milvus_backend.milvus, "has_collection", never_has_collection)

    with pytest.raises(NamespaceNotFoundException):
        milvus_backend.delete_entity_by_id(namespace_id="nonexistent_namespace", entity_id="12345")


# ── update_entity_metadata ────────────────────────────────────────────────────


@pytest.mark.unit
def test_update_entity_metadata_merges_and_returns(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Fetches via milvus.query, merges patch, upserts with partial_update, returns updated entity."""
    now_ts = int(datetime.datetime.now(datetime.UTC).timestamp())
    raw_entity = {
        "id": 42,
        "type": "guideline",
        "content": "be concise",
        "created_at": now_ts,
        "metadata": {"creation_mode": "manual"},
        "embedding": [0.1] * 384,
    }

    query = Mock(return_value=[raw_entity])
    upsert = Mock(return_value={"ids": [42]})
    flush = Mock()
    load = Mock()

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "query", query)
    monkeypatch.setattr(milvus_backend.milvus, "upsert", upsert)
    monkeypatch.setattr(milvus_backend.milvus, "flush", flush)
    monkeypatch.setattr(milvus_backend.milvus, "load_collection", load)
    monkeypatch.setattr(milvus_backend.embedding_model, "encode", arbitrary_embedding)

    result = milvus_backend.update_entity_metadata("test_namespace", "42", {"visibility": "public", "owner_id": "alice"})

    # query must use direct id filter, not search_entities fan-out
    query.assert_called_once_with(
        collection_name="test_namespace",
        filter="id == 42",
        output_fields=["id", "type", "content", "created_at", "metadata", "embedding"],
        limit=1,
        consistency_level="Strong",
    )

    # upsert must carry merged metadata
    upserted_data = upsert.call_args[1]["data"]
    assert upserted_data["metadata"]["creation_mode"] == "manual"
    assert upserted_data["metadata"]["visibility"] == "public"
    assert upserted_data["metadata"]["owner_id"] == "alice"

    assert result.metadata["visibility"] == "public"
    assert result.metadata["creation_mode"] == "manual"


@pytest.mark.unit
def test_update_entity_metadata_raises_for_missing_entity(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Raises EvolveException when milvus.query returns no results."""
    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "query", Mock(return_value=[]))

    with pytest.raises(EvolveException, match="not found"):
        milvus_backend.update_entity_metadata("test_namespace", "99", {"visibility": "public"})


@pytest.mark.unit
def test_update_entity_metadata_rejects_non_numeric_id(milvus_backend: MilvusEntityBackend):
    """Raises EvolveException immediately for non-numeric entity IDs."""
    with pytest.raises(EvolveException, match="must be numeric"):
        milvus_backend.update_entity_metadata("test_namespace", "not-an-id", {"visibility": "public"})


class ReleasedCollection:
    """Read surface of a collection opened by a fresh process: reads fail until it is loaded.

    Mirrors milvus-lite >= 3, which raises code=101 on query/search against a released collection.
    ``unloaded_state`` is what ``get_load_state`` reports before a Load; ``calls`` records each
    call with the collection it named, so a call against the wrong namespace shows up too.
    """

    def __init__(self, has_index: bool = True, loaded: bool = False, can_load: bool = True, unloaded_state: str = "NotLoad"):
        self.row = {
            "id": 42,
            "type": "guideline",
            "content": "paginate fully",
            "created_at": int(datetime.datetime.now(datetime.UTC).timestamp()),
            "metadata": {},
            "embedding": [0.1] * 384,
        }
        self.has_index = has_index
        self.loaded = loaded
        self.can_load = can_load
        self.unloaded_state = unloaded_state
        self.calls: list[tuple[str, str]] = []

    def install(self, backend: MilvusEntityBackend, monkeypatch) -> None:
        monkeypatch.setattr(backend.milvus, "has_collection", always_has_collection)
        monkeypatch.setattr(backend.embedding_model, "encode", arbitrary_embedding)
        for name in ("get_load_state", "list_indexes", "create_index", "load_collection", "query", "search", "upsert", "flush"):
            monkeypatch.setattr(backend.milvus, name, getattr(self, name))

    def actions(self) -> list[str]:
        """The calls that change server state, in order."""
        return [name for name, _ in self.calls if name in ("create_index", "load_collection")]

    def get_load_state(self, collection_name, **kwargs):
        from pymilvus.client.types import LoadState

        self.calls.append(("get_load_state", collection_name))
        return {"state": LoadState.Loaded if self.loaded else getattr(LoadState, self.unloaded_state)}

    def list_indexes(self, collection_name, **kwargs):
        self.calls.append(("list_indexes", collection_name))
        return ["embedding_auto_idx"] if self.has_index else []

    def create_index(self, collection_name, **kwargs):
        self.calls.append(("create_index", collection_name))
        self.has_index = True

    def load_collection(self, collection_name, **kwargs):
        from pymilvus.exceptions import MilvusException

        self.calls.append(("load_collection", collection_name))
        if not self.can_load:
            raise MilvusException(code=65535, message="PrivilegeLoad: permission deny")
        if not self.has_index:
            raise MilvusException(code=700, message="index not found")
        self.loaded = True

    def _read(self, collection_name):
        from pymilvus.exceptions import MilvusException

        self.calls.append(("read", collection_name))
        if not self.loaded:
            raise MilvusException(code=101, message="Collection is in state 'released'; call load() before search/get/query")
        return [dict(self.row)]

    def query(self, collection_name, **kwargs):
        return self._read(collection_name)

    def search(self, collection_name, **kwargs):
        # The engine nests output fields under "entity"; it never flattens them.
        return [
            [{"id": r["id"], "distance": 0.0, "entity": {k: v for k, v in r.items() if k != "id"}} for r in self._read(collection_name)]
        ]

    def upsert(self, **kwargs):
        return {"ids": [42]}

    def flush(self, *args, **kwargs):
        pass


@pytest.mark.unit
@pytest.mark.parametrize("query", [None, "pagination"])
def test_search_entities_loads_released_collection(milvus_backend: MilvusEntityBackend, monkeypatch, query):
    """Listing and vector search both work on a namespace this process has not written to (#343)."""
    collection = ReleasedCollection()
    collection.install(milvus_backend, monkeypatch)

    result = milvus_backend.search_entities("test_namespace", query=query)

    assert [entity.content for entity in result] == ["paginate fully"]
    assert collection.actions() == ["load_collection"]
    assert {name for _, name in collection.calls} == {"test_namespace"}


@pytest.mark.unit
@pytest.mark.parametrize("state", ["Loading", "NotLoad"])
def test_search_entities_loads_collection_unless_fully_loaded(milvus_backend: MilvusEntityBackend, monkeypatch, state):
    """Only LoadState.Loaded may skip the Load: a Loading collection still rejects reads (code=101)."""
    collection = ReleasedCollection(unloaded_state=state)
    collection.install(milvus_backend, monkeypatch)

    result = milvus_backend.search_entities("test_namespace", query=None)

    assert [entity.content for entity in result] == ["paginate fully"]
    assert collection.actions() == ["load_collection"]


@pytest.mark.unit
def test_update_entity_metadata_loads_released_collection(milvus_backend: MilvusEntityBackend, monkeypatch):
    """The read inside a metadata patch works on a namespace this process has not written to (#343)."""
    collection = ReleasedCollection()
    collection.install(milvus_backend, monkeypatch)

    result = milvus_backend.update_entity_metadata("test_namespace", "42", {"visibility": "public"})

    assert result.metadata["visibility"] == "public"


@pytest.mark.unit
def test_search_entities_creates_missing_index_before_loading_on_milvus_server(milvus_backend: MilvusEntityBackend, monkeypatch):
    """A Milvus server reports a collection with no index as not loaded, and refuses to load it.

    Creating the index loads the collection, so there is exactly one Load. (milvus-lite
    never reports this state; see the test below for what it does instead.)
    """
    collection = ReleasedCollection(has_index=False)
    collection.install(milvus_backend, monkeypatch)

    result = milvus_backend.search_entities("test_namespace", query=None)

    assert [entity.content for entity in result] == ["paginate fully"]
    assert collection.actions() == ["create_index", "load_collection"]


@pytest.mark.unit
def test_search_entities_creates_missing_index_on_a_loaded_lite_collection(milvus_backend: MilvusEntityBackend, monkeypatch):
    """milvus-lite reports a collection with no index as loaded, and 3.x searches it by brute force.

    Nothing then fails, so the "index not found" retry never fires; the index has to be
    ensured even when the collection is already loaded, or the namespace never gets one.
    """
    collection = ReleasedCollection(has_index=False, loaded=True)
    collection.install(milvus_backend, monkeypatch)

    result = milvus_backend.search_entities("test_namespace", query="pagination")

    assert [entity.content for entity in result] == ["paginate fully"]
    assert collection.actions() == ["create_index", "load_collection"]


@pytest.mark.unit
@pytest.mark.parametrize("query", [None, "pagination"])
def test_search_entities_skips_load_when_already_loaded(milvus_backend: MilvusEntityBackend, monkeypatch, query):
    """Read-only credentials lack the Load privilege, so a loaded collection is read without a Load request."""
    collection = ReleasedCollection(loaded=True)
    collection.install(milvus_backend, monkeypatch)

    result = milvus_backend.search_entities("test_namespace", query=query)

    assert [entity.content for entity in result] == ["paginate fully"]
    assert collection.actions() == []


@pytest.mark.unit
def test_search_entities_propagates_a_denied_load(milvus_backend: MilvusEntityBackend, monkeypatch):
    """A collection that is not loaded, and a client that may not load it: the Load error surfaces as is."""
    from pymilvus.exceptions import MilvusException

    collection = ReleasedCollection(can_load=False)
    collection.install(milvus_backend, monkeypatch)

    with pytest.raises(MilvusException, match="permission deny"):
        milvus_backend.search_entities("test_namespace", query=None)
    assert milvus_backend._loaded == set()


@pytest.mark.unit
def test_load_state_is_probed_once_per_namespace(milvus_backend: MilvusEntityBackend, monkeypatch):
    """Nothing in Evolve releases a collection, so once loaded, later reads skip the probe."""
    collection = ReleasedCollection()
    collection.install(milvus_backend, monkeypatch)

    milvus_backend.search_entities("test_namespace", query=None)
    milvus_backend.search_entities("test_namespace", query="pagination")
    milvus_backend.update_entity_metadata("test_namespace", "42", {"visibility": "public"})

    assert [name for name, _ in collection.calls].count("get_load_state") == 1


@pytest.mark.unit
def test_deleting_a_namespace_forgets_its_load_state(milvus_backend: MilvusEntityBackend, db_manager, monkeypatch):
    """A namespace dropped and recreated under the same id is a new, unloaded collection."""
    collection = ReleasedCollection()
    collection.install(milvus_backend, monkeypatch)
    milvus_backend.search_entities("test_namespace", query=None)
    monkeypatch.setattr(milvus_backend.milvus, "drop_collection", Mock())
    monkeypatch.setattr("altk_evolve.db.namespace_store.SQLiteManager", Mock(return_value=db_manager))

    milvus_backend._delete_namespace_impl("test_namespace")

    assert "test_namespace" not in milvus_backend._loaded


@pytest.mark.unit
def test_search_entities_reports_a_namespace_dropped_after_validation(milvus_backend: MilvusEntityBackend, monkeypatch):
    """get_load_state reports a missing collection as NotExist without raising; that is a missing namespace."""
    collection = ReleasedCollection(unloaded_state="NotExist")
    collection.install(milvus_backend, monkeypatch)

    with pytest.raises(NamespaceNotFoundException):
        milvus_backend.search_entities("test_namespace", query=None)


@pytest.mark.unit
def test_search_entities_reads_when_load_state_is_unavailable(milvus_backend: MilvusEntityBackend, monkeypatch):
    """If the probe itself fails, the read goes ahead and decides; the namespace is not memoized."""
    from pymilvus.exceptions import MilvusException

    collection = ReleasedCollection(loaded=True)
    collection.install(milvus_backend, monkeypatch)
    monkeypatch.setattr(
        milvus_backend.milvus,
        "get_load_state",
        Mock(side_effect=MilvusException(code=65535, message="PrivilegeGetLoadState: permission deny")),
    )

    result = milvus_backend.search_entities("test_namespace", query=None)

    assert [entity.content for entity in result] == ["paginate fully"]
    assert collection.actions() == []
    assert milvus_backend._loaded == set()


@pytest.mark.unit
def test_parse_milvus_entity_accepts_epoch_zero_created_at():
    parsed = parse_milvus_entity(
        {
            "id": 1,
            "type": "fact",
            "content": "Test content",
            "created_at": 0,
            "metadata": {},
        }
    )

    assert parsed.created_at == datetime.datetime.fromtimestamp(0, datetime.UTC)


@pytest.mark.unit
@pytest.mark.parametrize("event", ["UPDATE", "DELETE"])
def test_nonatomic_milvus_writes_do_not_require_a_bounded_scan(milvus_backend, monkeypatch, event):
    seed = RecordedEntity(id="1201", type="note", content="seed", metadata={}, created_at=datetime.datetime.now(datetime.UTC))
    monkeypatch.setattr(milvus_backend, "_validate_namespace", lambda ns: None)
    monkeypatch.setattr(milvus_backend, "_search_entities_impl", lambda *a, **kw: [seed])
    monkeypatch.setattr(
        milvus_backend, "scan_entities", Mock(side_effect=AssertionError("non-atomic backend cannot validate a CAS snapshot"))
    )
    monkeypatch.setattr(
        "altk_evolve.llm.conflict_resolution.conflict_resolution.resolve_conflicts",
        lambda *a, **kw: [
            EntityUpdate(id="1201", type="note", content="replacement", event=event),
            EntityUpdate(id=a[1][0].id, type="note", content="addition", event="ADD"),
        ],
    )
    write = Mock()
    monkeypatch.setattr(milvus_backend, "_update_entity" if event == "UPDATE" else "_delete_entity", write)
    monkeypatch.setattr(milvus_backend, "_add_entity", lambda *a, **kw: "1202")
    results = milvus_backend.update_entities("ns", [Entity(type="note", content="incoming")])
    assert [r.event for r in results] == [event, "ADD"]
    write.assert_called_once()


@pytest.mark.unit
def test_missing_policy_snapshot_cannot_reach_delete(milvus_backend, monkeypatch):
    delete = Mock()
    dispatch = Mock()
    monkeypatch.setattr("altk_evolve.backend.base.hooks_active", lambda _: True)
    monkeypatch.setattr("altk_evolve.backend.base.dispatch_memory_pre_delete", dispatch)
    monkeypatch.setattr(milvus_backend, "_search_entities_impl", lambda *a, **kw: [])
    monkeypatch.setattr(milvus_backend, "_delete_entity_by_id_impl", delete)
    with pytest.raises(EvolveException, match="cannot evaluate deletion policy"):
        milvus_backend.delete_entity_by_id("test_namespace", "1201")
    delete.assert_not_called()
    dispatch.assert_not_called()


@pytest.mark.unit
def test_engine_read_failure_is_not_an_empty_result(milvus_backend, monkeypatch):
    from pymilvus.exceptions import MilvusException

    monkeypatch.setattr(milvus_backend.milvus, "has_collection", always_has_collection)
    monkeypatch.setattr(milvus_backend.milvus, "query", Mock(side_effect=MilvusException(message="HasRawData")))
    with pytest.raises(MilvusException):
        milvus_backend.scan_entities("test_namespace")


@pytest.mark.unit
def test_metadata_lock_coordinates_other_processes(milvus_backend):
    import subprocess
    import sys

    program = "import sqlite3,sys; c=sqlite3.connect(sys.argv[1], timeout=0); c.execute('BEGIN IMMEDIATE'); c.close()"
    command = [sys.executable, "-c", program, milvus_backend.sqlite_uri]
    with milvus_backend._metadata_write():
        blocked = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert blocked.returncode != 0
        assert "database is locked" in blocked.stderr
    released = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert released.returncode == 0, released.stderr


@pytest.mark.unit
@pytest.mark.parametrize("change", ["sources", "legal_hold", "last_accessed"])
def test_reaffirmation_checks_current_metadata_under_write_lock(milvus_backend, monkeypatch, change):
    from contextlib import contextmanager

    raw = {
        "id": 1,
        "type": "fact",
        "content": "seed",
        "created_at": 100,
        "embedding": [0.1] * 384,
        "metadata": {"sources": [{"conversation_id": "original"}], "legal_hold": False, "last_accessed": "old"},
    }
    expected = parse_milvus_entity(raw)
    current = {
        **raw,
        "metadata": {
            **raw["metadata"],
            change: {"sources": [{"conversation_id": "concurrent"}], "legal_hold": True, "last_accessed": "new"}[change],
        },
    }
    locked = False

    @contextmanager
    def lock():
        nonlocal locked
        locked = True
        try:
            yield
        finally:
            locked = False

    def query(**kwargs):
        assert locked
        return [current]

    write = Mock()
    monkeypatch.setattr(milvus_backend, "_metadata_write", lock)
    monkeypatch.setattr(milvus_backend, "_validate_namespace", lambda _: None)
    monkeypatch.setattr(milvus_backend.milvus, "query", query)
    monkeypatch.setattr(milvus_backend.milvus, "upsert", write)
    monkeypatch.setattr(milvus_backend, "_post_update", lambda _: None)
    patch_metadata = {**expected.metadata, "sources": [{"conversation_id": "incoming"}]}
    if change == "last_accessed":
        milvus_backend._reaffirm_entity("n", "1", patch_metadata, expected)
        assert write.call_args.kwargs["data"]["metadata"]["last_accessed"] == "new"
    else:
        with pytest.raises(EvolveException, match="changed during provenance"):
            milvus_backend._reaffirm_entity("n", "1", patch_metadata, expected)
        write.assert_not_called()
