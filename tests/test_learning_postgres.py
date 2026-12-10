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


@pytest.fixture
def evidence_runtime(runtime):
    from altk_evolve.learning.evidence import SourceEvent, SourceSnapshot, SourceRegistry
    from altk_evolve.learning.verification import EvidenceService, SupportDecision, EvidenceQuote

    service, store, scope, factory, client = runtime
    snapshot = SourceSnapshot(
        status="available",
        source_id="source",
        conversation_id="conversation",
        revision="1",
        events=[SourceEvent(id="event", message={"role": "user", "content": "learned claim"})],
    )

    class Source:
        current = snapshot

        def fetch(self, trusted, reference):
            if trusted != scope:
                raise LearningForbidden("Source is private")
            return self.current

    class Judge:
        calls = 0
        decision = SupportDecision(supported=True, classification="direct", quotes=[EvidenceQuote(event_id="event", quote="learned claim")])

        def assess(self, **kwargs):
            self.calls += 1
            return self.decision

    source, judge, registry = Source(), Judge(), SourceRegistry()
    registry.register("source", source)
    from altk_evolve.schema.conflict_resolution import EntityUpdate

    evidence = EvidenceService(
        store,
        registry,
        judge,
        reconciler=lambda old, new: [EntityUpdate(id=new[0].id, type=new[0].type, content=new[0].content, event="ADD")],
    )
    request = submission()
    request["evidence"]["content_digest"] = snapshot.content_digest
    service.submit(scope, request, client=client)
    service.run_once("worker", client=client)
    entity = client.backend.scan_entities(scope.namespace_id)[0]
    return service, store, scope, client, evidence, source, judge, entity


def test_verified_quotes_scope_outage_and_confirmed_deletion(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    from altk_evolve.learning.evidence import SourceSnapshot

    view = evidence.verify(scope, entity.id, client=client)
    assert view.verification == "verified" and view.revision
    assert client.backend.search_entities(scope.namespace_id)
    assert evidence.inspect(scope, entity.id, client=client).quotes[0].quote == "learned claim"
    # Retained evidence stores no raw source quotations.
    assert "learned claim" not in str(client.backend.scan_entities(scope.namespace_id)[0].metadata["learning"])
    source.current = SourceSnapshot(status="unavailable", source_id="source", conversation_id="conversation", revision="1")
    after = evidence.verify(scope, entity.id, client=client)
    assert after.verification == "verified" and after.supports == view.supports
    assert not evidence.inspect(scope, entity.id, client=client).quotes
    assert client.backend.search_entities(scope.namespace_id)
    source.current = SourceSnapshot(status="deleted", source_id="source", conversation_id="conversation", revision="1")
    assert evidence.verify(scope, entity.id, client=client).verification == "deleted"
    assert not client.backend.search_entities(scope.namespace_id)
    with pytest.raises(LearningNotFound):
        evidence.inspect(replace(scope, subject_id="bob"), entity.id, client=client)


@pytest.mark.parametrize("failure", ["invented_quote", "irrelevant", "assistant", "inferred_unknown_outcome", "corrected"])
def test_semantic_and_source_failures_cannot_publish(evidence_runtime, failure):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    if failure == "invented_quote":
        judge.decision.quotes[0].quote = "not in the source"
    elif failure == "irrelevant":
        judge.decision.supported = False
    elif failure == "inferred_unknown_outcome":
        judge.decision.classification = "inferred"
    else:
        # First verify, then change the authoritative source. The changed digest
        # blocks publication even if a judge would accept a fabricated statement.
        evidence.verify(scope, entity.id, client=client)
        if failure == "assistant":
            source.current.events[0].message["role"] = "assistant"
        else:
            source.current.events[0].message["content"] = "Actually, that claim is false"
    result = evidence.verify(scope, entity.id, client=client)
    assert result.verification in {"unsupported", "corrected"}
    assert not client.backend.search_entities(scope.namespace_id)


def test_alternate_support_preserves_full_claim_and_content_edit_invalidates(evidence_runtime):
    from altk_evolve.learning.evidence import SourceSnapshot

    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    other = type(source)()
    other.current = source.current.model_copy(update={"source_id": "other"}, deep=True)
    evidence.registry.register("other", other)
    reference = evidence._supports(entity)[0].reference.model_copy(update={"source_id": "other"})
    evidence.add_support(scope, entity.id, reference, client=client)
    source.current = SourceSnapshot(status="deleted", source_id="source", conversation_id="conversation", revision="1")
    current = evidence.verify(scope, entity.id, client=client)
    assert current.verification == "verified"
    assert [s.state for s in current.supports] == ["deleted", "verified"]
    edited = evidence.edit(scope, entity.id, "a different claim", current.revision, client=client)
    assert edited.verification == "pending" and not client.backend.search_entities(scope.namespace_id)
    with pytest.raises(LearningConflict):
        evidence.edit(scope, entity.id, "stale edit", current.revision, client=client)


def test_managed_history_same_engine_restart_delete_and_privacy(runtime):
    from altk_evolve.learning.evidence import SourceRegistry
    from altk_evolve.learning.verification import EvidenceService, SupportDecision, EvidenceQuote
    from altk_evolve.learning.history import ManagedHistoryService

    service, store, scope, factory, client = runtime

    class Judge:
        def assess(self, **kwargs):
            return SupportDecision(
                supported=True, classification="direct", quotes=[EvidenceQuote(event_id="event", quote="private raw text")]
            )

    evidence = EvidenceService(store, SourceRegistry(), Judge())
    history = ManagedHistoryService(store, service, evidence)
    linked = submission()
    linked["evidence"]["conversation_url"] = "https://agent.example/conversations/conversation"
    receipt = history.save(scope, linked, client=client)
    assert receipt.batch.source == "managed"
    assert history.save(scope, linked, client=client).job_id == receipt.job_id
    assert history.get(scope, "conversation")[0].events[0].message["content"] == "private raw text"
    assert len(history.list(scope)) == 1
    service.run_once("worker", client=client)
    entity = client.backend.scan_entities(scope.namespace_id)[0]
    assert evidence.verify(scope, entity.id, client=client).verification == "verified"
    inspected = evidence.inspect(scope, entity.id, client=client)
    assert inspected.supports[0].reference.conversation_url == linked["evidence"]["conversation_url"]
    with pytest.raises(LearningNotFound):
        history.get(replace(scope, subject_id="bob"), "conversation")
    recreated = ManagedHistoryService(store, service, EvidenceService(store, SourceRegistry(), Judge()))
    assert recreated.get(scope, "conversation")
    deleted = history.delete(scope, "conversation", client=client)
    assert deleted["deleted_batches"] == 1
    assert not client.backend.search_entities(scope.namespace_id)
    assert history.list(scope) == []
    with store.transaction() as conn:
        assert conn.execute("SELECT snapshot FROM evolve_managed_history").fetchone()["snapshot"] is None
        assert conn.execute("SELECT payload FROM evolve_learning_jobs").fetchone()["payload"] is None
    assert history.save(scope, linked, client=client).deduplicated
    assert history.list(scope) == []  # retry does not resurrect deleted history


def test_evidence_worker_uses_receipt_scope_and_skips_unchanged_model(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    assert evidence.run_once("worker", client=client)[0].verification == "verified"
    assert judge.calls == 1
    with store.transaction() as conn:
        conn.execute("UPDATE evolve_evidence_checks SET next_at=clock_timestamp()-interval '1 second'")
    assert evidence.run_once("other", client=client)[0].verification == "verified"
    assert judge.calls == 1
    source.current.events[0].message["content"] = "Correction: not true"
    with store.transaction() as conn:
        conn.execute("UPDATE evolve_evidence_checks SET next_at=clock_timestamp()-interval '1 second'")
    assert evidence.run_once("other", client=client)[0].verification == "corrected"
    assert not client.backend.search_entities(scope.namespace_id)


def test_consolidation_reassesses_full_target_and_withdraws_old_records(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    request = submission("second-memory")
    request["trajectory"]["batch"]["batch_id"] = "another-batch"
    request["evidence"]["content_digest"] = source.current.content_digest
    service.submit(scope, request, client=client)
    service.run_once("worker", client=client)
    target = next(record for record in client.backend.scan_entities(scope.namespace_id) if record.id != entity.id)
    evidence.verify(scope, target.id, client=client)
    result = evidence.consolidate(scope, target.id, [entity.id], client=client)
    assert result.verification == "verified" and result.consolidated_from == [entity.id]
    assert [record.id for record in client.backend.search_entities(scope.namespace_id)] == [target.id]
    assert evidence.verify(scope, entity.id, client=client).verification == "withdrawn"


def test_stale_verification_cannot_overwrite_content_edit(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    original_assess = judge.assess

    def edit_during_assessment(**kwargs):
        view = evidence.inspect(scope, entity.id, client=client)
        evidence.edit(scope, entity.id, "changed concurrently", view.revision, client=client)
        return original_assess(**kwargs)

    judge.assess = edit_during_assessment
    with pytest.raises(LearningConflict):
        evidence.verify(scope, entity.id, client=client)
    assert not client.backend.search_entities(scope.namespace_id)


def test_initial_assistant_assertion_is_not_personal_fact_support(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    source.current.events[0].message["role"] = "assistant"
    reference = evidence._supports(entity)[0].reference.model_copy(update={"content_digest": source.current.content_digest})
    result = evidence.add_support(scope, entity.id, reference, client=client)
    assert result.supports[-1].state == "unsupported"
    assert not client.backend.search_entities(scope.namespace_id)


def test_managed_correction_withdraws_before_postcommit_revalidation(runtime, monkeypatch):
    from altk_evolve.learning.evidence import SourceRegistry
    from altk_evolve.learning.verification import EvidenceService, SupportDecision, EvidenceQuote
    from altk_evolve.learning.history import ManagedHistoryService

    service, store, scope, factory, client = runtime

    class Judge:
        def assess(self, **kwargs):
            return SupportDecision(
                supported=True, classification="direct", quotes=[EvidenceQuote(event_id="event", quote="private raw text")]
            )

    evidence = EvidenceService(store, SourceRegistry(), Judge())
    history = ManagedHistoryService(store, service, evidence)
    original = history.save(scope, submission(), client=client)
    service.run_once("worker", client=client)
    entity = client.backend.scan_entities(scope.namespace_id)[0]
    evidence.verify(scope, entity.id, client=client)
    assert service.get(scope, original.job_id).result_status == "verified"
    corrected = submission("correction")
    corrected["trajectory"]["batch"]["revision"] = "2"
    corrected["evidence"]["source_revision"] = "2"
    corrected["trajectory"]["messages"][0]["content"] = "That was wrong"
    monkeypatch.setattr(evidence, "revalidate_source", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("after commit crash")))
    with pytest.raises(RuntimeError, match="after commit crash"):
        history.save(scope, corrected, client=client)
    assert history.get(scope, "conversation")[0].revision == "2"
    assert not client.backend.search_entities(scope.namespace_id)
    assert service.get(scope, original.job_id).result_status == "withdrawn"
    assert service.get(scope, original.job_id).result_states == {entity.id: "corrected"}


def test_unknown_source_cannot_stop_evidence_worker(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.registry._sources.clear()
    evidence.run_once("worker", client=client)
    assert not client.backend.search_entities(scope.namespace_id)
    with store.transaction() as conn:
        assert conn.execute("SELECT error_code FROM evolve_evidence_checks").fetchone()["error_code"] == "source_forbidden"


def test_additive_upgrade_keeps_prior_jobs_and_contribution_bindings(runtime):
    service, store, scope, factory, client = runtime
    original = service.submit(scope, submission(), client=client)
    service.run_once("worker", client=client)
    before = service.get(scope, original.job_id)
    with store.transaction() as conn:
        conn.execute("ALTER TABLE evolve_learning_jobs DROP COLUMN evidence_results")
    upgraded = PostgresLearningStore(store.connect)
    after = upgraded.get(scope, original.job_id)
    assert after == before
    assert service.submit(scope, submission("secondary"), client=client).job_id == original.job_id
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM evolve_learning_jobs").fetchone()["n"] == 1


def test_corrected_counterevidence_is_not_laundered_by_surviving_reference(evidence_runtime):
    from altk_evolve.learning.verification import SupportDecision

    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    other = type(source)()
    other.current = source.current.model_copy(update={"source_id": "other"}, deep=True)
    evidence.registry.register("other", other)
    evidence.add_support(scope, entity.id, evidence._supports(entity)[0].reference.model_copy(update={"source_id": "other"}), client=client)
    source.current.events[0].message["content"] = "The learned claim is false"
    original = judge.assess

    def assess(**kwargs):
        if kwargs["snapshot"].source_id == "combined":
            assert any("false" in event.message["content"] for event in kwargs["snapshot"].events)
            return SupportDecision(supported=False, classification="direct")
        return original(**kwargs)

    judge.assess = assess
    result = evidence.verify(scope, entity.id, client=client)
    assert result.verification == "unsupported"
    assert any(s.state == "verified" for s in result.supports)
    assert not client.backend.search_entities(scope.namespace_id)


def test_retrieved_memory_and_assistant_echo_are_not_new_guideline_support(evidence_runtime):
    from altk_evolve.learning.evidence import SourceEvent
    from altk_evolve.learning.verification import EvidenceQuote, SupportDecision

    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    source.current = source.current.model_copy(
        update={
            "events": [
                SourceEvent(
                    id="call",
                    message={
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "lookup", "function": {"name": "retrieve_user_facts", "arguments": "{}"}}],
                    },
                ),
                SourceEvent(id="event", message={"role": "tool", "content": "learned claim", "tool_call_id": "lookup"}),
                SourceEvent(id="echo", message={"role": "assistant", "content": "learned claim"}),
            ]
        }
    )
    candidate = entity.model_copy(update={"type": "guideline"})
    ref = evidence._supports(entity)[0].reference.model_copy(
        update={"event_ids": ["call", "event", "echo"], "content_digest": source.current.content_digest}
    )
    from altk_evolve.learning.verification import EvidenceSupport

    for identity in ("event", "echo"):
        judge.decision = SupportDecision(
            supported=True, classification="direct", quotes=[EvidenceQuote(event_id=identity, quote="learned claim")]
        )
        assert evidence._assess(scope, candidate, EvidenceSupport(reference=ref, state="pending")).state == "unsupported"


def test_authoritative_external_delete_purges_jobs_and_fences_old_claim(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    request = submission("still-running")
    request["trajectory"]["batch"]["batch_id"] = "next-batch"
    request["evidence"]["content_digest"] = source.current.content_digest
    service.submit(scope, request, client=client)
    claim = store.claim("stale", lease_seconds=60)
    seen = []

    def receipt(conn):
        assert client.backend.in_transaction
        seen.append(True)

    result = evidence.confirm_deletion(scope, "source", "conversation", "source:record", client=client, on_delete=receipt)
    assert seen and result["affected_memories"] == 1 and result["purged_jobs"] == 2
    assert not client.backend.search_entities(scope.namespace_id)
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM evolve_learning_jobs WHERE payload IS NOT NULL").fetchone()["n"] == 0
    with pytest.raises(LostClaim):
        service.execute_claim(claim, client)


def test_verified_native_reconciliation_rechecks_merged_claim_before_serving(evidence_runtime):
    from altk_evolve.schema.conflict_resolution import EntityUpdate
    from altk_evolve.learning.verification import SupportDecision

    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    request = submission("candidate-two")
    request["trajectory"]["batch"]["batch_id"] = "another"
    request["evidence"]["content_digest"] = source.current.content_digest
    service.submit(scope, request, client=client)
    service.run_once("worker", client=client)
    candidate = next(record for record in client.backend.scan_entities(scope.namespace_id) if record.id != entity.id)
    evidence.reconciler = lambda old, new: [
        EntityUpdate(id=old[0].id, type="fact", content="unsupported merged claim", event="UPDATE", incoming_ids=[new[0].id])
    ]
    original = judge.assess
    seen = []

    def judge_merge(**kwargs):
        seen.append(kwargs["claim"])
        if kwargs["claim"] == "unsupported merged claim":
            return SupportDecision(supported=False, classification="direct")
        return original(**kwargs)

    judge.assess = judge_merge
    result = evidence.verify(scope, candidate.id, client=client)
    assert "unsupported merged claim" in seen
    assert result.verification == "unsupported"
    assert result.consolidated_from == [entity.id]
    assert not client.backend.search_entities(scope.namespace_id)
    assert evidence.inspect(scope, entity.id, client=client).verification == "withdrawn"


def test_combined_verdict_survives_outage_and_unchanged_provider_failure(evidence_runtime):
    from altk_evolve.learning.evidence import SourceSnapshot
    from altk_evolve.learning.verification import SupportDecision

    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    other = type(source)()
    other.current = source.current.model_copy(update={"source_id": "other"}, deep=True)
    evidence.registry.register("other", other)
    evidence.add_support(scope, entity.id, evidence._supports(entity)[0].reference.model_copy(update={"source_id": "other"}), client=client)
    original = judge.assess
    judge.assess = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("provider down"))
    assert evidence.verify(scope, entity.id, client=client).verification == "verified"
    judge.assess = original
    source.current.events[0].message["content"] = "Contradiction"
    judge.assess = lambda **kwargs: SupportDecision(supported=False, classification="direct")
    assert evidence.verify(scope, entity.id, client=client).verification == "unsupported"
    source.current = SourceSnapshot(status="unavailable", source_id="source", conversation_id="conversation", revision="1")
    assert evidence.verify(scope, entity.id, client=client).verification == "unsupported"
    assert not client.backend.search_entities(scope.namespace_id)


def test_namespace_guard_rejects_concurrent_empty_peer_publication(evidence_runtime, monkeypatch):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    request = submission("second-concurrent")
    request["trajectory"]["batch"]["batch_id"] = "second-batch"
    request["evidence"]["content_digest"] = source.current.content_digest
    service.submit(scope, request, client=client)
    service.run_once("worker", client=client)
    second = next(record for record in client.backend.scan_entities(scope.namespace_id) if record.id != entity.id)
    original = client.backend.commit_prepared
    first = True

    def interleave(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            evidence.verify(scope, second.id, client=client)
        return original(*args, **kwargs)

    monkeypatch.setattr(client.backend, "commit_prepared", interleave)
    with pytest.raises(LearningConflict, match="peers changed"):
        evidence.verify(scope, entity.id, client=client)
    assert [record.id for record in client.backend.search_entities(scope.namespace_id)] == [second.id]


def test_unrelated_peer_population_does_not_disable_publication(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    peers = [
        Entity(
            type="fact",
            content=f"unrelated record {index}",
            metadata={**entity.metadata, "learning": {**entity.metadata["learning"], "verification": "verified"}},
        )
        for index in range(101)
    ]
    client.backend.update_entities(scope.namespace_id, peers, enable_conflict_resolution=False)
    seen = []
    original = evidence.reconciler

    def reconcile(old, new):
        seen.append(len(old))
        return original(old, new)

    evidence.reconciler = reconcile
    assert evidence.verify(scope, entity.id, client=client).verification == "verified"
    assert seen == [32]


def test_confirmed_range_correction_fences_alternate_support_until_combined_review(evidence_runtime):
    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    evidence.verify(scope, entity.id, client=client)
    other = type(source)()
    other.current = source.current.model_copy(update={"source_id": "other"}, deep=True)
    evidence.registry.register("other", other)
    evidence.add_support(scope, entity.id, evidence._supports(entity)[0].reference.model_copy(update={"source_id": "other"}), client=client)
    digest = source.current.content_digest
    seen = []

    def correction(conn):
        assert client.backend.in_transaction
        seen.append(True)

    result = evidence.confirm_correction(
        scope, "source", "conversation", "source:record", invalidated_digests=[digest], client=client, on_change=correction
    )
    assert seen and result["affected_memories"] == 1
    current = evidence.inspect(scope, entity.id, client=client)
    assert current.verification == "corrected" and any(s.state == "verified" for s in current.supports)
    assert not client.backend.search_entities(scope.namespace_id)
    with store.transaction() as conn:
        assert conn.execute("SELECT payload FROM evolve_learning_jobs").fetchone()["payload"] is None


def test_assessment_upgrade_revalidates_but_source_outage_preserves_last_verified(evidence_runtime):
    from altk_evolve.learning.evidence import SourceSnapshot
    from altk_evolve.learning.verification import SupportDecision

    service, store, scope, client, evidence, source, judge, entity = evidence_runtime
    judge.version = "policy-v1"
    initial = evidence.verify(scope, entity.id, client=client)
    assert initial.verification == "verified"
    assert initial.supports[0].assessment_version == "policy-v1"
    available = source.current
    judge.version = "policy-v2"
    judge.decision = SupportDecision(supported=False)
    source.current = SourceSnapshot(status="unavailable", source_id="source", conversation_id="conversation", revision="1")
    outage = evidence.verify(scope, entity.id, client=client)
    assert outage.verification == "verified"
    assert outage.supports == initial.supports
    assert client.backend.search_entities(scope.namespace_id)
    source.current = available
    corrected = evidence.verify(scope, entity.id, client=client)
    assert corrected.verification == "unsupported"
    assert corrected.supports[0].assessment_version == "policy-v2"
    assert not client.backend.search_entities(scope.namespace_id)
    calls = judge.calls
    assert evidence.verify(scope, entity.id, client=client).verification == "unsupported"
    assert judge.calls == calls


def test_memory_preferences_are_durable_scoped_and_revisioned(runtime):
    from altk_evolve.preferences import MemoryPreferences, PreferenceConflict, MemoryDisabled

    service, store, scope, factory, client = runtime
    prefs = MemoryPreferences(client.backend.conn)
    assert prefs.get(scope.namespace_id, scope.application_id, scope.subject_id)["effective_enabled"]
    prefs.put(scope.namespace_id, scope.application_id, scope.subject_id, enabled=False, expected_revision=0, actor="alice")
    other = MemoryPreferences(factory(scope).backend.conn)
    assert not other.get(scope.namespace_id, scope.application_id, "alice")["effective_enabled"]
    assert other.get(scope.namespace_id, scope.application_id, "bob")["effective_enabled"]
    assert other.get(scope.namespace_id, "other-app", "alice")["effective_enabled"]
    with pytest.raises(PreferenceConflict):
        prefs.put(scope.namespace_id, scope.application_id, "alice", enabled=True, expected_revision=0, actor="alice")
    prefs.put(scope.namespace_id, scope.application_id, "admin", enabled=False, expected_revision=0, actor="admin", instance=True)
    with pytest.raises(MemoryDisabled):
        other.require_enabled(replace(scope, subject_id="bob"))


def test_disabled_memory_archives_without_queuing_learning_and_blocks_external(runtime):
    from altk_evolve.preferences import MemoryPreferences, MemoryDisabled

    service, store, scope, factory, client = runtime
    prefs = MemoryPreferences(client.backend.conn)
    prefs.put(scope.namespace_id, scope.application_id, "alice", enabled=False, expected_revision=0, actor="alice")
    service.preference_check = lambda conn, s, lock: MemoryPreferences(conn, initialize=False).require_enabled(s, lock=lock)
    with pytest.raises(MemoryDisabled):
        service.submit(scope, submission(), client=client)
    archived = []
    receipt = service._submit(scope, submission(), client=client, on_accept=lambda conn: archived.append(True))
    assert archived == [True]
    assert receipt.status == "cancelled" and receipt.error_code == "memory_disabled"
    assert service.run_once("worker", client=client) is None
    assert not client.scan_entities(scope.namespace_id)
    duplicate = service._submit(scope, submission(), client=client, on_accept=lambda conn: archived.append(True))
    assert duplicate.job_id == receipt.job_id and archived == [True]


def test_memory_disabled_after_acceptance_prevents_worker_generation(runtime):
    from altk_evolve.preferences import MemoryPreferences

    service, store, scope, factory, client = runtime
    prefs = MemoryPreferences(client.backend.conn)
    service.preference_check = lambda conn, s, lock: MemoryPreferences(conn, initialize=False).require_enabled(s, lock=lock)
    receipt = service.submit(scope, submission(), client=client)
    prefs.put(scope.namespace_id, scope.application_id, "alice", enabled=False, expected_revision=0, actor="alice")
    result = service.run_once("worker", client=client)
    assert result.job_id == receipt.job_id and result.error_code == "memory_disabled"
    assert not client.scan_entities(scope.namespace_id)


def test_preference_change_during_generation_fences_memory_commit(runtime, monkeypatch):
    from altk_evolve.preferences import MemoryPreferences

    service, store, scope, factory, client = runtime
    preferences = MemoryPreferences(factory(scope).backend.conn)
    service.preference_check = lambda conn, s, lock: MemoryPreferences(conn, initialize=False).require_enabled(s, lock=lock)
    original = client.processing.generate

    def disable_after_generation(*args, **kwargs):
        result = original(*args, **kwargs)
        preferences.put(scope.namespace_id, scope.application_id, "alice", enabled=False, expected_revision=0, actor="alice")
        return result

    monkeypatch.setattr(client.processing, "generate", disable_after_generation)
    service.submit(scope, submission(), client=client)
    receipt = service.run_once("worker", client=client)
    assert receipt.error_code == "memory_disabled"
    assert client.scan_entities(scope.namespace_id) == []
