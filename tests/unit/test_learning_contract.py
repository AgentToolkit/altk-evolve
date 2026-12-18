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


def test_fact_processor_reuses_native_extractor_only_for_new_messages(monkeypatch):
    from altk_evolve.processing.builtin import FactProcessor, FactConfig
    from altk_evolve.processing.models import Trajectory, ProcessorContext
    from unittest.mock import Mock

    extract = Mock(return_value=["User prefers concise answers"])
    monkeypatch.setattr("altk_evolve.llm.fact_extraction.fact_extraction.extract_facts_from_messages", extract)
    trajectory = Trajectory(
        messages=[{"role": "user", "content": "Be concise"}], context_messages=[{"role": "user", "content": "old context"}]
    )
    result = FactProcessor.from_config(FactConfig()).process(trajectory, context=ProcessorContext("test"))
    extract.assert_called_once_with(
        trajectory.messages, use_categorization=False, model=FactConfig().model, custom_llm_provider=FactConfig().custom_llm_provider
    )
    assert result.entities[0].type == "fact" and not result.enable_conflict_resolution


def test_source_digest_tracks_exact_range_and_explicit_outcome():
    from altk_evolve.learning.evidence import SourceEvent, snapshot_digest
    from altk_evolve.processing.models import TrajectoryOutcome

    events = [SourceEvent(id="event", message={"role": "user", "content": "claim"})]
    original = snapshot_digest(events)
    assert original == snapshot_digest(events)
    assert original != snapshot_digest(events, TrajectoryOutcome(success=False))
    events[0].message["content"] = "corrected"
    assert original != snapshot_digest(events)


def test_fact_processor_does_not_relearn_old_user_context_or_assistant_restatement(monkeypatch):
    from altk_evolve.processing.builtin import FactProcessor, FactConfig
    from altk_evolve.processing.models import Trajectory, ProcessorContext
    from unittest.mock import Mock

    extract = Mock(side_effect=AssertionError("No new user contribution"))
    monkeypatch.setattr("altk_evolve.llm.fact_extraction.fact_extraction.extract_facts_from_messages", extract)
    trajectory = Trajectory(
        messages=[{"role": "assistant", "content": "I remember you prefer concise answers"}],
        context_messages=[{"role": "user", "content": "Be concise"}],
    )
    result = FactProcessor.from_config(FactConfig()).process(trajectory, context=ProcessorContext("test"))
    assert result.entities == []
    extract.assert_not_called()


def test_content_attribution_revision_ignores_access_metadata():
    from altk_evolve.schema.core import Entity, content_revision

    entity = Entity(type="fact", content={"value": "blue"}, metadata={"last_accessed": "before"})
    revision = content_revision(entity)
    entity.metadata["last_accessed"] = "after"
    assert content_revision(entity) == revision and revision.startswith("sha256:")
    entity.content = {"value": "red"}
    assert content_revision(entity) != revision


def test_negative_semantic_assessment_does_not_require_positive_evidence_fields():
    from altk_evolve.learning.verification import SupportDecision

    assert not SupportDecision.model_validate({"supported": False}).supported
    with pytest.raises(ValidationError):
        SupportDecision.model_validate({"supported": True})


def test_model_judge_requests_json_and_retries_malformed_shape(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from altk_evolve.learning.verification import ModelSupportJudge
    from altk_evolve.learning.evidence import SourceSnapshot, SourceEvent

    responses = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
        for text in ('{"instructions":[],"actions":[],"outcomes":[]}', "[]", '{"supported":false}')
    ]
    completion = Mock(side_effect=responses)
    monkeypatch.setattr("altk_evolve.telemetry.model_completion", completion)
    monkeypatch.setattr("altk_evolve.hooks.manager.dispatch_llm_pre_call", lambda messages, **kwargs: messages)
    snapshot = SourceSnapshot(
        status="available",
        source_id="source",
        conversation_id="conversation",
        revision="1",
        events=[SourceEvent(id="event", message={"role": "user", "content": "irrelevant"})],
    )
    assert not ModelSupportJudge("test-model").assess(claim="unsupported", entity_type="fact", snapshot=snapshot).supported
    assert completion.call_count == 3
    assert "unsupported" not in completion.call_args_list[0].kwargs["messages"][1]["content"]
    assert completion.call_args.kwargs["response_format"] == {"type": "json_object"}
    assert completion.call_args.kwargs["temperature"] == 0
    assert "assistant-only quotes are invalid" in completion.call_args.kwargs["messages"][0]["content"]


def test_inferred_lesson_requires_outcome_and_independent_tool_quote():
    from unittest.mock import Mock
    from altk_evolve.learning.evidence import SourceEvent, SourceSnapshot
    from altk_evolve.learning.verification import EvidenceService, EvidenceSupport, SupportDecision, EvidenceQuote
    from altk_evolve.processing.models import TrajectoryOutcome

    snapshot = SourceSnapshot(
        status="available",
        source_id="source",
        conversation_id="conversation",
        revision="1",
        events=[
            SourceEvent(id="tool", message={"role": "tool", "content": "Lookup failed: upstream_timeout"}),
            SourceEvent(id="answer", message={"role": "assistant", "content": "Delivery remains unconfirmed."}),
        ],
        outcome=TrajectoryOutcome(success=False),
    )
    reference = EvidenceReference(
        source_id="source",
        conversation_id="conversation",
        event_ids=["tool", "answer"],
        source_ref="root",
        source_revision="1",
        content_digest=snapshot.content_digest,
    )
    evidence = object.__new__(EvidenceService)
    evidence.judge = Mock()
    evidence.judge.assess.return_value = SupportDecision(
        supported=True, classification="inferred", quotes=[EvidenceQuote(event_id="tool", quote="Lookup failed: upstream_timeout")]
    )
    entity = Entity(type="guideline", content="When a delivery lookup times out, report delivery as unconfirmed.")
    support = EvidenceSupport(reference=reference, state="pending")
    assert evidence._assess(None, entity, support, snapshot=snapshot).state == "verified"
    without_outcome = snapshot.model_copy(update={"outcome": None})
    unknown_support = support.model_copy(
        update={"reference": reference.model_copy(update={"content_digest": without_outcome.content_digest})}
    )
    assert evidence._assess(None, entity, unknown_support, snapshot=without_outcome).state == "unsupported"
    evidence.judge.assess.return_value.quotes = [EvidenceQuote(event_id="answer", quote="Delivery remains unconfirmed.")]
    assert evidence._assess(None, entity, support, snapshot=snapshot).state == "unsupported"


@pytest.mark.parametrize(
    "checks", [[], [{"supported": True}], [{"claim_part": "fallback", "source_relationship": "absent", "supported": False}]]
)
def test_model_claim_checks_cannot_be_overridden_by_positive_overall_verdict(monkeypatch, checks):
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock
    from altk_evolve.learning.evidence import SourceSnapshot, SourceEvent
    from altk_evolve.learning.verification import ModelSupportJudge, EvidenceUnavailable

    source = {"instructions": [], "actions": [], "outcomes": []}
    verdict = {"supported": True, "classification": "direct", "quotes": [], "claim_checks": checks}
    completion = Mock(
        side_effect=[
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)))])
            for value in [source, verdict, verdict, verdict]
        ]
    )
    monkeypatch.setattr("altk_evolve.telemetry.model_completion", completion)
    monkeypatch.setattr("altk_evolve.hooks.manager.dispatch_llm_pre_call", lambda messages, **kwargs: messages)
    snapshot = SourceSnapshot(
        status="available",
        source_id="source",
        conversation_id="conversation",
        revision="1",
        events=[SourceEvent(id="event", message={"role": "user", "content": "Check PACKAGE-42."})],
    )
    if checks and checks[0]["supported"] is False:
        assert not ModelSupportJudge("test-model").assess(claim="invented fallback", entity_type="guideline", snapshot=snapshot).supported
    else:
        with pytest.raises(EvidenceUnavailable):
            ModelSupportJudge("test-model").assess(claim="invented fallback", entity_type="guideline", snapshot=snapshot)


def test_combined_assessment_cache_includes_judge_version():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from altk_evolve.learning.evidence import SourceSnapshot, SourceEvent
    from altk_evolve.learning.verification import EvidenceService, SupportDecision

    service = object.__new__(EvidenceService)
    service.judge = Mock(version="policy-v1")
    service.judge.assess.return_value = SupportDecision(supported=True, classification="direct")
    entity = SimpleNamespace(content="claim", type="guideline", metadata={"learning": {}})
    snapshot = SourceSnapshot(
        status="available",
        source_id="source",
        conversation_id="conversation",
        revision="1",
        events=[SourceEvent(id="event", message={"role": "user", "content": "claim"})],
    )
    initial = service._combined(entity, [snapshot])
    entity.metadata["learning"]["combined_assessment"] = initial
    assert service._combined(entity, [snapshot]) == initial
    assert service.judge.assess.call_count == 1
    service.judge.version = "policy-v2"
    service.judge.assess.return_value = SupportDecision(supported=False)
    reassessed = service._combined(entity, [snapshot])
    assert not reassessed["supported"]
    assert reassessed["assessment_version"] == "policy-v2"
    assert service.judge.assess.call_count == 2


def test_unsupported_assessment_cached_until_version_or_claim_changes():
    from unittest.mock import Mock
    from altk_evolve.learning.evidence import SourceSnapshot, SourceEvent
    from altk_evolve.learning.verification import EvidenceService, EvidenceSupport, SupportDecision

    service = object.__new__(EvidenceService)
    service.judge = Mock(version="v1")
    service.judge.assess.return_value = SupportDecision(supported=False)
    snapshot = SourceSnapshot(
        status="available",
        source_id="source",
        conversation_id="conversation",
        revision="1",
        events=[SourceEvent(id="event", message={"role": "user", "content": "Check PACKAGE-42."})],
    )
    reference = EvidenceReference(
        source_id="source",
        conversation_id="conversation",
        event_ids=["event"],
        source_revision="1",
        source_ref="root",
        content_digest=snapshot.content_digest,
    )
    entity = Entity(type="guideline", content="Invented fallback")
    support = service._assess(None, entity, EvidenceSupport(reference=reference, state="pending"), snapshot=snapshot)
    for _ in range(3):
        assert service._assess(None, entity, support, snapshot=snapshot) == support
    assert service.judge.assess.call_count == 1
    service.judge.version = "v2"
    support = service._assess(None, entity, support, snapshot=snapshot)
    assert service.judge.assess.call_count == 2
    entity.content = "Changed candidate"
    service._assess(None, entity, support, snapshot=snapshot)
    assert service.judge.assess.call_count == 3


def test_conversation_url_is_optional_navigation_metadata():
    fields = dict(source_id="s", conversation_id="c", event_ids=["e"], source_revision="1", content_digest="a" * 64, source_ref="r")
    legacy = EvidenceReference(**fields)
    assert "conversation_url" not in legacy.model_dump(mode="json")
    linked = EvidenceReference(**fields, conversation_url="https://agent.example/chats/c?turn=4#message")
    assert EvidenceReference.model_validate_json(linked.model_dump_json()).conversation_url == linked.conversation_url
    assert linked.content_digest == legacy.content_digest


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "file:///tmp/a",
        "//agent.example/c",
        "https://user:secret@agent.example/c",  # pragma: whitelist secret - dummy credentials to test URL rejection
        "https://agent.example/\nc",
        "https://agent.example/\\c",
    ],
)
def test_conversation_url_rejects_non_navigation_urls(url):
    from altk_evolve.learning.models import validate_conversation_url

    with pytest.raises(ValueError):
        validate_conversation_url(url)
