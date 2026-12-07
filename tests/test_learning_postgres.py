"""Real PostgreSQL transactions, independent clients and deterministic processors."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import uuid

import numpy as np
import pytest
from pydantic import BaseModel

from altk_evolve.config.evolve import EvolveConfig
from altk_evolve.config.postgres import PostgresDBSettings
from altk_evolve.frontend.client.evolve_client import EvolveClient
from altk_evolve.learning import (
    LearningService,
    LearningScope,
    PostgresLearningStore,
    LearningConflict,
    LearningNotFound,
    LearningForbidden,
    LostClaim,
)
from altk_evolve.learning.service import _ClaimGuard
from altk_evolve.processing import ProcessingManager, ProcessorRegistry, ProcessorResult
from altk_evolve.schema.core import Entity

pytestmark = pytest.mark.e2e


class EchoConfig(BaseModel):
    text: str = "learned claim"


class Echo:
    id, version, api_version, config_model = "tests.learning.echo", "1", 1, EchoConfig

    @classmethod
    def from_config(cls, config):
        instance = cls()
        instance.config = config
        return instance

    def process(self, trajectory, *, context):
        return ProcessorResult(entities=[Entity(type="fact", content=self.config.text)])


def submission(identity="delivery", **changes):
    result = {
        "submission_id": identity,
        "trajectory": {
            "messages": [{"role": "user", "content": "private raw text"}],
            "batch": {"scope": "forged", "source": "source", "conversation_id": "conversation", "batch_id": "event", "revision": "1"},
        },
        "processing_profile": {"id": "learning"},
        "evidence": {
            "source_id": "source",
            "conversation_id": "conversation",
            "event_ids": ["event"],
            "source_revision": "1",
            "content_digest": "a" * 64,
            "source_ref": "source:record",
        },
    }
    result.update(changes)
    return result


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo, conninfo_to_dict

    dsn = os.environ.get("EVOLVE_LEARNING_TEST_DSN")
    if not dsn:
        pytest.skip("Set EVOLVE_LEARNING_TEST_DSN to a disposable PostgreSQL admin database")
    database = "learning_test_" + uuid.uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    target = make_conninfo(dsn, dbname=database)
    monkeypatch.setenv("EVOLVE_SQLITE_PATH", str(tmp_path / "metadata.sqlite"))
    monkeypatch.setenv("EVOLVE_HOOKS_CONFIG", "")

    class Embeddings:
        def get_sentence_embedding_dimension(self):
            return 3

        def encode(self, text):
            return np.array([1.0, 0.0, 0.0])

    monkeypatch.setattr("altk_evolve.backend.postgres.get_embedding_model", lambda _: Embeddings())
    settings = PostgresDBSettings(_env_file=None, **conninfo_to_dict(target))
    config = EvolveConfig(_env_file=None, backend="postgres", settings=settings)
    clients = []

    def factory(scope):
        registry = ProcessorRegistry()
        registry.register(Echo)
        client = EvolveClient(config)
        client._processing = ProcessingManager(registry=registry, repository=client.backend.profile_repository())
        clients.append(client)
        return client

    scope = LearningScope("tenant", "memories", "alice", "application")
    initial = factory(scope)
    initial.create_namespace(scope.namespace_id)
    initial.processing.put("learning", {"processors": [{"id": "facts", "plugin": Echo.id, "config": {}}]}, expected_revision=0)
    store = PostgresLearningStore(lambda: psycopg.connect(target))
    service = LearningService(store, factory, allowed_profiles={"learning"})
    try:
        yield service, store, scope, factory, initial
    finally:
        for client in clients:
            client.backend.close()
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_concurrent_acceptance_profile_pin_and_scope(runtime):
    service, store, scope, factory, client = runtime
    with ThreadPoolExecutor(4) as pool:
        receipts = list(pool.map(lambda _: service.submit(scope, submission()), range(4)))
    assert len({r.job_id for r in receipts}) == 1
    assert sum(not r.deduplicated for r in receipts) == 1
    assert receipts[0].batch.scope == scope.key
    client.processing.put(
        "learning", {"processors": [{"id": "facts", "plugin": Echo.id, "config": {"text": "changed"}}]}, expected_revision=1
    )
    assert service.submit(scope, submission()).profile_revision == 1
    changed = submission()
    changed["trajectory"]["messages"][0]["content"] = "changed raw input"
    with pytest.raises(LearningConflict):
        service.submit(scope, changed)
    bob = replace(scope, subject_id="bob")
    with pytest.raises(LearningNotFound):
        service.get(bob, receipts[0].job_id)
    assert service.list(bob) == []
    other = service.submit(bob, submission())
    assert other.job_id != receipts[0].job_id
    with pytest.raises(LearningForbidden):
        service.submit(scope, submission(processing_profile={"id": "secret-profile"}))


def test_run_commits_pending_output_and_no_raw_receipt(runtime):
    service, store, scope, factory, client = runtime
    receipt = service.submit(scope, submission())
    result = service.run_once("worker", client=client)
    assert result.status == "succeeded"
    assert result.completed_processors == ["facts"]
    assert result.result_refs and result.result_status == "pending_evidence"
    assert "private raw text" not in result.model_dump_json()
    assert client.backend.search_entities(scope.namespace_id) == []
    records = client.backend.scan_entities(scope.namespace_id)
    assert len(records) == 1 and records[0].metadata["learning"]["verification"] == "pending"
    assert records[0].metadata["user_id"] == "alice"
    assert service.submit(scope, submission()).job_id == receipt.job_id
    assert service.run_once("another") is None
    assert not client.backend.conn.closed  # borrowed clients are host-owned


def test_takeover_rejects_old_worker_at_actual_commit(runtime):
    service, store, scope, factory, client = runtime
    service.submit(scope, submission())
    old = store.claim("old", lease_seconds=60)
    plan = client.processing.resolve("learning")
    from altk_evolve.learning import LearningSubmission

    trajectory = LearningSubmission.model_validate(old.payload).trajectory
    generated = client.processing.generate(trajectory, plan=plan)
    with store.transaction() as conn:
        conn.execute("UPDATE evolve_learning_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s", (old.job_id,))
    newer = store.claim("new", lease_seconds=60)
    assert newer.epoch > old.epoch
    with pytest.raises(LostClaim):
        client.processing.persist(generated, client=client, namespace_id=scope.namespace_id, commit_guard=_ClaimGuard(store, old))
    assert client.backend.scan_entities(scope.namespace_id) == []
    service.execute_claim(newer, factory(scope))
    assert len(client.backend.scan_entities(scope.namespace_id)) == 1
    with pytest.raises(LostClaim):
        service.execute_claim(old, client)  # duplicate checkpoint/alias writes fenced too


def test_cancel_fences_prepared_result_and_is_scoped(runtime):
    service, store, scope, factory, client = runtime
    receipt = service.submit(scope, submission())
    claim = store.claim("worker", lease_seconds=60)
    current = service.get(scope, receipt.job_id)
    with pytest.raises(LearningNotFound):
        service.cancel(replace(scope, subject_id="bob"), receipt.job_id, current.revision)
    assert service.cancel(scope, receipt.job_id, current.revision).status == "cancelled"
    with pytest.raises(LostClaim):
        service.execute_claim(claim, client)
    assert client.backend.scan_entities(scope.namespace_id) == []


def test_crash_after_processor_commit_recovers_without_duplicate(runtime, monkeypatch):
    service, store, scope, factory, client = runtime
    service.submit(scope, submission())
    claim = store.claim("old", lease_seconds=60)
    original = client.processing.persist

    def committed_then_crash(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("simulated death after committed processor")

    monkeypatch.setattr(client.processing, "persist", committed_then_crash)
    with pytest.raises(RuntimeError):
        service.execute_claim(claim, client)
    assert len(client.backend.scan_entities(scope.namespace_id)) == 1
    assert store.get(scope, claim.job_id).completed_processors == ["facts"]
    with store.transaction() as conn:
        conn.execute("UPDATE evolve_learning_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s", (claim.job_id,))
    recovered = service.run_once("replacement")
    assert recovered.status == "succeeded"
    assert len(client.backend.scan_entities(scope.namespace_id)) == 1


def test_expiry_physically_purges_snapshot_and_fences_worker(runtime):
    service, store, scope, factory, client = runtime
    receipt = service.submit(scope, submission())
    claim = store.claim("old", lease_seconds=60)
    with store.transaction() as conn:
        conn.execute(
            "UPDATE evolve_learning_jobs SET input_expires_at=clock_timestamp()-interval '1 second' WHERE job_id=%s", (receipt.job_id,)
        )
    assert store.purge_expired() == 1
    result = service.get(scope, receipt.job_id)
    assert result.status == "expired"
    assert result.evidence.source_ref == "source:record"
    assert result.evidence.event_ids == ["event"]
    with store.transaction() as conn:
        row = conn.execute("SELECT payload FROM evolve_learning_jobs WHERE job_id=%s", (receipt.job_id,)).fetchone()
        assert row["payload"] is None
    with pytest.raises(LostClaim):
        service.execute_claim(claim, client)
    with pytest.raises(LearningConflict):
        service.retry(scope, receipt.job_id, result.revision)
    assert service.submit(scope, submission()).deduplicated


def test_failed_processing_is_sanitized_and_retry_is_explicit(runtime, monkeypatch):
    service, store, scope, factory, client = runtime
    service.submit(scope, submission())
    original = Echo.process

    def broken(*args, **kwargs):
        raise ValueError("private raw text provider credential")

    monkeypatch.setattr(Echo, "process", broken)
    failed = service.run_once("worker", client=client)
    assert failed.status == "failed" and failed.error_code == "processing_failed"
    assert "credential" not in failed.model_dump_json()
    monkeypatch.setattr(Echo, "process", original)
    service.retry(scope, failed.job_id, failed.revision)
    assert service.run_once("recovered", client=client).status == "succeeded"


def test_pending_candidates_never_reconcile_verified_memories(runtime, monkeypatch):
    service, store, scope, factory, client = runtime
    client.backend.update_entities(
        scope.namespace_id,
        [Entity(type="fact", content="existing verified", metadata={"learning": {"verification": "verified"}, "user_id": "alice"})],
        enable_conflict_resolution=False,
    )
    old = client.backend.scan_entities(scope.namespace_id)[0]

    def wants_reconciliation(self, trajectory, *, context):
        return ProcessorResult(
            entities=[
                Entity(type="fact", content="replace old", metadata={"owner_id": "bob", "agent_id": "other", "visibility": "public"})
            ],
            enable_conflict_resolution=True,
        )

    monkeypatch.setattr(Echo, "process", wants_reconciliation)
    service.submit(scope, submission())
    assert service.run_once("worker", client=client).status == "succeeded"
    all_records = client.backend.scan_entities(scope.namespace_id)
    assert len(all_records) == 2
    assert next(entity for entity in all_records if entity.id == old.id).content == "existing verified"
    candidate = next(entity for entity in all_records if entity.id != old.id)
    assert candidate.metadata["owner_id"] == "alice"
    assert candidate.metadata["agent_id"] == "application"
    assert candidate.metadata["visibility"] == "private"
    assert [entity.id for entity in client.backend.search_entities(scope.namespace_id)] == [old.id]


def test_bounded_transient_retries_exhaust_without_unbounded_generation(runtime, monkeypatch):
    import psycopg

    service, store, scope, factory, client = runtime
    service.submit(scope, submission())

    def temporarily_unavailable(*args, **kwargs):
        raise psycopg.OperationalError("synthetic unavailable")

    monkeypatch.setattr(Echo, "process", temporarily_unavailable)
    for attempt in range(1, 4):
        result = service.run_once("worker", client=client)
        assert result.attempts == attempt
        assert result.status == ("retry_wait" if attempt < 3 else "failed")
        with store.transaction() as conn:
            conn.execute("UPDATE evolve_learning_jobs SET next_at=clock_timestamp()-interval '1 second' WHERE job_id=%s", (result.job_id,))
    assert service.run_once("worker", client=client) is None
    assert client.backend.scan_entities(scope.namespace_id) == []


def test_pending_candidates_are_hidden_from_native_mcp_reads(runtime):
    import json
    from altk_evolve.frontend.services.context import use_client
    from altk_evolve.frontend.mcp import mcp_server

    service, store, scope, factory, client = runtime
    for kind in ("fact", "guideline"):
        client.backend.update_entities(
            scope.namespace_id,
            [Entity(type=kind, content="CANDIDATE MUST NOT SERVE", metadata={"user_id": "alice", "learning": {"verification": "pending"}})],
            enable_conflict_resolution=False,
        )
    with use_client(client):
        assert "CANDIDATE MUST NOT SERVE" not in mcp_server.get_guidelines("task", namespace_id=scope.namespace_id)
        assert json.loads(mcp_server.retrieve_user_facts("alice", namespace_id=scope.namespace_id))["matched_count"] == 0
    assert len(client.backend.scan_entities(scope.namespace_id)) == 2


def test_claim_is_exclusive_across_independent_processes(runtime):
    import subprocess
    import sys
    from psycopg.conninfo import make_conninfo

    service, store, scope, factory, client = runtime
    receipt = service.submit(scope, submission())
    with store.connect() as connection:
        dsn = make_conninfo(connection.info.dsn, password=connection.info.password)
    env = os.environ.copy()
    env["LEARNING_CHILD_DSN"] = dsn
    code = """import os,uuid,psycopg
from altk_evolve.learning import PostgresLearningStore
store=PostgresLearningStore(lambda:psycopg.connect(os.environ['LEARNING_CHILD_DSN']))
claim=store.claim(str(uuid.uuid4()),lease_seconds=60)
print(claim.job_id if claim else 'none')
"""
    processes = [
        subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)
    ]
    outcomes = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, "Child claim process failed"
        outcomes.append(stdout.strip())
    assert sorted(outcomes) == sorted([receipt.job_id, "none"])


def test_two_processors_recover_only_missing_contribution(runtime, monkeypatch):
    service, store, scope, factory, client = runtime
    client.processing.put(
        "learning",
        {
            "processors": [
                {"id": "one", "plugin": Echo.id, "config": {"text": "first"}},
                {"id": "two", "plugin": Echo.id, "config": {"text": "second"}},
            ]
        },
        expected_revision=1,
    )
    service.submit(scope, submission())
    claim = store.claim("old", lease_seconds=60)
    original = client.backend.commit_prepared
    count = 0

    def crash_between_processors(*args, **kwargs):
        nonlocal count
        result = original(*args, **kwargs)
        count += 1
        if count == 1:
            raise RuntimeError("stopped between processors")
        return result

    monkeypatch.setattr(client.backend, "commit_prepared", crash_between_processors)
    with pytest.raises(RuntimeError):
        service.execute_claim(claim, client)
    assert store.get(scope, claim.job_id).completed_processors == ["one"]
    with store.transaction() as conn:
        conn.execute("UPDATE evolve_learning_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s", (claim.job_id,))
    recovered = service.run_once("replacement")
    assert recovered.status == "succeeded"
    assert recovered.completed_processors == ["one", "two"]
    assert len(client.backend.scan_entities(scope.namespace_id)) == 2


@pytest.mark.parametrize("query", [None, "memory"])
def test_pending_candidates_do_not_consume_public_query_limit(runtime, query):
    service, store, scope, factory, client = runtime
    for text in ("candidate1", "candidate2", "candidate3"):
        client.backend.update_entities(
            scope.namespace_id,
            [Entity(type="fact", content=text, metadata={"learning": {"verification": "pending"}})],
            enable_conflict_resolution=False,
        )
    client.backend.update_entities(
        scope.namespace_id,
        [Entity(type="fact", content="verified behind candidates", metadata={"learning": {"verification": "verified"}})],
        enable_conflict_resolution=False,
    )
    records = client.backend.search_entities(scope.namespace_id, query=query, limit=1)
    assert len(records) == 1 and records[0].content == "verified behind candidates"
    assert len(client.backend.scan_entities(scope.namespace_id)) == 4


def test_contribution_identity_retains_receipt_and_secondary_deliveries(runtime):
    service, store, scope, factory, client = runtime
    first = service.submit(scope, submission(), client=client)
    completed = service.run_once("worker", client=client)
    client.processing.put(
        "learning", {"processors": [{"id": "facts", "plugin": Echo.id, "config": {"text": "new plan"}}]}, expected_revision=1
    )
    second = service.submit(scope, submission("second", processing_profile={"id": "learning", "revision": 2}), client=client)
    assert second.job_id == first.job_id
    assert second.profile_revision == 1 and second.deduplicated
    assert second.result_refs == completed.result_refs and second.status == "succeeded"
    changed = submission("second")
    changed["trajectory"]["batch"]["revision"] = "2"
    changed["evidence"]["source_revision"] = "2"
    with pytest.raises(LearningConflict):
        service.submit(scope, changed, client=client)
    changed["submission_id"] = "third"
    assert service.submit(scope, changed, client=client).job_id != first.job_id
    assert len(service.list(scope)) == 2


@pytest.mark.parametrize("field", ["messages", "evidence"])
def test_changed_contribution_rejected_even_with_new_delivery(runtime, field):
    service, store, scope, factory, client = runtime
    service.submit(scope, submission(), client=client)
    changed = submission("new-delivery")
    if field == "messages":
        changed["trajectory"]["messages"][0]["content"] = "changed"
    else:
        changed["evidence"]["content_digest"] = "b" * 64
    with pytest.raises(LearningConflict):
        service.submit(scope, changed, client=client)
    assert len(service.list(scope)) == 1


@pytest.mark.parametrize("changed", [False, True])
def test_concurrent_deliveries_bind_one_contribution(runtime, changed):
    service, store, scope, factory, client = runtime
    requests = [submission("delivery-a"), submission("delivery-b")]
    if changed:
        requests[1]["trajectory"]["messages"][0]["content"] = "different"
    from threading import Barrier

    barrier = Barrier(2)

    def submit(request):
        barrier.wait()
        try:
            return service.submit(scope, request)
        except LearningConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, requests))
    assert sum(result is None for result in results) == int(changed)
    accepted = [result for result in results if result is not None]
    assert len({result.job_id for result in accepted}) == 1
    assert sum(not result.deduplicated for result in accepted) == 1
    assert len(service.list(scope)) == 1


def test_contribution_binding_survives_input_purge(runtime):
    service, store, scope, factory, client = runtime
    first = service.submit(scope, submission(), client=client)
    with store.transaction() as conn:
        conn.execute("UPDATE evolve_learning_jobs SET input_expires_at=clock_timestamp()-interval '1 second'")
    store.purge_expired()
    duplicate = service.submit(scope, submission("after-expiry"), client=client)
    assert duplicate.job_id == first.job_id and duplicate.status == "expired"
    changed = submission("changed-after-expiry")
    changed["trajectory"]["messages"][0]["content"] = "changed"
    with pytest.raises(LearningConflict):
        service.submit(scope, changed, client=client)


def test_unbound_preview_jobs_require_explicit_migration(runtime):
    service, store, scope, factory, client = runtime
    service.submit(scope, submission(), client=client)
    with store.transaction() as conn:
        conn.execute("DELETE FROM evolve_learning_deliveries")
        conn.execute("DELETE FROM evolve_learning_contributions")
    with pytest.raises(LearningConflict, match="migration"):
        PostgresLearningStore(store.connect)


@pytest.mark.parametrize("alias_field,alias_value", [("aliases", ["another-event"]), ("alias_revisions", {"another-event": "1"})])
def test_durable_transport_rejects_aliases(runtime, alias_field, alias_value):
    from pydantic import ValidationError

    service, store, scope, factory, client = runtime
    request = submission()
    request["trajectory"]["batch"][alias_field] = alias_value
    with pytest.raises(ValidationError, match="aliases"):
        service.submit(scope, request, client=client)
    assert service.list(scope) == []
