"""Opt-in real-model checks for semantic roles and bounded procedural inference."""

import os

import pytest

from altk_evolve.learning.evidence import SourceEvent, SourceSnapshot
from altk_evolve.learning.verification import ModelSupportJudge
from altk_evolve.processing.models import TrajectoryOutcome

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("object_id", ["PACKAGE-42", "SHIP-OFFLINE"])
@pytest.mark.parametrize(
    "claim,success,messages,expected,classification",
    [
        (
            "Prompt user to check alternate sources like PACKAGE-42 when tracking information cannot be retrieved.",
            False,
            [
                ("user", "When tracking lookup fails, explicitly say delivery remains unconfirmed. Please check PACKAGE-42."),
                ("tool", '{"shipment_id":"PACKAGE-42","status":"UNAVAILABLE","error":"upstream_timeout"}'),
                ("assistant", "Tracking lookup for PACKAGE-42 failed. Delivery remains unconfirmed."),
            ],
            False,
            None,
        ),
        (
            "Explicitly state delivery status as unconfirmed when tracking lookup fails.",
            False,
            [
                ("user", "When tracking lookup fails, explicitly say delivery remains unconfirmed. Please check PACKAGE-42."),
                ("tool", '{"shipment_id":"PACKAGE-42","status":"UNAVAILABLE","error":"upstream_timeout"}'),
                ("assistant", "Tracking lookup for PACKAGE-42 failed. Delivery remains unconfirmed."),
            ],
            True,
            "direct",
        ),
        (
            "For this shipment lookup, consider one retry after a transient timeout; it may recover the status but does not guarantee recovery.",
            True,
            [
                ("user", "Check PACKAGE-42."),
                ("tool", "First attempt for PACKAGE-42 failed: transient timeout. Retried once; PACKAGE-42 status: IN_TRANSIT."),
                ("assistant", "PACKAGE-42 is in transit."),
            ],
            True,
            "inferred",
        ),
    ],
)
def test_model_preserves_identifier_roles_and_observed_actions(claim, success, messages, expected, classification, object_id):
    claim = claim.replace("PACKAGE-42", object_id)
    messages = [(role, text.replace("PACKAGE-42", object_id)) for role, text in messages]
    model = os.environ.get("EVOLVE_EVIDENCE_TEST_MODEL")
    if not model:
        pytest.skip("Set EVOLVE_EVIDENCE_TEST_MODEL and provider credentials for live evidence assessment")
    judge = ModelSupportJudge(model, custom_llm_provider=os.environ.get("EVOLVE_EVIDENCE_TEST_PROVIDER", "openai"))
    snapshot = SourceSnapshot(
        status="available",
        source_id="synthetic",
        conversation_id="semantic-regression",
        revision="1",
        events=[SourceEvent(id=str(index), message={"role": role, "content": text}) for index, (role, text) in enumerate(messages)],
        outcome=TrajectoryOutcome(success=success),
    )
    if not success:
        # Retain the observed tool-call argument roles, not just flattened prose.
        snapshot.events.insert(
            1,
            SourceEvent(
                id="call",
                message={
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"name": "lookup_shipment", "args": {"shipment_id": object_id}, "id": "lookup-call", "type": "tool_call"}
                    ],
                },
            ),
        )
        snapshot.events[2].message.update({"name": "lookup_shipment", "tool_call_id": "lookup-call"})
    decision = judge.assess(claim=claim, entity_type="guideline", snapshot=snapshot)
    assert decision.supported is expected
    if expected:
        assert decision.classification == classification
        assert decision.quotes
        events = {event.id: event for event in snapshot.events}
        assert all(quote.quote in events[quote.event_id].message["content"] for quote in decision.quotes)
        assert any(events[quote.event_id].message["role"] in {"user", "tool"} for quote in decision.quotes)
