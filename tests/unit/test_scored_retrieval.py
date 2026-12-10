"""Scored recall is opt-in, scoped, and does not refill rejected matches."""

import datetime
import json
from unittest.mock import Mock
import pytest
from altk_evolve.backend.base import BaseEntityBackend
from altk_evolve.schema.core import RecordedEntity, ScoredEntity
from altk_evolve.frontend.mcp import mcp_server as server

pytestmark = pytest.mark.unit


def match(identity, score, verification="verified"):
    return ScoredEntity(
        entity=RecordedEntity(
            id=identity,
            type="fact",
            content="claim",
            created_at=datetime.datetime.now(datetime.UTC),
            metadata={"learning": {"verification": verification}},
        ),
        similarity=score,
    )


def test_threshold_before_hooks_and_no_refill(monkeypatch):
    backend = Mock()
    backend._learning_is_serving = BaseEntityBackend._learning_is_serving
    backend._search_scored_impl.return_value = [match("pending", 0.99, "pending"), match("a", 0.8), match("b", 0.2)]
    seen = []

    def hook(backend, namespace, entities, **kwargs):
        seen.extend(e.id for e in entities)
        return [e.model_copy(update={"content": "[redacted]"}) for e in entities]

    monkeypatch.setattr("altk_evolve.backend.base.dispatch_memory_post_read", hook)
    result = BaseEntityBackend.search_entities_scored(backend, "n", "question", limit=10, min_similarity=0.8)
    assert seen == ["a"]
    assert [(m.entity.id, m.entity.content, m.similarity) for m in result] == [("a", "[redacted]", 0.8)]


@pytest.mark.parametrize("query,threshold", [("", 0.5), (" ", 0.5), ("q", float("nan")), ("q", float("inf")), ("q", 1.01)])
def test_invalid_scored_arguments(query, threshold):
    backend = Mock()
    with pytest.raises(ValueError):
        BaseEntityBackend.search_entities_scored(backend, "n", query, min_similarity=threshold)
    backend._search_scored_impl.assert_not_called()


def test_scored_facts_empty_stays_empty_and_scope_is_exact(monkeypatch):
    client = Mock()
    client.namespace_exists.return_value = True
    client.search_entities_scored.return_value = []
    monkeypatch.setattr(server, "get_client", lambda: client)
    result = json.loads(server.retrieve_user_facts("alice", "unrelated", namespace_id="n", agent_id="app", min_similarity=0.7))
    assert result["entity_ids"] == [] and result["entity_scores"] == {}
    client.search_entities.assert_not_called()
    client.search_entities_scored.assert_called_once_with(
        "n", "unrelated", {"type": "fact", "metadata.user_id": "alice", "metadata.agent_id": "app"}, 5, 0.7
    )


def test_old_fact_call_keeps_legacy_response_and_fallback(monkeypatch):
    client = Mock()
    client.namespace_exists.return_value = True
    client.search_entities.side_effect = [[], [match("a", 0.2).entity]]
    monkeypatch.setattr(server, "get_client", lambda: client)
    result = json.loads(server.retrieve_user_facts("alice", "question", namespace_id="n"))
    assert result["entity_ids"] == ["a"]
    assert "entity_scores" not in result
    assert client.search_entities.call_args.kwargs["query"] is None
    client.search_entities_scored.assert_not_called()
