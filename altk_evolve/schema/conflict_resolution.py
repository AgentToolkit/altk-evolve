from altk_evolve.schema.core import RecordedEntity
from pydantic import BaseModel, Field
from typing import Literal


class SimpleEntity(BaseModel):
    """Derived from either a `Entity` or `RecordedEntity`. Optimized for LLM-based conflict resolution."""

    id: str = Field(description="The unique ID of an entity.")
    type: str = Field(description="The type of the entity.")
    content: str | list | dict = Field(description="The content of the entity.")
    # Set only for guidelines, and only with EVOLVE_TRIGGER_AS_CONDITION on; left out of the
    # prompt otherwise (see get_update_entities_messages), so the prompt is unchanged.
    trigger: str | None = Field(default=None, description="When the guideline applies.")

    @staticmethod
    def from_recorded_entities(entities: list[RecordedEntity], *, include_trigger: bool = False) -> list["SimpleEntity"]:
        return [
            SimpleEntity(
                id=entity.id,
                type=entity.type,
                content=entity.content,
                trigger=(str((entity.metadata or {}).get("trigger") or "") or None)
                if include_trigger and entity.type == "guideline"
                else None,
            )
            for entity in entities
        ]


class EntityUpdate(BaseModel):
    """Produced by the LLM, to be processed by a entity backend."""

    id: str = Field(description="The unique ID of an entity.")
    type: str = Field(description="The type of the entity.")
    content: str | list | dict = Field(description="The content of the entity.")
    event: Literal["ADD", "UPDATE", "DELETE", "NONE"] = Field(description="The type of update operation to perform.")
    old_entity: str | None = Field(default=None, description="The entity before it was updated.")
    metadata: dict = Field(default_factory=dict, description="Arbitrary metadata which is related to the entity.")

    incoming_ids: list[str] = Field(
        default_factory=list, description="IDs of incoming entities supporting this decision; empty for unrelated NONE results."
    )
    supersedes: bool = Field(default=False, description="True only when new evidence replaces rather than supplements the old memory.")
