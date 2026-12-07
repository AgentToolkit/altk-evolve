"""Real entity backend integration; separate replica directories, deterministic embeddings."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from altk_evolve.config.evolve import EvolveConfig
from altk_evolve.config.postgres import PostgresDBSettings
from altk_evolve.db.namespace_store import PostgresNamespaceStore
from altk_evolve.frontend.client.evolve_client import EvolveClient
from altk_evolve.schema.exceptions import NamespaceAlreadyExistsException, NamespaceNotFoundException

pytestmark = pytest.mark.e2e


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    dsn = os.environ.get("EVOLVE_TEST_SCHEDULE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set EVOLVE_TEST_SCHEDULE_POSTGRES_DSN to disposable pgvector")
    from psycopg.conninfo import conninfo_to_dict

    class Embeddings:
        def get_sentence_embedding_dimension(self):
            return 3

        def encode(self, value):
            return np.array([1.0, 0.0, 0.0])

    monkeypatch.setattr("altk_evolve.backend.postgres.get_embedding_model", lambda _: Embeddings())
    settings = PostgresDBSettings(**conninfo_to_dict(dsn))
    config = EvolveConfig(backend="postgres", settings=settings)
    first = EvolveClient(config, namespace_store=PostgresNamespaceStore.from_settings(settings))
    second = EvolveClient(config, namespace_store=PostgresNamespaceStore.from_settings(settings))
    namespace = "shared_" + uuid.uuid4().hex
    try:
        yield first, second, namespace
    finally:
        first.delete_namespace(namespace)
        first.backend.close()
        second.backend.close()


def test_independent_local_paths_see_same_namespace(replicas, tmp_path, monkeypatch):
    first, second, namespace = replicas
    monkeypatch.setenv("EVOLVE_SQLITE_PATH", str(tmp_path / "first.sqlite"))
    first.create_namespace(namespace)
    monkeypatch.setenv("EVOLVE_SQLITE_PATH", str(tmp_path / "second.sqlite"))
    assert second.get_namespace_details(namespace).id == namespace
    assert namespace in [n.id for n in second.search_namespaces(1000)]
    assert not (tmp_path / "first.sqlite").exists()
    assert not (tmp_path / "second.sqlite").exists()
    second.delete_namespace(namespace)
    with pytest.raises(NamespaceNotFoundException):
        first.get_namespace_details(namespace)


def test_concurrent_replica_namespace_creation(replicas):
    first, second, namespace = replicas

    def create(client):
        try:
            return client.create_namespace(namespace).id
        except NamespaceAlreadyExistsException:
            return "already-exists"

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(create, (first, second)))
    assert sorted(result) == sorted([namespace, "already-exists"])
    assert first.get_namespace_details(namespace).created_at == second.get_namespace_details(namespace).created_at


def test_switch_to_shared_metadata_does_not_adopt_existing_data(replicas, tmp_path, monkeypatch):
    from altk_evolve.db.namespace_store import NamespaceMetadataMigrationRequired

    first, _, namespace = replicas
    monkeypatch.setenv("EVOLVE_SQLITE_PATH", str(tmp_path / "legacy.sqlite"))
    legacy = EvolveClient(first.config)
    try:
        legacy.create_namespace(namespace)
        with pytest.raises(NamespaceMetadataMigrationRequired):
            first.ensure_namespace(namespace)
        assert first.namespace_exists(namespace) is False
        assert legacy.get_namespace_details(namespace).id == namespace
    finally:
        legacy.backend.close()


def test_fresh_process_discovers_namespace_without_local_catalog(replicas, tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    first, _, namespace = replicas
    first.create_namespace(namespace)
    program = """
import os
import numpy as np
from unittest.mock import patch
from psycopg.conninfo import conninfo_to_dict
from altk_evolve.config.evolve import EvolveConfig
from altk_evolve.config.postgres import PostgresDBSettings
from altk_evolve.db.namespace_store import PostgresNamespaceStore
from altk_evolve.frontend.client.evolve_client import EvolveClient
class Embeddings:
    def get_sentence_embedding_dimension(self): return 3
    def encode(self, text): return np.array([1.0, 0.0, 0.0])
settings = PostgresDBSettings(**conninfo_to_dict(os.environ['EVOLVE_TEST_SCHEDULE_POSTGRES_DSN']))
with patch('altk_evolve.backend.postgres.get_embedding_model', return_value=Embeddings()):
    client = EvolveClient(EvolveConfig(backend='postgres', settings=settings), namespace_store=PostgresNamespaceStore.from_settings(settings))
    try:
        print(client.get_namespace_details(os.environ['TEST_NAMESPACE']).id)
    finally:
        client.backend.close()
"""
    env = {
        **os.environ,
        "TEST_NAMESPACE": namespace,
        "EVOLVE_SQLITE_PATH": str(tmp_path / "child.sqlite"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    result = subprocess.run([sys.executable, "-c", program], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == namespace
    assert not (tmp_path / "child.sqlite").exists()
