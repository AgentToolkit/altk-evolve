from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path
from typing import Literal

from altk_evolve.config.hooks import HooksConfig


class EvolveConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EVOLVE_", env_file=".env", extra="ignore")
    backend: Literal["milvus", "filesystem", "postgres"] = "filesystem"
    namespace_id: str = "evolve"
    settings: BaseSettings | None = None
    clustering_threshold: float = 0.80
    segmentation_enabled: bool = False
    # Trajectory rendering limits, applied by parse_openai_agents_trajectory: the standard
    # path, segmentation, and the fast consistency method. Not the accurate consistency
    # method, whose renderer keeps its own 50-step / 500-character window. Defaults
    # reproduce the previously hard-coded 50 steps / 2000 characters, head-only.
    #   trajectory_tail_steps  - how much of the step budget is reserved for the *end* of a
    #                            long run. 0 (default) keeps today's head-only truncation;
    #                            raise it to keep the final steps, which is where a run's
    #                            outcome is, at the cost of the middle.
    trajectory_max_steps: int = Field(default=50, ge=1)
    trajectory_max_step_chars: int = Field(default=2000, ge=1)
    trajectory_tail_steps: int = Field(default=0, ge=0)
    # Name of the prompt the standard guideline generator renders: one shipped with Evolve, or
    # one in guidelines_prompts_dir. See altk_evolve/config/guideline_prompts.py.
    guidelines_prompt: str = "default"
    # List the tools passed with the trajectory (the same ones the consistency pipelines use:
    # Trajectory.tools, save_trajectory's tools argument, the Phoenix span tool definitions)
    # in the standard generation prompt. Off by default, so a run with it off is the baseline:
    # the prompt is the same as before. A trajectory without tools is unaffected either way.
    guidelines_include_tools: bool = False
    # A directory of the deployment's own prompts, <name>.jinja2, selectable by name alongside
    # the shipped ones. Set only from the environment, never by a processing profile.
    guidelines_prompts_dir: Path | None = None
    retention_scheduler_enabled: bool = True
    retention_poll_seconds: float = Field(default=10, gt=0)
    retention_max_workers: int = Field(default=1, ge=1)
    hooks: HooksConfig = Field(default_factory=HooksConfig)
    # Consolidation dosage knobs (see docs: capability-dependent dosage).
    #   none     - skip consolidation entirely
    #   lossless - merge only equivalent guidelines; conserve support (default)
    #   lossy    - merge more aggressively (fewer, broader guidelines); support still conserved
    # Support-threshold *filtering* (sup2/sup3) is applied non-destructively at selection
    # time, not by deleting entities here.
    consolidation_mode: Literal["none", "lossless", "lossy"] = "lossless"
    lossy_target_num_guidelines: int = 12
    # What consolidation clusters on:
    #   task_description - the task each guideline was learned on (default); guidelines
    #                      without one are left out
    #   guideline_text   - the guideline's own text, so the same advice learned on
    #                      dissimilar tasks can merge. Calibrate clustering_threshold for it:
    #                      guidelines share phrasing, so unrelated ones can still score high.
    clustering_key: Literal["task_description", "guideline_text"] = "task_description"
    # Split clusters larger than this into chunks of nearest neighbours, so a chain of
    # pairwise matches cannot send hundreds of guidelines to one merge call. None = unbounded.
    consolidation_max_cluster_size: int | None = Field(default=None, ge=2)
    # Re-cluster and merge again until a round reduces nothing or this many rounds have run.
    consolidation_max_rounds: int = Field(default=1, ge=1)
    # Dosage-aware retrieval knobs (see docs: capability-dependent dosage).
    #   static    - inject the whole playbook (best for strong models; current default behavior)
    #   retrieval - inject core (>= core_support distinct source tasks) + top-k task-relevant guidelines
    # Default is "static" so existing get_guidelines callers are unaffected; set "retrieval"
    # to opt get_guidelines into the dosage-aware path.
    injection_mode: Literal["static", "retrieval"] = "static"
    retrieval_top_k: int = Field(default=10, ge=0)
    core_support: int = Field(default=3, ge=1)
    # Non-destructive sup2/sup3 floor on the candidate pool. Constrained to <= core_support
    # (see validator below) so it can never drop a guideline that qualifies for the core.
    min_support: int = Field(default=1, ge=1)
    retrieval_similarity_key: Literal["source_task", "guideline_text"] = "source_task"
    retrieval_near_core_thresh: float = Field(default=0.75, ge=0.0, le=1.0)
    retrieval_dedup_thresh: float = Field(default=0.90, ge=0.0, le=1.0)
    evidence_filter: Literal["all", "success", "failure"] = "all"
    # When conflict resolution UPDATEs a stored guideline, or reaffirms it (NONE), with incoming
    # guidelines learned on other tasks, record every task in metadata.source_tasks. Otherwise
    # the stored guideline keeps one task_description (the incoming one when a single guideline
    # contributes), and retrieval by source task no longer finds it for its earlier tasks.
    # Off by default: the metadata is written as before.
    conflict_resolution_keep_source_tasks: bool = False

    @field_validator("guidelines_prompts_dir", mode="before")
    @classmethod
    def _empty_prompts_dir_is_unset(cls, value: object) -> object:
        # EVOLVE_GUIDELINES_PROMPTS_DIR= would otherwise become Path(""), the current directory.
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _check_trajectory_window(self) -> "EvolveConfig":
        if self.trajectory_tail_steps >= self.trajectory_max_steps:
            raise ValueError(
                f"trajectory_tail_steps ({self.trajectory_tail_steps}) must be < trajectory_max_steps "
                f"({self.trajectory_max_steps}); the tail is carved out of the step budget, so a tail "
                "that consumes all of it would leave no steps from the start of the run."
            )
        return self

    @model_validator(mode="after")
    def _check_support_thresholds(self) -> "EvolveConfig":
        if self.min_support > self.core_support:
            raise ValueError(
                f"min_support ({self.min_support}) must be <= core_support ({self.core_support}); "
                "a floor above the core threshold would drop guidelines that qualify for the core."
            )
        return self


# to reload settings call evolve_config.__init__()
evolve_config = EvolveConfig()
