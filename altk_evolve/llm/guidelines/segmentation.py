import json
import logging
from json import JSONDecodeError
from pathlib import Path

from jinja2 import Template
from litellm import completion, get_supported_openai_params, supports_response_schema
from pydantic import ValidationError

from altk_evolve.config.llm import llm_settings  # noqa: F401
from altk_evolve.config.evolve import evolve_config  # noqa: F401
from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.hooks.manager import dispatch_llm_pre_call
from altk_evolve.schema.guidelines import SegmentationResponse, SubtaskSegment
from altk_evolve.utils.utils import clean_llm_response

logger = logging.getLogger(__name__)

_SEGMENT_TEMPLATE = Template((Path(__file__).parent / "prompts/segment_trajectory.jinja2").read_text())

# Shortest trajectory worth splitting into subtasks. Below this, segmentation costs an extra
# LLM call and mostly yields per-step guidelines, so one whole-trajectory pass is better.
# Every generation path that segments checks it before calling segment_trajectory.
SEGMENTATION_MIN_STEPS = 5


def subtask_slices(subtasks: list[SubtaskSegment], trajectory_data: dict) -> list[tuple[SubtaskSegment, list[str], int]]:
    """Pair each subtask with its slice of ``trajectory_data["steps_list"]``, one generation call per slice.

    ``trajectory_data`` is ``parse_openai_agents_trajectory``'s output, parsed with the same
    options as the segmenter saw. Returns ``(subtask, slice, real_steps)`` per usable subtask.

    ``start_step``/``end_step`` are 1-based, inclusive list positions, clamped to the list.
    The elision marker (``marker_index``) holds a position but is not a step: a slice
    spanning the gap keeps it, so the model knows steps are missing, without counting it in
    ``real_steps``. A subtask is skipped when its slice has no real step (out of range, or
    the marker alone), or when it covers the same real steps as an earlier subtask's, so a
    segmenter that repeats a range cannot fan one slice out into several near-identical
    generation calls. "The same real steps" ignores the marker at either end of the range:
    ``[4,5]`` and ``[4,4]`` with the marker at position 5 both cover step 4 alone, and the
    first one returned is kept.
    """
    steps_list: list[str] = trajectory_data["steps_list"]
    marker_index: int | None = trajectory_data["marker_index"]
    n_steps = len(steps_list)
    slices: list[tuple[SubtaskSegment, list[str], int]] = []
    seen: set[tuple[int, int]] = set()
    for subtask in subtasks:
        start = min(max(0, subtask.start_step - 1), n_steps)
        end = min(max(0, subtask.end_step), n_steps)
        real_steps = end - start - (marker_index is not None and start <= marker_index < end)
        # Dedupe key: the range with a marker at either end trimmed off, i.e. the real steps
        # it covers. A marker strictly inside the range leaves its ends, and so the key, alone.
        covered = (start + (start == marker_index), end - (end - 1 == marker_index))
        if real_steps <= 0 or covered in seen:
            logger.debug(f"Skipping subtask with no real or repeated steps [{subtask.start_step}, {subtask.end_step}] (n_steps={n_steps})")
            continue
        seen.add(covered)
        slices.append((subtask, steps_list[start:end], real_steps))
    return slices


def one_pass_task_description(slices: list[tuple[SubtaskSegment, list[str], int]], task_instruction: str) -> str:
    """``task_description`` for the single whole-trajectory call, given ``subtask_slices``' output.

    With exactly one distinct usable step range left, that subtask's generalized description
    is kept, however many copies of the range the segmenter returned. With none (segmentation
    off or skipped, the segmenter failed, or it returned nothing usable — out-of-range
    subtasks, or only the elision marker), it is the first user message verbatim.
    """
    return slices[0][0].generalized_description if len(slices) == 1 else task_instruction


def segment_trajectory(
    messages: list[dict], *, options: GuidelineRuntime | None = None, context_messages: list[dict] | None = None
) -> list[SubtaskSegment]:
    """Segment a trajectory into logical subtasks with generalized descriptions.

    The returned start_step/end_step are 1-based indices into the filtered
    steps_list from parse_openai_agents_trajectory(messages, context_messages=...),
    NOT into raw messages. Callers must slice that same steps_list — slicing
    raw messages with these indices will misalign content.

    Returns an empty list on failure — callers fall back to full-trajectory guideline generation.
    """
    options = options or GuidelineRuntime.from_settings()
    # Import here to avoid circular import (guidelines.py imports this module)
    from altk_evolve.llm.guidelines.guidelines import parse_openai_agents_trajectory

    # Same options and context_messages as the caller's own parse: the step indices returned
    # here are positions in that rendering, so a different window would move what they point
    # at. context_messages matters with trajectory_include_user_messages: when it supplies the
    # task, the first user message in ``messages`` is rendered as a step, not taken as the task.
    trajectory_data = parse_openai_agents_trajectory(messages, context_messages=context_messages, options=options)

    supported_params = get_supported_openai_params(
        model=options.guidelines_model,
        custom_llm_provider=options.custom_llm_provider,
    )
    supports_response_format = supported_params and "response_format" in supported_params
    response_schema_enabled = supports_response_schema(
        model=options.guidelines_model,
        custom_llm_provider=options.custom_llm_provider,
    )
    constrained_decoding_supported = bool(supports_response_format and response_schema_enabled)

    prompt = _SEGMENT_TEMPLATE.render(
        trajectory_summary=trajectory_data["trajectory_summary"],
        # Positions, not real steps: under elision the marker takes a position, so the labels
        # run one past num_steps and a model trusting num_steps could drop the final step.
        num_steps=len(trajectory_data["steps_list"]),
        steps_omitted=trajectory_data["steps_omitted"] if trajectory_data["marker_index"] is not None else 0,
        constrained_decoding_supported=constrained_decoding_supported,
    )

    llm_messages = dispatch_llm_pre_call([{"role": "user", "content": prompt}], purpose="segmentation", model=options.guidelines_model)

    last_error: Exception | None = None
    for attempt in range(3):
        try:
            # enable_json_schema_validation=False, passed explicitly: LiteLLM would raise on a reply the
            # parsing below can repair, and that parsing validates against the same model (#488). Left
            # out, the argument falls back to LiteLLM's process-wide flag, which a host app may turn on.
            if constrained_decoding_supported:
                raw = (
                    completion(
                        model=options.guidelines_model,
                        messages=llm_messages,
                        response_format=SegmentationResponse,
                        custom_llm_provider=options.custom_llm_provider,
                        enable_json_schema_validation=False,
                    )
                    .choices[0]
                    .message.content
                )
            else:
                raw = (
                    completion(
                        model=options.guidelines_model,
                        messages=llm_messages,
                        custom_llm_provider=options.custom_llm_provider,
                        enable_json_schema_validation=False,
                    )
                    .choices[0]
                    .message.content
                )
            clean_response = clean_llm_response(raw)

            if not clean_response:
                logger.debug(f"Segmentation attempt {attempt + 1}: empty response")
                continue

            subtasks = SegmentationResponse.model_validate_reply(json.loads(clean_response), "segmentation").subtasks
            return subtasks

        except (JSONDecodeError, ValidationError) as e:
            logger.debug(f"Segmentation attempt {attempt + 1} failed: {e}")
            last_error = e
            continue

    logger.warning(f"Failed to segment trajectory after 3 attempts: {last_error}")
    return []
