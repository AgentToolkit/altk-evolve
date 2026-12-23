"""First-party processors use exactly the public processor contract."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from collections.abc import Callable
from typing import Any, ClassVar, Literal, Self, cast

from pydantic import BaseModel, Field, model_validator

from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.processing.models import ProcessorContext, ProcessorResult, Trajectory
from altk_evolve.schema.core import Entity
from altk_evolve.schema.guidelines import GuidelineGenerationResult


def _analysis_defaults() -> dict:
    import yaml

    path = Path(__file__).parents[1] / "llm/guidelines/consistency_analyzer/agent_config.yaml"
    return cast(dict, yaml.safe_load(path.read_text()))


def _evolve_config():
    from altk_evolve.config.evolve import evolve_config

    return evolve_config


def _llm_settings():
    from altk_evolve.config.llm import llm_settings

    return llm_settings


class GuidelineConfig(GuidelineRuntime):
    guidelines_mode: Literal["standard", "consistency", "all"] = "standard"
    consistency_method: Literal["fast", "accurate"] = "fast"
    # Each default reads only its own setting. Building a whole runtime from the environment would
    # also bring along, and fail on, settings this profile overrides.
    guidelines_model: str = Field(default_factory=lambda: _llm_settings().guidelines_model)
    custom_llm_provider: str | None = Field(default_factory=lambda: _llm_settings().custom_llm_provider)
    segmentation_enabled: bool = Field(default_factory=lambda: _evolve_config().segmentation_enabled)
    trajectory_max_steps: int = Field(default_factory=lambda: _evolve_config().trajectory_max_steps, ge=1)
    trajectory_max_step_chars: int = Field(default_factory=lambda: _evolve_config().trajectory_max_step_chars, ge=1)
    trajectory_tail_steps: int = Field(default_factory=lambda: _evolve_config().trajectory_tail_steps, ge=0)
    guidelines_prompt: str = Field(default_factory=lambda: _evolve_config().guidelines_prompt)
    # Consistency methods only: a renderer registered under this name (see
    # altk_evolve.llm.guidelines.trajectory_renderers) replaces the default trajectory
    # rendering in the generation prompt. Resolved when a trajectory is processed, so the
    # renderer's package only has to be importable where processing runs.
    trajectory_renderer: str | None = Field(default=None, min_length=1)

    # Keys added since GuidelineProcessor version "1" was first published, mapped to the
    # behaviour of a revision stored without them, so ProcessingManager.resolve() can still
    # replay it. These are the historical constants, not the defaults above, which follow the
    # env. Declared on the schema, not the processor, so it travels with these fields.
    config_additions: ClassVar[dict[str, Any]] = {
        "trajectory_max_steps": 50,
        "trajectory_max_step_chars": 2000,
        "trajectory_tail_steps": 0,
        # Added together: both default to no-op so a revision stored before these
        # fields existed replays identically with these values filled in.
        "extra_analysis_sentence": None,
        # Stored as list even though the model type is `tuple[str, ...]`: the serialized
        # manifest coerces tuples to lists, so the back-fill must write what a validated
        # manifest would produce — else the identity check at the end of resolve() fails.
        "extra_instructions": [],
        "guidelines_prompt": "default",
        # None keeps the default rendering a revision stored without it used.
        "trajectory_renderer": None,
    }

    @model_validator(mode="after")
    def _check_prompt(self):
        # Only the standard generator renders guidelines_prompt; a consistency-only profile
        # records it without using it, so a bad name there must not block the profile.
        if self.guidelines_mode in ("standard", "all"):
            from altk_evolve.config.guideline_prompts import resolve_guidelines_prompt

            try:
                resolve_guidelines_prompt(self.guidelines_prompt)
            except ValueError as e:
                if "guidelines_prompt" in self.model_fields_set:
                    raise
                # Not set by this profile: the name came from the environment.
                raise ValueError(f"EVOLVE_GUIDELINES_PROMPT={self.guidelines_prompt!r} is not a usable prompt: {e}") from e
        return self

    @model_validator(mode="after")
    def capture_analysis(self):
        if self.guidelines_mode != "standard" and self.consistency_method == "accurate":
            captured_keys = {"max_samples", "max_steps", "high_uncertainty_threshold", "aggregation", "skip_on_no_uncertainty", "agents"}
            data = (
                dict(self.analysis_config)
                if self.analysis_config is not None and captured_keys <= self.analysis_config.keys()
                else {**_analysis_defaults(), **(self.analysis_config or {})}
            )
            for key, limit in (("max_samples", 100), ("max_steps", 1000)):
                value = data[key]
                if type(value) is not int or not 1 <= value <= limit:
                    raise ValueError(f"{key} must be an integer between 1 and {limit}")
            threshold = data["high_uncertainty_threshold"]
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold <= 1:
                raise ValueError("high_uncertainty_threshold must be in (0, 1]")
            if data["aggregation"] not in ("mean", "rms", "geo_mean", "product"):
                raise ValueError("Unknown consistency aggregation")
            if type(data["skip_on_no_uncertainty"]) is not bool:
                raise ValueError("skip_on_no_uncertainty must be a boolean")
            if not isinstance(data["agents"], list) or not data["agents"]:
                raise ValueError("agents must be a nonempty list")
            from altk_evolve.llm.guidelines.consistency_analyzer.consistency_metric import _REMOVED_METRIC_REPLACEMENTS

            for agent in data["agents"]:
                if not isinstance(agent, dict) or not agent.get("name") or not agent.get("response_type"):
                    raise ValueError("Each agent requires name and response_type")
                structured = agent["response_type"] in ("json", "react", "react_aw", "thought_code", "tool_calls")
                if agent["response_type"] in ("text", "code") or (structured and "fields" not in agent and "alternates" not in agent):
                    metric = agent.get("metric")
                    if not isinstance(metric, str) or not metric.strip():
                        raise ValueError(f"Agent {agent['name']} with response_type {agent['response_type']} requires a metric")
                    if metric in _REMOVED_METRIC_REPLACEMENTS:
                        replacement = _REMOVED_METRIC_REPLACEMENTS[metric]
                        raise ValueError(f"Agent {agent['name']} uses removed consistency metric '{metric}'; use '{replacement}' instead.")
                # Nested field/alternate metrics would otherwise fail at
                # get_consistency_by_metric() dispatch time, with the same message but
                # only on the step that reaches a non-empty sample set. Reject at profile
                # publication so a bad config can't ship, by walking agent["fields"] and
                # the "fields" lists under every entry of agent["alternates"].
                nested_fields: list[Any] = list(agent.get("fields") or [])
                for alternate in agent.get("alternates") or []:
                    if isinstance(alternate, dict):
                        nested_fields.extend(alternate.get("fields") or [])
                for field in nested_fields:
                    if not isinstance(field, dict):
                        continue
                    nested_metric = field.get("metric")
                    if nested_metric in _REMOVED_METRIC_REPLACEMENTS:
                        replacement = _REMOVED_METRIC_REPLACEMENTS[nested_metric]
                        raise ValueError(
                            f"Agent {agent['name']} uses removed consistency metric '{nested_metric}'; use '{replacement}' instead."
                        )
            object.__setattr__(self, "analysis_config", data)
        return self


def _message_text(content: Any) -> str | None:
    """A message's text: string content, or its text blocks joined; None when it has none."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        return "\n".join(texts) if texts else None
    return None


def _inference_ir(trajectory: Trajectory) -> dict | None:
    """The consistency IR for a trajectory's captured calls, or None to derive one from messages.

    Steps are deep-copied: analysis writes samples and scores into the IR in place, and the
    trajectory must stay as the caller built it.
    """
    if not trajectory.inference_steps:
        return None
    # The task is the first user message, in the supporting history and then the new
    # messages (the order the derived IR uses), that is not marked as context the agent was
    # shown before its task (``evolve_context: true``, e.g. a few-shot example written as an
    # earlier conversation); it becomes the guidelines' task description (the generation
    # prompt's task, and what consolidation clusters and retrieval rank on). A task message
    # may carry ``evolve_task_description``: the task itself, without the boilerplate its
    # content wraps it in (a fixed lead-in, the user's identity), which would otherwise make
    # every task look alike. The override is read whatever form the content takes; without
    # one, the task is that message's text (a string, or its text blocks), so a later user
    # message never stands in for it.
    task = None
    for message in [*trajectory.context_messages, *trajectory.messages]:
        if message.get("role") != "user" or message.get("evolve_context"):
            continue
        override = message.get("evolve_task_description")
        task = override if isinstance(override, str) and override.strip() else _message_text(message.get("content"))
        break
    return {
        "task": task or "Task instruction not provided",
        "name": f"Trajectory {str(trajectory.trace_id or '')[:8]}",
        "steps": deepcopy(trajectory.inference_steps),
    }


def _named_renderer(name: str | None, trajectory: dict, ir: dict | None) -> Callable[..., str | None] | None:
    if name is None:
        return None
    from altk_evolve.llm.guidelines.trajectory_renderers import build_trajectory_renderer

    return build_trajectory_renderer(name, trajectory, ir)


class GuidelineProcessor:
    id: ClassVar[str] = "evolve.guidelines"
    api_version: ClassVar[int] = 1
    version: ClassVar[str] = "1"  # Bump for incompatible processor changes, independently of package releases.
    config_model: ClassVar[type[BaseModel]] = GuidelineConfig

    def __init__(self, steps: tuple[tuple[str, Callable[[Trajectory], list[GuidelineGenerationResult]]], ...]):
        self._steps = steps

    @classmethod
    def from_config(cls, config: BaseModel) -> Self:
        """Select generation steps once using this trajectory's resolved settings."""
        from altk_evolve.llm.guidelines.guidelines import generate_guidelines
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines, generate_consistency_guidelines_fast

        config = GuidelineConfig.model_validate(config)
        options = GuidelineRuntime.model_validate(config.model_dump(include=set(GuidelineRuntime.model_fields)))
        steps: list[tuple[str, Callable[[Trajectory], list[GuidelineGenerationResult]]]] = []
        if config.guidelines_mode in ("standard", "all"):
            steps.append(
                (
                    "standard",
                    lambda trajectory: generate_guidelines(
                        trajectory.messages,
                        context_messages=trajectory.context_messages,
                        options=options,
                        outcome=trajectory.outcome,
                        rules=trajectory.rules,
                    ),
                )
            )
        if config.guidelines_mode in ("consistency", "all"):
            renderer_name = config.trajectory_renderer
            if config.consistency_method == "fast":

                def consistency_fast(trajectory: Trajectory) -> list[GuidelineGenerationResult]:
                    data = trajectory.model_dump()
                    extra: dict[str, Any] = {}
                    if renderer_name is not None:
                        extra["trajectory_renderer"] = _named_renderer(renderer_name, data, None)
                    return generate_consistency_guidelines_fast(data, options=options, **extra)

                steps.append(("consistency-fast", consistency_fast))
            else:

                def consistency_accurate(trajectory: Trajectory) -> list[GuidelineGenerationResult]:
                    data = trajectory.model_dump()
                    ir = _inference_ir(trajectory)
                    # Only what is in use is passed, so the call is unchanged for trajectories
                    # without captured calls under a profile without a renderer.
                    extra: dict[str, Any] = {}
                    if ir is not None:
                        extra["trajectory_ir"] = ir
                    if renderer_name is not None:
                        extra["trajectory_renderer"] = _named_renderer(renderer_name, data, ir)
                    return generate_consistency_guidelines(data, options=options, **extra)

                steps.append(("consistency", consistency_accurate))
        return cls(tuple(steps))

    def process(self, trajectory: Trajectory, *, context: ProcessorContext) -> ProcessorResult:
        """Run the selected generators on this bounded contribution."""
        batches = [(method, generate(trajectory)) for method, generate in self._steps]
        # A known outcome is authoritative; otherwise caller metadata may carry evidence.
        evidence = {} if trajectory.outcome is None else {"evidence": "success" if trajectory.outcome.success else "failure"}
        entities = [
            Entity(
                type="guideline",
                content=guideline.content,
                metadata={
                    **trajectory.metadata,
                    "source_task_id": trajectory.trace_id or context.operation_id,
                    "task_description": result.task_description,
                    "support": 1,
                    **guideline.model_dump(exclude={"content", "support", "evidence"}),
                    "generation_method": method,
                    **evidence,
                },
            )
            for method, results in batches
            for result in results
            for guideline in result.guidelines
        ]
        return ProcessorResult(entities=entities, enable_conflict_resolution=True)
