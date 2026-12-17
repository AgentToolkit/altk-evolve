"""Local contract and public-serving boundary tests; no PostgreSQL required."""

import pytest
from pydantic import ValidationError

from altk_evolve.learning import EvidenceReference, LearningScope
from altk_evolve.backend.base import BaseEntityBackend
from altk_evolve.schema.core import Entity

pytestmark = pytest.mark.unit


def test_scope_identity_separates_principals_and_applications():
    a = LearningScope("tenant", "namespace", "alice", "app")
    assert (
        len({a.key, LearningScope("tenant", "namespace", "bob", "app").key, LearningScope("tenant", "namespace", "alice", "other").key})
        == 3
    )


@pytest.mark.parametrize("events,context", [([""], []), (["one", "one"], []), (["one"], ["one"])])
def test_evidence_ids_must_be_nonempty_unique_and_disjoint(events, context):
    with pytest.raises(ValidationError):
        EvidenceReference(
            source_id="s",
            conversation_id="c",
            event_ids=events,
            context_event_ids=context,
            source_revision="1",
            content_digest="a" * 64,
            source_ref="record",
        )


@pytest.mark.parametrize("verification", ["pending", "unverified", "invalid", "withdrawn", None])
def test_learning_candidates_are_not_serving(verification):
    assert not BaseEntityBackend._learning_is_serving(
        Entity(type="fact", content="candidate", metadata={"learning": {"verification": verification}})
    )
    assert BaseEntityBackend._learning_is_serving(Entity(type="fact", content="legacy"))
    assert BaseEntityBackend._learning_is_serving(
        Entity(type="fact", content="verified", metadata={"learning": {"verification": "verified"}})
    )
