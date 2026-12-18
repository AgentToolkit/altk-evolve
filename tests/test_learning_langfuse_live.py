"""Opt-in synthetic Langfuse v4 OTLP lifecycle against a disposable PG database.

EVOLVE_LANGFUSE_TEST_CONFIG is an administrator JSON config file (never committed).
This test creates and deletes only its own random trace/user/session identifiers.
"""

import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from altk_evolve.learning.sources import LangfuseSource, LangfuseSourceConfig, PostgresSourceStore, SourceIngestor, SourceUnavailable

pytestmark = pytest.mark.e2e


def test_real_otlp_partial_correction_outcome_and_authoritative_delete():
    path = os.getenv("EVOLVE_LANGFUSE_TEST_CONFIG")
    dsn = os.getenv("EVOLVE_SOURCE_TEST_DSN")
    if not path or not dsn:
        pytest.skip("Requires explicit Langfuse config and disposable PostgreSQL DSN")
    import psycopg
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    suffix = uuid.uuid4().hex
    raw = json.loads(Path(path).read_text())
    raw.update(source_id="source-e2e-" + suffix, outcome_score_name="source-e2e-success")
    raw["bindings"] = [{**raw["bindings"][0], "source_user_id": "source-e2e-" + suffix}]
    config = LangfuseSourceConfig.model_validate(raw)
    adapter = LangfuseSource(config)
    store = PostgresSourceStore(lambda: psycopg.connect(dsn))
    deliveries = {}

    class Queue:
        def submit(self, scope, submission, client):
            deliveries.setdefault(submission.submission_id, submission)
            return SimpleNamespace(job_id=submission.submission_id)

    engine = SourceIngestor(adapter, store, Queue(), object())
    claim = store.claim(config.source_id, "live-test", 600)
    trace_id = uuid.uuid4().hex
    span_id = uuid.uuid4().hex[:16]
    session = "source-e2e-" + suffix
    started = time.time_ns() - 1_000_000_000
    messages = [
        {"id": "u-" + suffix, "type": "human", "content": "synthetic source lifecycle question"},
        {
            "id": "a-" + suffix,
            "type": "ai",
            "content": "",
            "tool_calls": [{"id": "call-" + suffix, "name": "synthetic_lookup", "args": {}}],
        },
    ]
    auth = (config.public_key.get_secret_value(), config.secret_key.get_secret_value())

    def publish():
        export = ExportTraceServiceRequest()
        resource = export.resource_spans.add()
        resource.resource.attributes.add(key="service.name").value.string_value = "evolve-source-connector-test"
        scope = resource.scope_spans.add()
        scope.scope.name = "evolve.synthetic.source.test"
        span = scope.spans.add(
            trace_id=bytes.fromhex(trace_id),
            span_id=bytes.fromhex(span_id),
            name="synthetic-source-root",
            start_time_unix_nano=started,
            end_time_unix_nano=time.time_ns(),
        )
        for key, value in {
            "user.id": config.bindings[0].source_user_id,
            "session.id": session,
            "langfuse.observation.type": "chain",
            "langfuse.observation.metadata": json.dumps({"application_id": config.bindings[0].application_id}),
            "langfuse.observation.output": json.dumps({"messages": messages}),
            "langfuse.observation.input": json.dumps({"messages": messages[:1]}),
        }.items():
            span.attributes.add(key=key).value.string_value = value
        response = httpx.post(
            config.base_url.rstrip("/") + "/api/public/otel/v1/traces",
            content=export.SerializeToString(),
            headers={"Content-Type": "application/x-protobuf"},
            auth=auth,
            timeout=30,
        )
        assert response.status_code == 200, "Synthetic OTLP ingestion failed"

    def await_row(expected_count, content=None):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                row = adapter.observation(span_id)
            except SourceUnavailable:
                time.sleep(3)
                continue
            if row:
                output = json.loads(row["output"]) if isinstance(row["output"], str) else row["output"]
                current = output.get("messages", [])
                if len(current) == expected_count and (content is None or current[-1]["content"] == content):
                    return row
            time.sleep(3)
        pytest.fail("Synthetic source update did not become visible")

    try:
        publish()
        row = await_row(2)
        assert engine._observation(claim, row, datetime.now(timezone.utc)) == 0
        messages.extend(
            [
                {"id": "t-" + suffix, "type": "tool", "content": "synthetic lookup result", "tool_call_id": "call-" + suffix},
                {"id": "f-" + suffix, "type": "ai", "content": "synthetic initial answer"},
            ]
        )
        publish()
        row = await_row(4)
        assert engine._observation(claim, row, datetime.now(timezone.utc)) == 1
        first = next(iter(deliveries.values()))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            snapshot = adapter.fetch(config.bindings[0].scope, first.evidence)
            if snapshot.status == "available" and snapshot.content_digest == first.evidence.content_digest:
                break
            time.sleep(3)
        assert snapshot.status == "available" and snapshot.content_digest == first.evidence.content_digest
        messages[-1]["content"] = "synthetic corrected answer"
        publish()
        row = await_row(4, "synthetic corrected answer")
        assert engine._observation(claim, row, datetime.now(timezone.utc)) == 1
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            corrected = adapter.fetch(config.bindings[0].scope, first.evidence)
            if corrected.status == "available" and corrected.content_digest != first.evidence.content_digest:
                break
            time.sleep(3)
        assert corrected.status == "available" and corrected.content_digest != first.evidence.content_digest
        response = httpx.post(
            config.base_url.rstrip("/") + "/api/public/scores",
            json=[{"id": uuid.uuid4().hex, "traceId": trace_id, "name": config.outcome_score_name, "dataType": "BOOLEAN", "value": 0}],
            auth=auth,
            timeout=30,
        )
        assert response.status_code in (200, 202), "Synthetic score ingestion failed"
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if adapter.outcome(row) is not None:
                break
            time.sleep(3)
        assert adapter.outcome(row).success is False
        assert engine._observation(claim, row, datetime.now(timezone.utc)) == 1
        assert len(deliveries) == 3
        receipt = adapter.delete_reference(config.bindings[0].scope, first.evidence, "live-deletion-" + suffix)
        assert receipt["status"] == "confirmed"
        assert adapter.fetch(config.bindings[0].scope, first.evidence).status == "deleted"
        assert store.deletion_operation(config.source_id, config.bindings[0].scope, "live-deletion-" + suffix)["status"] == "confirmed"
        # DELETE is an asynchronous source acknowledgement. Its authoritative
        # receipt, not eventual listing absence/physical GC, drives withdrawal.
    finally:
        httpx.delete(config.base_url.rstrip("/") + "/api/public/traces/" + trace_id, auth=auth, timeout=30)
        adapter.close()
