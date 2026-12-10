"""Source authorization, canonical completed turns and real durable checkpoints."""

import os
from types import SimpleNamespace
from datetime import datetime, timezone

import httpx
import pytest

from altk_evolve.learning.evidence import snapshot_digest
from altk_evolve.learning.models import EvidenceReference, LearningForbidden, LostClaim
from altk_evolve.learning.sources import LangfuseSource, LangfuseSourceConfig, PostgresSourceStore, SourceIngestor
from altk_evolve.learning.sources.langfuse import complete_units, root_events


def config(**overrides):
    return LangfuseSourceConfig(
        source_id="synthetic",
        base_url="https://synthetic.invalid",
        project_id="project",
        project_application_id="app",
        public_key="public",
        secret_key="secret",
        bindings=[dict(source_user_id="alice", tenant_id="tenant", namespace_id="namespace", subject_id="alice", application_id="app")],
        processing_profile={"id": "profile"},
        **overrides,
    )


def observation():
    return dict(
        id="root",
        traceId="trace",
        projectId="project",
        userId="alice",
        sessionId="session",
        parentObservationId=None,
        startTime="2026-01-01T00:00:00Z",
        endTime="2026-01-01T00:01:00Z",
        updatedAt="2026-01-01T00:01:00Z",
        output={
            "messages": [
                {"id": "u", "type": "human", "content": "synthetic question"},
                {"id": "a", "type": "ai", "content": "", "tool_calls": [{"id": "call", "name": "lookup", "args": {}}]},
                {"id": "t", "type": "tool", "content": "synthetic result", "tool_call_id": "call"},
                {"id": "f", "type": "ai", "content": "synthetic answer"},
            ]
        },
    )


def source(row=None, **options):
    row = row or observation()

    def respond(request):
        return httpx.Response(200, json={"data": [row], "meta": {}})

    return LangfuseSource(config(**options), httpx.Client(transport=httpx.MockTransport(respond)))


@pytest.mark.unit
def test_canonical_root_tool_units_and_no_children():
    row = observation()
    events = root_events(row)
    assert [e.id for e in events] == ["u", "a", "t", "f"]
    assert complete_units(events) == [events]
    assert complete_units(events[:-1]) == []
    row["parentObservationId"] = "parent"
    with pytest.raises(ValueError):
        root_events(row)


@pytest.mark.unit
def test_scoped_exact_range_readback_append_and_change():
    row = observation()
    adapter = source(row)
    events = root_events(row)
    digest = snapshot_digest(events)
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision=digest,
        content_digest=digest,
        source_ref="root",
    )
    scope = adapter.config.bindings[0].scope
    assert adapter.fetch(scope, ref).content_digest == digest
    row["output"]["messages"].append({"id": "next", "type": "human", "content": "next question"})
    assert adapter.fetch(scope, ref).content_digest == digest
    row["output"]["messages"][0]["content"] = "corrected question"
    assert adapter.fetch(scope, ref).content_digest != digest
    row["userId"] = "bob"
    with pytest.raises(LearningForbidden):
        adapter.fetch(scope, ref)


@pytest.mark.unit
def test_absence_not_deletion_and_safe_configuration():
    adapter = source()
    adapter.observation = lambda identity: None
    ref = EvidenceReference(
        source_id="synthetic", conversation_id="session", event_ids=["u"], source_revision="1", content_digest="0" * 64, source_ref="root"
    )
    assert adapter.fetch(adapter.config.bindings[0].scope, ref).status == "unavailable"
    with pytest.raises(ValueError):
        LangfuseSourceConfig.model_validate({**config().model_dump(), "base_url": "http://unsafe.invalid"})
    assert "secret" not in repr(config().secret_key)


@pytest.mark.unit
def test_explicit_outcome_score_only():
    row = observation()
    adapter = source(row, outcome_score_name="task_success")
    adapter._get = lambda *args, **kwargs: {
        "data": [dict(projectId="project", name="task_success", dataType="BOOLEAN", value=False, subject={"kind": "trace", "id": "trace"})]
    }
    assert adapter.outcome(row).success is False
    adapter._get = lambda *args, **kwargs: {"data": []}
    assert adapter.outcome(row) is None
    assert source(row).outcome(row) is None


@pytest.fixture
def pg_store():
    import psycopg

    dsn = os.getenv("EVOLVE_SOURCE_TEST_DSN")
    if not dsn:
        pytest.skip("Set EVOLVE_SOURCE_TEST_DSN to a disposable PostgreSQL database")
    store = PostgresSourceStore(lambda: psycopg.connect(dsn))
    with store.transaction() as conn:
        conn.execute("TRUNCATE evolve_source_events,evolve_source_watches,evolve_sources CASCADE")
    return store


@pytest.mark.e2e
def test_real_postgres_fenced_acceptance_and_replay(pg_store):
    row = {**observation(), "metadata": {"conversation_url": "https://agent.example/chats/session"}}
    adapter = source(row)
    accepted = {}

    class Queue:
        def submit(self, scope, submission, client):
            accepted.setdefault(submission.submission_id, submission)
            return SimpleNamespace(job_id=submission.submission_id)

    engine = SourceIngestor(adapter, pg_store, Queue(), object())
    claim = pg_store.claim("synthetic", "first", 60)
    assert pg_store.claim("synthetic", "second", 60) is None
    now = datetime.now(timezone.utc)
    # Simulate death precisely after durable queue acceptance, before source checkpoint.
    original = pg_store.accepted
    pg_store.accepted = lambda *args: (_ for _ in ()).throw(RuntimeError("crash"))
    with pytest.raises(RuntimeError):
        engine._observation(claim, row, now)
    pg_store.accepted = original
    assert engine._observation(claim, row, now) == 1
    assert len(accepted) == 1
    assert next(iter(accepted.values())).evidence.conversation_url == row["metadata"]["conversation_url"]
    assert engine._observation(claim, row, now) == 0
    with pg_store.transaction() as conn:
        conn.execute("UPDATE evolve_sources SET lease_until=now()-interval '1 second'")
    replacement = pg_store.claim("synthetic", "replacement", 60)
    with pytest.raises(LostClaim):
        pg_store.checkpoint(claim, {"since": "invalid"})
    pg_store.checkpoint(replacement, {"since": "safe"})
    assert pg_store.state("synthetic")["cursor"] == {"since": "safe"}


@pytest.mark.e2e
def test_real_queue_acceptance_auto_discovery_and_partition(pg_store):
    from altk_evolve.learning import LearningService, PostgresLearningStore
    from altk_evolve.backend.postgres import PostgresEntityBackend

    learning_store = PostgresLearningStore(pg_store.connect)
    with pg_store.transaction() as conn:
        conn.execute("TRUNCATE evolve_learning_deliveries,evolve_learning_contributions,evolve_learning_jobs CASCADE")
    service = LearningService(learning_store, allowed_profiles=["profile"])
    # Real queue admission uses a deterministic registered plan; no model is called.
    plan = SimpleNamespace(processor_types=["synthetic"], revision=1, manifest=lambda: {"processors": []})
    client = SimpleNamespace(backend=object.__new__(PostgresEntityBackend), processing=SimpleNamespace(resolve=lambda ref: plan))
    adapter = source()
    engine = SourceIngestor(adapter, pg_store, service, client)
    assert engine.run_once("worker") == 1
    with pg_store.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM evolve_learning_jobs").fetchone()["n"] == 1
        conn.execute("UPDATE evolve_sources SET next_at=now()-interval '1 second'")
    assert engine.run_once("other-worker") == 0
    with pg_store.transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM evolve_learning_jobs").fetchone()["n"] == 1
    scope = adapter.config.bindings[0].scope
    pg_store.record_deletion("synthetic", scope, "root", "session", "signed-admin-receipt-1")
    events = root_events(observation())
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision="1",
        content_digest=snapshot_digest(events),
        source_ref="root",
    )
    assert adapter.fetch(scope, ref).status == "deleted"
    pg_store.observe_outcome("synthetic", "root", "task_success", False)
    from altk_evolve.learning.sources import SourceUnavailable

    with pytest.raises(SourceUnavailable):
        pg_store.observe_outcome("synthetic", "root", "task_success", None)


@pytest.mark.unit
def test_input_prefix_prior_turn_is_context_not_new_work():
    from altk_evolve.learning.sources.langfuse import input_context_count

    row = observation()
    old = row["output"]["messages"]
    row["input"] = {"messages": old + [{"id": "u2", "type": "human", "content": "next"}]}
    row["output"] = {"messages": row["input"]["messages"] + [{"id": "a2", "type": "ai", "content": "answer"}]}
    assert input_context_count(row, root_events(row)) == 4
    row["input"]["messages"] = [{"id": "wrong", "type": "human", "content": "not prefix"}]
    with pytest.raises(ValueError):
        input_context_count(row, root_events(row))


@pytest.mark.e2e
def test_late_outcome_correction_inactivity_and_cursor_failure(pg_store):
    adapter = source()
    accepted = {}
    state = {"outcome": None}

    class Queue:
        def submit(self, scope, submission, client):
            accepted.setdefault(submission.submission_id, submission)
            return SimpleNamespace(job_id=submission.submission_id)

    engine = SourceIngestor(adapter, pg_store, Queue(), object())
    adapter.outcome = lambda row: state["outcome"]
    claim = pg_store.claim("synthetic", "worker", 60)
    row = observation()
    row["endTime"] = None
    now = datetime.now(timezone.utc)
    row["startTime"] = now.isoformat()
    row["updatedAt"] = now.isoformat()
    assert engine._observation(claim, row, now) == 0
    from datetime import timedelta

    assert engine._observation(claim, row, now + timedelta(seconds=61)) == 1
    from altk_evolve.processing.models import TrajectoryOutcome

    state["outcome"] = TrajectoryOutcome(success=False)
    assert engine._observation(claim, row, now + timedelta(seconds=61)) == 1
    assert len(accepted) == 2
    assert [s.trajectory.outcome for s in accepted.values()] == [None, TrajectoryOutcome(success=False)]
    pg_store.release(claim)
    with pg_store.transaction() as conn:
        conn.execute("UPDATE evolve_sources SET next_at=now()-interval '1 second'")
    previous = pg_store.state("synthetic")["cursor"]
    adapter.discover = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("sensitive source failure"))
    engine.run_once("next-worker")
    current = pg_store.state("synthetic")
    assert current["cursor"] == previous
    assert current["error_code"] == "source_ingestion_failed"


@pytest.mark.e2e
def test_empty_page_cursor_is_durable_and_window_pinned(pg_store):
    adapter = source()

    class Queue:
        def submit(self, *args, **kwargs):
            raise AssertionError("empty page must not submit")

    calls = []

    def discover(**kwargs):
        calls.append(kwargs)
        return {"data": [], "meta": {"cursor": "opaque-next"}} if len(calls) == 1 else {"data": [], "meta": {}}

    adapter.discover = discover
    engine = SourceIngestor(adapter, pg_store, Queue(), object())
    engine.run_once("first")
    first = pg_store.state("synthetic")["cursor"]
    assert first["page"] == "opaque-next"
    with pg_store.transaction() as conn:
        conn.execute("UPDATE evolve_sources SET next_at=now()-interval '1 second'")
    engine.run_once("second")
    assert calls[1]["cursor"] == "opaque-next"
    assert calls[1]["until"] == first["until"]
    assert "page" not in pg_store.state("synthetic")["cursor"]


@pytest.mark.unit
def test_no_redirect_and_bounded_http_failure_is_sanitized():
    from altk_evolve.learning.sources import SourceUnavailable

    requests = []

    def transport(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://untrusted.invalid"})

    adapter = LangfuseSource(config(), httpx.Client(transport=httpx.MockTransport(transport)))
    with pytest.raises(SourceUnavailable, match="source_fetch_failed"):
        adapter.discover()
    assert len(requests) == 1
    assert requests[0].url.host == "synthetic.invalid"


@pytest.mark.unit
def test_scope_does_not_come_from_metadata():
    row = observation()
    row["metadata"] = {"subject_id": "bob", "tenant_id": "other", "application_id": "other"}
    adapter = source(row)
    assert adapter.binding(row).scope.subject_id == "alice"
    assert adapter.binding(row).scope.tenant_id == "tenant"
    row["projectId"] = "other"
    with pytest.raises(LearningForbidden):
        adapter.binding(row)


@pytest.mark.e2e
def test_authoritative_delete_intent_crash_retry_and_publication_fence(pg_store):
    row = observation()
    requests = []

    def transport(request):
        requests.append(request.method)
        return (
            httpx.Response(200, json={"data": [row], "meta": {}})
            if request.method == "GET"
            else httpx.Response(200, json={"message": "queued"})
        )

    adapter = LangfuseSource(config(), httpx.Client(transport=httpx.MockTransport(transport)))
    SourceIngestor(adapter, pg_store, object(), object())
    scope = adapter.config.bindings[0].scope
    events = root_events(row)
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision="1",
        content_digest=snapshot_digest(events),
        source_ref="root",
    )
    original = pg_store.confirm_deletion
    pg_store.confirm_deletion = lambda operation: (_ for _ in ()).throw(RuntimeError("simulated worker death after DELETE"))
    from altk_evolve.learning.sources import SourceUnavailable

    with pytest.raises(SourceUnavailable):
        adapter.delete_reference(scope, ref, "delete-once")
    assert pg_store.deletion_operation("synthetic", scope, "delete-once")["status"] == "pending"
    assert pg_store.deletion("synthetic", scope, "root", "session") is None
    pg_store.confirm_deletion = original
    assert adapter.delete_reference(scope, ref, "delete-once")["status"] == "confirmed"
    assert requests.count("DELETE") == 2
    from altk_evolve.learning.models import LearningConflict

    with pg_store.transaction() as conn:
        with pytest.raises(LearningConflict):
            adapter.assert_current(scope, ref, conn)
    assert adapter.fetch(scope, ref).status == "deleted"


@pytest.mark.e2e
def test_delete_rejects_foreign_trace_roots(pg_store):
    row = observation()
    foreign = {**row, "id": "foreign", "userId": "unknown"}
    requests = []

    def transport(request):
        requests.append(request.method)
        return httpx.Response(200, json={"data": [row, foreign] if "traceId" in request.url.params else [row], "meta": {}})

    adapter = LangfuseSource(config(), httpx.Client(transport=httpx.MockTransport(transport)))
    SourceIngestor(adapter, pg_store, object(), object())
    events = root_events(row)
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision="1",
        content_digest=snapshot_digest(events),
        source_ref="root",
    )
    with pytest.raises(LearningForbidden):
        adapter.delete_reference(adapter.config.bindings[0].scope, ref, "foreign-blocked")
    assert "DELETE" not in requests


@pytest.mark.unit
def test_direct_read_resolves_physical_versions_and_pages():
    row = observation()
    newer = {**row, "updatedAt": "2026-01-01T00:02:00Z"}
    pages = [{"data": [row], "meta": {"cursor": "next"}}, {"data": [newer], "meta": {}}]
    adapter = source()
    adapter._get = lambda params: pages.pop(0)
    assert adapter.observation("root")["updatedAt"] == newer["updatedAt"]
    conflict = {**newer, "output": {"messages": []}}
    adapter._get = lambda params: {"data": [newer, conflict], "meta": {}}
    from altk_evolve.learning.sources import SourceUnavailable

    with pytest.raises(SourceUnavailable, match="ambiguous_source_revision"):
        adapter.observation("root")


@pytest.mark.unit
def test_same_user_conversation_foreign_application_is_denied():
    strict = config().model_copy(update={"project_application_id": None})
    row = observation()
    row["metadata"] = {"application_id": "app"}
    adapter = LangfuseSource(
        strict, httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [row], "meta": {}})))
    )
    assert adapter.binding(row).scope.application_id == "app"
    events = root_events(row)
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision="1",
        content_digest=snapshot_digest(events),
        source_ref="root",
    )
    row["metadata"]["application_id"] = "foreign-app"
    with pytest.raises(LearningForbidden):
        adapter.binding(row)
    with pytest.raises(LearningForbidden):
        adapter.fetch(strict.bindings[0].scope, ref)
    row["metadata"] = {}
    with pytest.raises(LearningForbidden):
        adapter.binding(row)


@pytest.mark.e2e
def test_changed_supporting_context_revises_unchanged_new_turn(pg_store):
    adapter = source()
    accepted = {}

    class Queue:
        def submit(self, scope, submission, client):
            accepted.setdefault(submission.submission_id, submission)
            return SimpleNamespace(job_id=submission.submission_id)

    engine = SourceIngestor(adapter, pg_store, Queue(), object())
    claim = pg_store.claim("synthetic", "worker", 60)
    row = observation()
    old = row["output"]["messages"]
    row["input"] = {"messages": old + [{"id": "u2", "type": "human", "content": "followup"}]}
    row["output"] = {"messages": row["input"]["messages"] + [{"id": "a2", "type": "ai", "content": "followup answer"}]}
    now = datetime.now(timezone.utc)
    assert engine._observation(claim, row, now) == 1
    old[0]["content"] = "corrected supporting question"
    assert engine._observation(claim, row, now) == 1
    assert len(accepted) == 2


@pytest.mark.e2e
def test_known_correction_fences_delayed_verifier(pg_store):
    row = observation()
    adapter = source(row)
    SourceIngestor(adapter, pg_store, object(), object())
    scope = adapter.config.bindings[0].scope
    events = root_events(row)
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision=snapshot_digest(events),
        content_digest=snapshot_digest(events),
        source_ref="root",
    )
    assert adapter.fetch(scope, ref).status == "available"
    with pg_store.transaction() as conn:
        adapter.assert_current(scope, ref, conn)
    row["output"]["messages"][-1]["content"] = "corrected while model is judging"
    row["updatedAt"] = "2026-01-01T00:03:00Z"
    assert pg_store.observe_root("synthetic", scope, row, root_events(row), None)
    from altk_evolve.learning.models import LearningConflict

    with pg_store.transaction() as conn:
        with pytest.raises(LearningConflict):
            adapter.assert_current(scope, ref, conn)
    # A delayed source read cannot roll the known revision backward.
    stale = observation()
    assert not pg_store.observe_root("synthetic", scope, stale, root_events(stale), None, ref)


@pytest.mark.e2e
def test_correction_callback_precedes_acceptance_and_is_atomic(pg_store):
    adapter = source()
    calls = []

    class Queue:
        def submit(self, scope, submission, client):
            calls.append("accepted")
            return SimpleNamespace(job_id=submission.submission_id)

    def correction(scope, source_id, conversation, reference, digests, on_change):
        calls.append("withdrawn")
        assert digests
        # Domain service owns withdrawal; this verifies its SQL callback shares
        # one transaction and supports normal tuple-row entity connections.
        with pg_store.connect() as conn:
            with conn.transaction():
                on_change(conn)

    engine = SourceIngestor(adapter, pg_store, Queue(), object(), correction_handler=correction)
    claim = pg_store.claim("synthetic", "worker", 60)
    row = observation()
    now = datetime.now(timezone.utc)
    assert engine._observation(claim, row, now) == 1
    row["updatedAt"] = "2026-01-01T00:03:00Z"
    row["output"]["messages"][-1]["content"] = "corrected"
    assert engine._observation(claim, row, now) == 1
    assert calls == ["accepted", "withdrawn", "accepted"]
    assert pg_store.pending_corrections("synthetic") == []


@pytest.mark.e2e
def test_pending_known_correction_survives_callback_failure_and_outage(pg_store):
    row = observation()
    adapter = source(row)
    engine = SourceIngestor(adapter, pg_store, object(), object())
    scope = adapter.config.bindings[0].scope
    events = root_events(row)
    ref = EvidenceReference(
        source_id="synthetic",
        conversation_id="session",
        event_ids=[e.id for e in events],
        source_revision=snapshot_digest(events),
        content_digest=snapshot_digest(events),
        source_ref="root",
    )
    assert adapter.fetch(scope, ref).status == "available"
    row["updatedAt"] = "2026-01-01T00:03:00Z"
    row["output"]["messages"][-1]["content"] = "corrected"
    assert adapter.fetch(scope, ref).content_digest != ref.content_digest
    assert pg_store.pending_corrections("synthetic")[0]["invalidated_digests"] == [ref.content_digest]

    def fail(scope, source_id, conversation, reference, digests, on_change):
        with pg_store.connect() as conn:
            with conn.transaction():
                on_change(conn)
                raise RuntimeError("crash before namespace commit")

    engine.correction_handler = fail
    with pytest.raises(RuntimeError):
        engine.retry_corrections()
    assert pg_store.pending_corrections("synthetic")
    adapter.observation = lambda identity: (_ for _ in ()).throw(RuntimeError("source offline"))
    handled = []

    def recover(scope, source_id, conversation, reference, digests, on_change):
        with pg_store.connect() as conn:
            with conn.transaction():
                on_change(conn)
        handled.extend(digests)

    engine.correction_handler = recover
    engine.retry_corrections()
    assert handled == [ref.content_digest]
    assert pg_store.pending_corrections("synthetic") == []


@pytest.mark.unit
def test_custom_agent_conversation_link_from_root_metadata():
    adapter = source()
    assert adapter.conversation_url(observation()) is None
    for metadata in (
        {"conversation_url": "http://localhost:3000/conversations/c"},
        '{"conversation_url":"http://localhost:3000/conversations/c"}',
    ):
        row = {**observation(), "metadata": metadata}
        assert adapter.conversation_url(row) == "http://localhost:3000/conversations/c"
    with pytest.raises(ValueError):
        adapter.conversation_url({**observation(), "metadata": {"conversation_url": "javascript:alert(1)"}})
