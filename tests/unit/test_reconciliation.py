"""Reconciliation rules operate on independent snapshots without backend services."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest

from altk_evolve.backend.reconciliation import reconcile_decisions, attach_processing_provenance, prepare_additions
from altk_evolve.schema.core import Entity, RecordedEntity
from altk_evolve.schema.conflict_resolution import EntityUpdate
from altk_evolve.schema.exceptions import EvolveException
from altk_evolve.schema.provenance import attach_sources

pytestmark = pytest.mark.unit
OBSERVED = datetime(2026, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize("references", [[], ["incoming"], ["incoming", "incoming"]])
def test_discarded_incoming_can_reference_itself(references):
    incoming = [RecordedEntity(id="incoming", type="fact", content="discard", created_at=OBSERVED)]
    decision = EntityUpdate(id="incoming", type="fact", content="discard", event="NONE", incoming_ids=references)
    assert reconcile_decisions(incoming, {}, [decision], "fact", OBSERVED) == []


def test_discarded_incoming_cannot_claim_another_source():
    incoming = [RecordedEntity(id=identifier, type="fact", content="discard", created_at=OBSERVED) for identifier in ["one", "two"]]
    decision = EntityUpdate(id="one", type="fact", content="discard", event="NONE", incoming_ids=["two"])
    with pytest.raises(EvolveException, match="attached sources to a discarded"):
        reconcile_decisions(incoming, {}, [decision], "fact", OBSERVED)


@pytest.mark.parametrize("event", ["ADD", "UPDATE", "NONE", "DELETE"])
def test_reconciliation_is_deterministic_and_does_not_alias_inputs(event):
    incoming = [
        RecordedEntity(
            id="incoming",
            type="fact",
            content={"value": ["new"]},
            created_at=OBSERVED,
            metadata={"user_id": "alice", "thread_id": "second"},
        )
    ]
    stored = {
        "stored": RecordedEntity(
            id="stored",
            type="fact",
            content={"value": ["old"]},
            created_at=OBSERVED,
            metadata={"user_id": "alice", "thread_id": "first", "legal_hold": True},
        )
    }
    decisions = [
        EntityUpdate(
            id="incoming" if event == "ADD" else "stored",
            type="fact",
            content={"value": ["model"]},
            event=event,
            incoming_ids=["incoming"],
            metadata={"user_id": "bob"},
        )
    ]
    original = deepcopy((incoming, stored, decisions))
    changes = reconcile_decisions(incoming, stored, decisions, "fact", OBSERVED)
    assert changes == reconcile_decisions(incoming, stored, decisions, "fact", OBSERVED)
    assert (incoming, stored, decisions) == original
    assert changes[0].metadata["user_id"] == "alice"
    assert changes[0].metadata["sources"][-1]["associated_at"] == OBSERVED.isoformat()
    if event != "ADD":
        assert changes[0].metadata["legal_hold"] is True
    if event == "NONE":
        assert changes[0].content == stored["stored"].content
    changes[0].content["value"].append("mutated")
    changes[0].metadata["sources"][0]["conversation_id"] = "mutated"
    changes[0].incoming_ids.append("mutated")
    assert (incoming, stored, decisions) == original


def test_processing_provenance_preserves_history_without_aliasing():
    stored = {
        "stored": RecordedEntity(
            id="stored",
            type="fact",
            content="fact",
            created_at=OBSERVED,
            metadata={"processing": {"revision": 1}, "processing_history": [{"revision": 0}]},
        )
    }
    changes = [EntityUpdate(id="stored", type="fact", content="updated", event="UPDATE")]
    provenance = {"revision": 2, "plugins": ["facts"]}
    original = deepcopy((stored, changes, provenance))
    result = attach_processing_provenance(changes, stored, provenance)
    assert result[0].metadata["processing_history"] == [{"revision": 0}, {"revision": 1}]
    result[0].metadata["processing_history"][0]["revision"] = 99
    result[0].metadata["processing"]["plugins"].append("other")
    assert (stored, changes, provenance) == original


def test_append_path_is_deterministic_and_copies_nested_content():
    entities = [Entity(type="fact", content={"value": []}, metadata={"thread_id": "conversation"})]
    result = prepare_additions(entities, "fact", OBSERVED)
    assert result == prepare_additions(entities, "fact", OBSERVED)
    assert result[0].metadata["memory_revision"] == 1
    result[0].content["value"].append("mutation")
    assert entities[0].content == {"value": []}


def _source(conversation, associated_at, status="supporting"):
    return {
        "conversation_id": conversation,
        "task_id": None,
        "user_id": "alice",
        "agent_id": "a",
        "status": status,
        "associated_at": associated_at,
    }


def test_only_moved_associations_keep_their_earlier_times():
    earlier = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    entities = [Entity(type="guideline", content="moved", metadata={"sources": [_source("one", earlier)]})]
    moved = prepare_additions(entities, "guideline", OBSERVED, carry_association_times=True)[0].metadata["sources"]
    assert [s["associated_at"] for s in moved] == [earlier]
    # Any other writer is making a new association, however it is dated, so receipts
    # recorded before this write cannot apply to it.
    written = prepare_additions(entities, "guideline", OBSERVED)[0].metadata["sources"]
    assert [s["associated_at"] for s in written] == [OBSERVED.isoformat()]


@pytest.mark.parametrize("carry", [True, False])
@pytest.mark.parametrize("supplied", ["2999-01-01T00:00:00+00:00", "2026-01-01T00:00:00", "not-a-time", 1767225600])
def test_append_path_restamps_untrustworthy_association_times(supplied, carry):
    # Only a valid earlier time is kept; anything else could hold off every receipt.
    entities = [Entity(type="guideline", content="moved", metadata={"sources": [_source("one", supplied)]})]
    sources = prepare_additions(entities, "guideline", OBSERVED, carry_association_times=carry)[0].metadata["sources"]
    assert [s["associated_at"] for s in sources] == [OBSERVED.isoformat()]


def test_duplicate_associations_combine_conservatively():
    earlier, later = datetime(2026, 1, 1, tzinfo=UTC).isoformat(), datetime(2026, 6, 1, tzinfo=UTC).isoformat()
    members = [
        Entity(type="guideline", content="a", metadata={"sources": [_source("one", earlier)]}),
        Entity(type="guideline", content="b", metadata={"sources": [_source("one", later, status="superseded")]}),
    ]
    for ordered in (members, members[::-1]):
        (source,) = attach_sources({}, None, ordered, associated_at=OBSERVED, carry_association_times=True)["sources"]
        # Still supporting if either record was; aged from the later association.
        assert (source["status"], source["associated_at"]) == ("supporting", later)
    superseded = [
        Entity(type="guideline", content=m.content, metadata={"sources": [{**m.metadata["sources"][0], "status": "superseded"}]})
        for m in members
    ]
    for ordered in (superseded, superseded[::-1]):
        (source,) = attach_sources({}, None, ordered, associated_at=OBSERVED, carry_association_times=True)["sources"]
        # Superseded by both records stays superseded.
        assert (source["status"], source["associated_at"]) == ("superseded", later)


def test_partly_timestamped_associations_take_the_entity_time_only_where_missing():
    from altk_evolve.schema.provenance import with_association_times

    earlier, created = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)
    legacy = {key: value for key, value in _source("two", None).items() if key != "associated_at"}
    member = RecordedEntity(
        id="1",
        type="guideline",
        content="m",
        created_at=created,
        metadata={"sources": [_source("one", earlier.isoformat()), legacy]},
    )
    (timed,) = with_association_times([member])
    assert {s["conversation_id"]: s["associated_at"] for s in timed.metadata["sources"]} == {
        "one": earlier.isoformat(),
        "two": created.isoformat(),
    }
    assert "associated_at" not in member.metadata["sources"][1]


def test_a_fresh_observation_repairs_a_stored_future_time():
    # The later of two records normally wins, but a stored future time would hold off
    # every receipt for this conversation; a new observation must replace it.
    stored = "2999-01-01T00:00:00+00:00"
    old = RecordedEntity(
        id="1",
        type="fact",
        content="x",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        metadata={"user_id": "alice", "agent_id": "a", "sources": [_source("one", stored)]},
    )
    incoming = Entity(type="fact", content="x", metadata={"user_id": "alice", "agent_id": "a", "thread_id": "one"})
    (source,) = attach_sources({}, old, [incoming], associated_at=OBSERVED)["sources"]
    assert (source["status"], source["associated_at"]) == ("supporting", OBSERVED.isoformat())


# --- EVOLVE_CONFLICT_RESOLUTION_KEEP_SOURCE_TASKS -----------------------------------------------


def _guideline(identifier, task, **metadata):
    return RecordedEntity(
        id=identifier,
        type="guideline",
        content=f"advice {identifier}",
        created_at=OBSERVED,
        metadata={"task_description": task, **metadata},
    )


def _merge(event, incoming, stored, keep_source_tasks=True, entity_type="guideline"):
    decision = EntityUpdate(id=stored.id, type=entity_type, content="merged", event=event, incoming_ids=[entity.id for entity in incoming])
    (change,) = reconcile_decisions(incoming, {stored.id: stored}, [decision], entity_type, OBSERVED, keep_source_tasks=keep_source_tasks)
    return change.metadata


@pytest.mark.parametrize("event", ["UPDATE", "NONE"])
def test_a_merge_keeps_the_stored_and_every_incoming_task(event):
    stored = _guideline("stored", "Drop an unused table")
    incoming = [_guideline("one", "Truncate a log table"), _guideline("two", "Drop an unused table"), _guideline("three", "Add an index")]

    metadata = _merge(event, incoming, stored)

    assert metadata["source_tasks"] == ["Drop an unused table", "Truncate a log table", "Add an index"]


@pytest.mark.parametrize("event", ["UPDATE", "NONE"])
def test_a_single_contributor_no_longer_drops_the_stored_task(event):
    stored = _guideline("stored", "Drop an unused table")

    metadata = _merge(event, [_guideline("one", "Truncate a log table")], stored)

    # The contributor's task_description still replaces the stored one, as before; the stored
    # task survives in source_tasks, which retrieval and consolidation read.
    assert metadata["task_description"] == "Truncate a log table"
    assert metadata["source_tasks"] == ["Drop an unused table", "Truncate a log table"]


def test_earlier_source_tasks_are_kept_first():
    stored = _guideline("stored", "Drop an unused table", source_tasks=["Restore a backup", "Drop an unused table"])

    metadata = _merge("UPDATE", [_guideline("one", "Truncate a log table", source_tasks=["Revoke a user's access"])], stored)

    assert metadata["source_tasks"] == ["Restore a backup", "Drop an unused table", "Revoke a user's access", "Truncate a log table"]


def test_one_task_writes_no_source_tasks():
    metadata = _merge("UPDATE", [_guideline("one", "Drop an unused table")], _guideline("stored", "Drop an unused table"))

    assert "source_tasks" not in metadata


def test_off_the_metadata_is_written_as_before():
    stored = _guideline("stored", "Drop an unused table")
    incoming = [_guideline("one", "Truncate a log table")]

    assert _merge("UPDATE", incoming, stored, keep_source_tasks=False) == {
        key: value for key, value in _merge("UPDATE", incoming, stored).items() if key != "source_tasks"
    }
    assert "source_tasks" not in _merge("UPDATE", incoming, stored, keep_source_tasks=False)


def test_other_entity_types_get_no_source_tasks():
    stored = RecordedEntity(id="stored", type="fact", content="x", created_at=OBSERVED, metadata={"task_description": "a"})
    incoming = [RecordedEntity(id="one", type="fact", content="y", created_at=OBSERVED, metadata={"task_description": "b"})]

    assert "source_tasks" not in _merge("UPDATE", incoming, stored, entity_type="fact")


@pytest.mark.parametrize("enabled", [True, False])
def test_the_backend_reads_the_setting(tmp_path, monkeypatch, enabled):
    from altk_evolve.backend.filesystem import FilesystemEntityBackend
    from altk_evolve.config.filesystem import FilesystemSettings

    monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.conflict_resolution_keep_source_tasks", enabled)
    backend = FilesystemEntityBackend(FilesystemSettings(data_dir=str(tmp_path)))
    backend.create_namespace("n")
    backend.update_entities("n", [Entity(type="guideline", content="advice", metadata={"task_description": "Drop an unused table"})], False)

    def merge(old, new, **kwargs):
        return [EntityUpdate(id=old[0].id, type="guideline", content="advice", event="UPDATE", incoming_ids=[new[0].id])]

    monkeypatch.setattr("altk_evolve.llm.conflict_resolution.conflict_resolution.resolve_conflicts", merge)
    backend.update_entities("n", [Entity(type="guideline", content="advice", metadata={"task_description": "Truncate a log table"})])

    (stored,) = backend.scan_entities("n")
    assert stored.metadata.get("source_tasks") == (["Drop an unused table", "Truncate a log table"] if enabled else None)
