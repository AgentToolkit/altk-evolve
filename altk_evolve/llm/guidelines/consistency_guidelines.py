from altk_evolve.llm.guidelines.trigger_rule import TRIGGER_RULE
from altk_evolve.llm.guidelines.context import render_rules, render_supporting_context
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

import yaml
from jinja2 import Template
from litellm import completion, get_supported_openai_params, supports_response_schema

from altk_evolve.config.llm import llm_settings  # noqa: F401
from altk_evolve.config.evolve import evolve_config  # noqa: F401
from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.llm.guidelines.consistency_analyzer.consistency_analysis import analyze_consistency
from altk_evolve.llm.guidelines.consistency_analyzer.resampling import resample_trajectory
from altk_evolve.llm.guidelines.guidelines import parse_guideline_response, parse_openai_agents_trajectory
from altk_evolve.llm.guidelines.segmentation import SEGMENTATION_MIN_STEPS, one_pass_task_description, subtask_slices

from altk_evolve.config.guidelines import guidelines_settings
from altk_evolve.hooks.manager import dispatch_llm_pre_call
from altk_evolve.schema.exceptions import EvolveException
from altk_evolve.schema.guidelines import (
    DEFAULT_TASK_DESCRIPTION,
    GuidelineGenerationResponse,
    GuidelineGenerationResult,
)
from altk_evolve.utils.utils import clean_llm_response

logger = logging.getLogger(__name__)

_CONSISTENCY_GUIDELINES_TEMPLATE = Template((Path(__file__).parent / "prompts/generate_consistency_guidelines.jinja2").read_text())
_CONSISTENCY_GUIDELINES_FAST_TEMPLATE = Template(
    (Path(__file__).parent / "prompts/generate_consistency_guidelines_fast.jinja2").read_text()
)

# Defaults for the advanced accurate-method tuning knobs, used when agent_config.yaml
# (or a custom config_path=) doesn't set them.
DEFAULT_HIGH_UNCERTAINTY_THRESHOLD = 0.15
DEFAULT_SKIP_ON_NO_UNCERTAINTY = True

# How many steps may carry the HIGH marker. A cap rather than a threshold: the markers
# exist to focus the model's attention, and flagging every step focuses it nowhere.
HIGH_MARKER_CAP = 5

# How many leading assistant steps the prompt renders. Steps past this are never shown, so
# their uncertainty cannot be marked — the skip gate has to ignore them too, or a trajectory
# whose only uncertain step falls outside the window generates with no marker at all.
MAX_RENDERED_STEPS = 50


def _strip_orphaned_tool_messages(messages: list[dict]) -> list[dict]:
    """Remove tool-role messages that have no preceding assistant tool_calls entry.

    When the gen_ai instrumentation format is used, tool_calls are not captured
    on intermediate assistant messages — only the text content (often "None").
    Sending such sequences to the LLM API during resampling causes a 400 error.
    This strips the orphaned tool messages so resampling receives a valid prompt.
    """
    result = []
    last_had_tool_calls = False
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            last_had_tool_calls = bool(msg.get("tool_calls"))
            result.append(msg)
        elif role == "tool":
            if last_had_tool_calls:
                result.append(msg)
            # else: skip — no tool_calls on the preceding assistant message
        else:
            result.append(msg)
    return result


# Top-level message keys the chat-completions API accepts as input. A resampled step
# prefix is replayed verbatim as request input, so anything outside this set is a
# request-validation error waiting to happen rather than harmless extra context.
# Note that role="tool" messages only accept {role, content, tool_call_id}; OpenAI and
# strict providers (e.g. Groq) reject `name` on tool-role messages.
_CHAT_COMPLETIONS_MESSAGE_KEYS = frozenset({"role", "content", "name", "tool_calls", "tool_call_id", "function_call", "refusal", "audio"})
_TOOL_ROLE_MESSAGE_KEYS = frozenset({"role", "content", "tool_call_id"})


def _drop_non_input_message_keys(messages: list[dict]) -> list[dict]:
    """Drop message keys the chat-completions API does not accept as input.

    Trajectories arrive from tracing and agent frameworks that annotate messages with
    their own fields — an outcome record on a tool result, a feedback rating on a user
    turn, provider scratchpads echoed back on assistant turns. They are useful to
    whoever produced the trajectory, and harmless while a trajectory is only ever
    read. Resampling is different: it replays a step's prefix as literal request
    input, and strict providers reject unknown properties outright rather than
    ignoring them:

        GroqException - 'messages.2' : for 'role:tool' the following must be
        satisfied[('messages.2' : property 'outcome' is unsupported)]

    Every sample for that step then fails, the step scores as undefined, and a
    trajectory whose annotations are on the steps that matter yields no guidelines at
    all — for a reason that looks like a model or network fault. Sanitising here keeps
    that producer freedom without letting it reach the wire.

    Only top-level keys are filtered: `content` is passed through untouched, since its
    list form is the Responses-API function_call shape the parser relies on.
    """
    sanitized = []
    dropped: set[str] = set()
    for msg in messages:
        allowed = _TOOL_ROLE_MESSAGE_KEYS if msg.get("role") == "tool" else _CHAT_COMPLETIONS_MESSAGE_KEYS
        extra = set(msg) - allowed
        if extra:
            dropped |= extra
            msg = {key: value for key, value in msg.items() if key in allowed}
        sanitized.append(msg)
    if dropped:
        logger.debug(f"Dropped non-input message keys before resampling: {sorted(dropped)}")
    return sanitized


def _is_well_formed_tool_calls(tool_calls: Any) -> bool:
    """Whether `tool_calls` is a clean OpenAI-format list (every entry names a function)."""
    return (
        isinstance(tool_calls, list)
        and bool(tool_calls)
        and all(isinstance(tc, dict) and isinstance(tc.get("function"), dict) and tc["function"].get("name") for tc in tool_calls)
    )


def _classify_step_response(msg: dict) -> tuple[str, Any]:
    """Classify an assistant message's raw_response_type: content, tool_calls, or other.

    "other" covers turns that don't cleanly fit either bucket — malformed tool_calls, or
    no usable text content and no tool_calls at all. Genuine OpenAI-protocol responses
    (native chat-completions output) should never actually land here; it exists as a safety
    net for less predictable/non-native response shapes.
    """
    tool_calls = msg.get("tool_calls")
    if tool_calls:
        if _is_well_formed_tool_calls(tool_calls):
            return "tool_calls", json.dumps(tool_calls, indent=2)
        return "other", json.dumps(tool_calls, indent=2)

    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return "content", content

    return "other", content if content is not None else ""


def _prefix_with_rules(prefix: list[dict], rules: str | None) -> list[dict]:
    """Put rules at the start of a replay prefix without adding a second system message.

    Some providers and chat templates reject a second or non-leading system message, and
    many trajectories already open with their own system prompt (in messages or in
    context_messages). When the prefix starts with a system message, the rules are merged
    into it, ahead of its content; otherwise they become a new leading system message.
    """
    if not rules:
        return prefix
    first = prefix[0] if prefix else None
    if first and first.get("role") == "system":
        content = first.get("content")
        if isinstance(content, str):
            return [{**first, "content": f"{rules}\n\n{content}" if content else rules}, *prefix[1:]]
        if isinstance(content, list):
            return [{**first, "content": [{"type": "text", "text": rules}, *content]}, *prefix[1:]]
    return [{"role": "system", "content": rules}, *prefix]


def transform_trajectory_to_IR(trajectory: dict) -> dict:
    """Transform a trajectory into Intermediate Representation for the consistency analyzer.

    Produces a task + list-of-steps structure where each step carries the messages
    that preceded it, the assistant's raw response, and the LLM params used.
    context_messages seeds each replay prefix in its original roles/order, but
    only assistant turns in messages receive step numbers and are scored. rules,
    when set, lead each step's prefix: they are merged into the prefix's leading system
    message when there is one, and become a new leading system message otherwise, so a
    prefix never carries a second or non-leading system message (see _prefix_with_rules).

    Steps are named with an "OpenAIAgent" prefix when the trajectory carries a real OpenAI
    tools JSON schema (`trajectory["tools"]` populated) — meaning its tool_calls came from
    the native chat-completions protocol and can be resampled with real tool-calling rebound.
    Trajectories without one (e.g. smolagents' CodeAgent, which never declares an OpenAI
    `tools` param — it only describes tools in its system prompt) get a generic "AnyAgent"
    prefix instead, since we can't assume the same resampling behavior is safe for them.
    """
    messages = trajectory.get("messages", [])
    context_messages = trajectory.get("context_messages", [])
    raw_model = trajectory.get("model")
    model = raw_model if raw_model and raw_model != "unknown" else None
    tools = trajectory.get("tools")
    trace_id = trajectory.get("trace_id", "unknown")
    step_name = "OpenAIAgent" if tools else "AnyAgent"

    task = "Unknown task"
    for msg in [*context_messages, *messages]:
        if msg.get("role") == "user":
            task = msg.get("content", "Unknown task")
            break

    steps: list[dict] = []
    step_number = 0
    rules = trajectory.get("rules")
    current_messages: list[dict] = list(context_messages)

    for msg in messages:
        role = msg.get("role")

        if role == "assistant":
            raw_response_type, raw_response = _classify_step_response(msg)

            # Advance the positional counter for every assistant message so that
            # step_number stays in sync with format_trajectory_data's positional
            # counting and with segment_trajectory's indices.
            step_number += 1

            # Skip steps that cannot be faithfully resampled or scored:
            # 1. "other" steps are malformed/unrecognised — no meaningful resampling target.
            # 2. tool_calls without an OpenAI tools schema (AnyAgent prefix) — we lack the
            #    schema needed to instruct the model to call tools, so any resample would
            #    produce bogus results.
            if raw_response_type == "other":
                current_messages.append(msg)
                continue
            if raw_response_type == "tool_calls" and step_name != "OpenAIAgent":
                current_messages.append(msg)
                continue

            step = {
                "name": f"{step_name}_{raw_response_type}",
                "step_number": step_number,
                "raw_response": raw_response,
                "raw_response_type": raw_response_type,
                "messages": _prefix_with_rules(_drop_non_input_message_keys(_strip_orphaned_tool_messages(current_messages.copy())), rules),
                "llm_params": {"model": model},
            }
            # Pass the tool schemas for all OpenAIAgent steps, not only tool_calls steps.
            # Content steps from a tool-equipped agent are resampled with the same bound tools
            # the original inference had; without them the model may infer tool names from
            # message history and generate a tool call with no schema to validate against,
            # causing providers such as Groq to return tool_use_failed (400).
            if tools and step_name == "OpenAIAgent":
                step["tools"] = tools

            steps.append(step)

        current_messages.append(msg)

    return {
        "task": task,
        "name": f"Trajectory {str(trace_id)[:8]}",
        "steps": steps,
    }


def _can_segment_trajectory(messages: list[dict], *, options: GuidelineRuntime | None = None) -> bool:
    """True iff segment_trajectory's step indices stay positionally aligned with
    transform_trajectory_to_IR's step numbering.

    transform_trajectory_to_IR skips emitting an IR step for some assistant
    messages (e.g. "other"-classified ones), but it still advances step_number
    positionally for every assistant message, matching segment_trajectory's
    indexing. This guard checks that segment_trajectory won't classify any
    assistant message in a way that breaks that shared positional count.

    Safe when every assistant message has either:
    - a non-empty string content field, or
    - a list content field with exactly one function_call item.

    Falls back to False for chat completions format (tool_calls key present, content null)
    and for Agents SDK messages with multiple parallel function_calls in one message,
    both of which produce a step count mismatch between parse_openai_agents_trajectory
    and transform_trajectory_to_IR.

    Also False once the trajectory is long enough for head+tail elision to apply
    (EVOLVE_TRAJECTORY_TAIL_STEPS above 0). Elision closes a gap in the middle, so from the
    first tail step onwards a list position no longer equals a positional step number, while
    transform_trajectory_to_IR keeps counting straight through. Head-only truncation — the
    default — keeps the alignment: it only shortens the range the segmenter can reach.

    Also False when EVOLVE_TRAJECTORY_INCLUDE_USER_MESSAGES or _TOOL_RESULTS adds a User or
    Observation step inside the rendered window. Those steps take list positions the segmenter
    numbers, but transform_trajectory_to_IR and format_trajectory_data count assistant messages
    only, so every position after the first such step would address the wrong action.
    """
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        if msg.get("tool_calls"):
            return False
        content = msg.get("content")
        if isinstance(content, str):
            if not content.strip():
                return False
        elif isinstance(content, list):
            fc_count = sum(1 for item in content if item.get("type") == "function_call")
            if fc_count != 1:
                return False
        else:
            return False

    # Only parse when elision is actually configured — with the default head-only window
    # there is nothing to check. Asking the parser is exact: a step count reimplemented here
    # would be a second thing to keep in step with it, and parsing is pure and cheap next to
    # this path's resampling calls.
    options = options or GuidelineRuntime.from_settings()
    includes_extra_steps = options.trajectory_include_user_messages or options.trajectory_include_tool_results
    if options.trajectory_tail_steps or includes_extra_steps:
        try:
            parsed = parse_openai_agents_trajectory(messages, options=options)
            # Exact rather than a count reimplemented here: the window is aligned iff the
            # added steps leave it as it renders without them. Steps added only past a
            # head-only window shift nothing the segmenter can reach.
            shifted = includes_extra_steps and (
                parsed["steps_list"]
                != parse_openai_agents_trajectory(
                    messages,
                    options=options.model_copy(
                        update={"trajectory_include_user_messages": False, "trajectory_include_tool_results": False}
                    ),
                )["steps_list"]
            )
        except Exception as e:
            # segment_trajectory would hit the same parse error inside the caller's try and
            # fall back to the full trajectory; declining here keeps that outcome instead of
            # raising after resampling has already been paid for.
            logger.warning(f"Segmentation failed, falling back to full trajectory: {e}")
            return False
        # marker_index, not steps_omitted: head-only truncation omits steps too, without moving any.
        if parsed["marker_index"] is not None or shifted:
            return False
    return True


def parse_consistency_score_card(score_card: dict) -> dict:
    step_uncertainties: dict[int, float] = {}
    for step in score_card.get("steps", []):
        step_num = step.get("step_number")
        uncertainty = step.get("step_uncertainty")
        if step_num is not None and uncertainty is not None:
            step_uncertainties[step_num] = uncertainty

    return {
        "task": score_card.get("task"),
        "total_steps": score_card.get("total_steps"),
        "aggregation": score_card.get("aggregation"),
        "aggregate_trajectory_uncertainty": score_card.get("aggregate_trajectory_uncertainty"),
        "step_uncertainties": step_uncertainties,
    }


def format_trajectory_data(
    messages: list,
    consistency_data: dict,
    step_range: tuple[int, int] | None = None,
    config: Optional[dict] = None,
) -> str:
    """Render assistant steps (optionally scoped to step_range) into the text block the
    accurate-method prompt embeds, marking each step ⚠️ HIGH UNCERTAINTY or ⚠️ UNCERTAINTY
    per the high_uncertainty_threshold in config (falling back to the DEFAULT_* module constant).

    The most-uncertain steps at or above the threshold are marked HIGH, up to
    HIGH_MARKER_CAP of them. Every other step with non-zero uncertainty — including HIGH
    overflows past the cap — gets the generic ⚠️ UNCERTAINTY tier, with the raw score
    embedded in the marker so the generator can still rank by magnitude. Zero is the only
    score that renders unmarked; the UNCERTAINTY tier is deliberately uncapped so secondary
    flaps and HIGH overflows stay visible.

    Trade-off: with a noisy similarity metric (e.g. sbert embeddings on trivial rewordings),
    nearly every reasoning step may carry a marker. That is accepted: the marker's embedded
    score lets the generator discriminate what's actionable, and dropping low-score markers
    at the renderer would hide the signal from the generator entirely. A caller that wants
    a tighter floor should pre-filter `consistency_data["step_uncertainties"]` or raise the
    metric's own threshold.

    Uncertainty on a step outside the first MAX_RENDERED_STEPS cannot be marked, because
    that step is never rendered; the caller's skip gate applies the same window so a
    trajectory kept alive by only an out-of-window step is skipped rather than generated
    with no markers at all. The window clamp also decides the tier when HIGH slots are
    contested between in-window and out-of-window steps.
    """
    config = config or {}
    high_uncertainty_threshold = config.get("high_uncertainty_threshold", DEFAULT_HIGH_UNCERTAINTY_THRESHOLD)

    step_uncertainties = consistency_data.get("step_uncertainties", {})

    if step_range:
        start, end = step_range
        step_uncertainties = {k: v for k, v in step_uncertainties.items() if start <= k <= end}

    # Same window the loop below renders. Without this an out-of-window step can win a HIGH
    # slot and then never render, so a trajectory kept alive by an in-window step generates
    # with no marker at all. With equal scores `sorted` is stable, which made insertion
    # order decide whether a marker appeared.
    step_uncertainties = {k: v for k, v in step_uncertainties.items() if k <= MAX_RENDERED_STEPS}
    ranked_steps = sorted(step_uncertainties.items(), key=lambda x: x[1], reverse=True)
    high_uncertainty_steps = {step_num: score for step_num, score in ranked_steps[:HIGH_MARKER_CAP] if score >= high_uncertainty_threshold}

    # Every non-zero step that didn't clear HIGH gets the generic ⚠️ UNCERTAINTY tier.
    # Previously only the rank-1 step got an ELEVATED marker when no step cleared HIGH,
    # which left genuinely-flappy secondary steps looking indistinguishable from
    # fully-consistent ones to the generator — and the "worth a look but not alarming"
    # phrasing in the prompt was reinforcing that. Any flap now carries a visual marker
    # regardless of whether a HIGH step is also present.
    nonzero_uncertainty_steps: dict[int, float] = {
        step_num: score for step_num, score in step_uncertainties.items() if step_num not in high_uncertainty_steps and score > 0
    }

    steps_text: list[str] = []
    step_num = 0
    for step in messages:
        if step.get("role") != "assistant":
            continue
        step_num += 1
        if step_num > MAX_RENDERED_STEPS:
            break

        if step_range:
            if step_num > step_range[1]:
                break
            if step_num < step_range[0]:
                continue

        if step.get("tool_calls"):
            step_type = "Agent tool calls"
            this_step_text = ""
            for call in step["tool_calls"]:
                if this_step_text:
                    this_step_text += "\n"
                try:
                    func = call["function"]
                    args_raw = func["arguments"]
                    try:
                        args_dict = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
                        if isinstance(args_dict, dict):
                            args_string = ", ".join(f"{k}={repr(v)}" for k, v in args_dict.items())
                        else:
                            args_string = repr(args_dict)
                    except (json.JSONDecodeError, TypeError):
                        # Args aren't valid JSON — keep function name and emit raw args string
                        args_string = str(args_raw)
                    this_step_text += f"- {func['name']}({args_string})"
                except KeyError:
                    this_step_text += f"- {call.get('id', 'unknown_call')}"
        else:
            step_type = "Agent reasoning"
            content = step.get("content", "") or ""
            if len(content) > 500:
                content = content[:500] + "..."
            this_step_text = content

        uncertainty_marker = ""
        if step_num in high_uncertainty_steps:
            uncertainty_marker = f" [⚠️ HIGH UNCERTAINTY: {high_uncertainty_steps[step_num]}]"
        elif step_num in nonzero_uncertainty_steps:
            uncertainty_marker = f" [⚠️ UNCERTAINTY: {nonzero_uncertainty_steps[step_num]}]"

        steps_text.append(f"Step {step_num}{uncertainty_marker} - {step_type}:\n{this_step_text}")

    return "\n".join(steps_text)


def _safe_write_debug(path: Path, data: Any) -> None:
    """Best-effort JSON debug write — logs and swallows any failure so the production path
    (guideline generation) is never affected by a debug-artifact write error."""
    try:
        path.write_text(json.dumps(data, indent=2))
    except Exception as e:
        logger.warning(f"Debug write failed (path={path}): {e} — production path unaffected")


def _safe_write_text_debug(path: Path, text: str) -> None:
    """Like _safe_write_debug, but writes raw text (e.g. a rendered prompt) instead of
    JSON-encoding it, so the artifact is directly readable rather than escaped/quoted."""
    try:
        path.write_text(text)
    except Exception as e:
        logger.warning(f"Debug write failed (path={path}): {e} — production path unaffected")


def _write_guidelines_debug(debug_dir: Path, trace_id: Any, results: list[GuidelineGenerationResult], suffix: str = "") -> None:
    """Serialise guideline results to a JSON debug artifact in `debug_dir`.

    Uses the trace_id prefix and optional suffix to distinguish per-segment artifacts
    (e.g. "_seg1") from full-trajectory artifacts. Best-effort: delegates to
    _safe_write_debug so any write failure is logged and swallowed.
    """
    data = [{"task_description": r.task_description, "guidelines": [g.model_dump() for g in r.guidelines]} for r in results]
    _safe_write_debug(debug_dir / f"guidelines_{str(trace_id)[:8]}{suffix}.json", data)


def _generate_guideline_result(
    messages: list[dict],
    consistency_data: dict,
    task_description: str,
    step_range: tuple[int, int] | None,
    constrained_decoding_supported: bool,
    debug_suffix: str,
    config: Optional[dict] = None,
    debug_dir: Optional[Path] = None,
    trace_id: Any = "unknown",
    *,
    options: GuidelineRuntime,
    trajectory_renderer: Optional[Callable[..., str]] = None,
    context_messages: list[dict] | None = None,
    rules: str | None = None,
) -> GuidelineGenerationResult:
    """Generate a single GuidelineGenerationResult for one segment (or the full trajectory).

    Applies the skip_on_no_uncertainty check scoped to the given step_range, renders
    the prompt, calls the LLM, and parses the response. debug_suffix distinguishes
    per-segment artifacts (e.g. "_seg1") from full-trajectory artifacts ("").
    """
    config = config or {}
    skip_on_no_uncertainty = config.get("skip_on_no_uncertainty", DEFAULT_SKIP_ON_NO_UNCERTAINTY)

    if skip_on_no_uncertainty:
        step_uncertainties = consistency_data.get("step_uncertainties", {})
        if step_range:
            start, end = step_range
            step_uncertainties = {k: v for k, v in step_uncertainties.items() if start <= k <= end}
        # Only steps the prompt will actually render can carry a marker, so uncertainty
        # beyond that window must not keep the trajectory alive — otherwise generation runs
        # against a prompt that explains markers it does not contain.
        step_uncertainties = {k: v for k, v in step_uncertainties.items() if k <= MAX_RENDERED_STEPS}
        has_uncertain_steps = bool(step_uncertainties) and max(step_uncertainties.values()) > 0
        if not has_uncertain_steps:
            if not step_uncertainties:
                logger.info(
                    f"Skipping guideline generation{' for segment' + debug_suffix if debug_suffix else ''}: "
                    f"all renderable steps (1-{MAX_RENDERED_STEPS}) had undefined consistency (no valid decisions recorded)"
                )
            else:
                logger.info(
                    f"Skipping guideline generation{' for segment' + debug_suffix if debug_suffix else ''}: "
                    f"no renderable step (1-{MAX_RENDERED_STEPS}) with non-zero uncertainty"
                )
            return GuidelineGenerationResult(guidelines=[], task_description=task_description)

    # A caller-supplied renderer is invoked HERE rather than being handed a finished string
    # by the caller, because rendering depends on results that do not exist until resampling
    # and scoring have run: which steps carry a marker, their uncertainties, the per-field
    # consistencies, and the samples themselves. A string argument would have to be built
    # before any of that existed.
    if trajectory_renderer is not None:
        rendered = trajectory_renderer(messages, consistency_data, step_range=step_range, config=config)
        trajectory_summary = rendered if rendered is not None else ""
    else:
        trajectory_summary = format_trajectory_data(messages, consistency_data, step_range=step_range, config=config)

    prompt = _CONSISTENCY_GUIDELINES_TEMPLATE.render(
        task_instruction=task_description,
        trajectory_summary=trajectory_summary,
        supporting_context=render_supporting_context(context_messages),
        rules_section=render_rules(rules),
        constrained_decoding_supported=constrained_decoding_supported,
        extra_analysis_sentence=options.extra_analysis_sentence,
        extra_instructions=options.extra_instructions,
        trigger_rule=TRIGGER_RULE if options.trigger_as_condition else "",
    )

    if debug_dir:
        _safe_write_text_debug(debug_dir / f"prompt_{str(trace_id)[:8]}{debug_suffix}.txt", prompt)

    # Hoisted above the constrained/unconstrained branch so BOTH egress paths send
    # the same redacted messages and the hook fires exactly once per generation.
    llm_messages = dispatch_llm_pre_call(
        [{"role": "user", "content": prompt}], purpose="consistency_guidelines", model=options.guidelines_model
    )

    # enable_json_schema_validation=False, passed explicitly: LiteLLM would raise on a reply the
    # parsing below can repair, and that parsing validates against the same model (#488). Left
    # out, the argument falls back to LiteLLM's process-wide flag, which a host app may turn on.
    if constrained_decoding_supported:
        raw = (
            completion(
                model=options.guidelines_model,
                messages=llm_messages,
                response_format=GuidelineGenerationResponse,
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
        logger.warning(f"LLM returned empty response for consistency guideline generation. Model: {options.guidelines_model}")
        return GuidelineGenerationResult(guidelines=[], task_description=task_description)

    guidelines = parse_guideline_response(clean_response, "consistency")
    return GuidelineGenerationResult(guidelines=guidelines or [], task_description=task_description)


def generate_consistency_guidelines(
    trajectory: dict,
    config_path: Optional[Path | str] = None,
    trajectory_ir: Optional[dict] = None,
    trajectory_renderer: Optional[Callable[..., str]] = None,
    *,
    options: GuidelineRuntime | None = None,
) -> list[GuidelineGenerationResult]:
    """Generate consistency-focused guidelines from an agent trajectory.

    Re-runs the trajectory N times via `consistency_analyzer.resampling`, scores per-step
    uncertainty, then asks an LLM to produce guidelines focused on the highest-uncertainty
    steps. When the trajectory format allows 1:1 step index mapping (non-empty string content
    or single-function_call list content per assistant message), the trajectory is first
    segmented into subtasks and guidelines are generated per subtask — matching the shape
    returned by `generate_guidelines` for downstream clustering. A step range the segmenter
    returned more than once is generated once. Falls back to full-trajectory generation when
    segmentation is not applicable or produces fewer than 2 distinct valid subtask ranges.

    Returns a list with one GuidelineGenerationResult per subtask (or one for the full
    trajectory), matching the shape returned by `generate_guidelines`.

    Debug artifacts (IR, score card, prompt, guidelines JSON) are written when
    EVOLVE_DEBUG_DIR is set in the environment.

    Args:
        trajectory: dict with keys messages, model, trace_id, and optionally tools.
        config_path: YAML config consumed by consistency_analyzer. Defaults to
            `consistency_analyzer/agent_config.yaml`.
        trajectory_ir: a pre-built IR dictionary to score, instead of deriving one from `trajectory`.
            `transform_trajectory_to_IR` can only reconstruct each step's prefix from the
            single message list, which is an approximation whenever the system message,
            bound tool list or model differed between steps — none of those are expressible
            in one list. A caller that captured each inference's real input can pass the
            steps directly here, each carrying its own `name`, `step_number`, `messages`,
            `llm_params`, and optionally `tools`. `step_number` is required, must be unique,
            and must be the 1-based position corresponding to the assistant turn in `trajectory['messages']`
            (1 <= step_number <= number of assistant messages). Steps the caller cannot score
            faithfully are simply omitted. `trajectory` is still required and unchanged in role:
            it drives segmentation and the generation prompt, so the prompt renders the whole
            conversation while scoring uses only these steps. See `transform_trajectory_to_IR`
            for the step shape.

            Non-input top-level message keys in `messages` are sanitised before resampling,
            so a caller whose messages carry producer annotations is not penalised for
            supplying its own IR — see `_drop_non_input_message_keys`.
        trajectory_renderer: replaces `format_trajectory_data` when rendering the trajectory
            block the prompt embeds. Called as
            `renderer(messages, consistency_data, step_range=..., config=...)` and must
            return the text to embed (or ""/None). For a caller that has more to say about
            a step than the default renderer knows how to show; it cannot change which steps
            are scored, only how they read.
    """
    options = options or GuidelineRuntime.from_settings()
    if options.analysis_config is not None:
        config = dict(options.analysis_config)
    else:
        config_path = Path(config_path) if config_path else Path(__file__).parent / "consistency_analyzer" / "agent_config.yaml"
        if not config_path.exists():
            raise FileNotFoundError(
                f"Consistency analyzer config not found: {config_path}. Provide config_path= or create the default file alongside this module."
            )
        with open(config_path, "r") as f:
            config = yaml.safe_load(f)
        logger.info(f"Loaded consistency configuration from {config_path}")

    # Fail loudly on a threshold outside the score range. Step uncertainty is normalised to
    # [0, 1], so a value like 15 (meaning 15%) would clear no step for any trajectory and
    # silently downgrade every HIGH to a plain UNCERTAINTY marker. 0 is excluded at the other
    # end: it marks every fully-consistent step HIGH, which the gate's own > 0 semantics call
    # not uncertain at all. Bools are rejected explicitly because bool subclasses int and
    # would otherwise pass the range test.
    threshold = config.get("high_uncertainty_threshold", DEFAULT_HIGH_UNCERTAINTY_THRESHOLD)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold <= 1:
        raise EvolveException(
            f"Invalid consistency config at {config_path}: high_uncertainty_threshold must be a number in (0, 1] "
            f"— uncertainty is normalised to that range, and 0 would mark every fully-consistent step HIGH. Got {threshold!r}."
        )

    # low_uncertainty_threshold was removed in favour of the single threshold above. A stale
    # key in a custom config is silently ignored by config.get, and YAML is where it is most
    # likely to survive — config/guidelines.py already warns for the retired env var.
    if "low_uncertainty_threshold" in config:
        logger.warning(
            f"Ignoring retired low_uncertainty_threshold in {config_path}: the accurate method now uses a single "
            f"high_uncertainty_threshold, and any step below it with non-zero uncertainty is marked UNCERTAINTY."
        )

    messages = trajectory.get("messages", [])
    raw_model = trajectory.get("model")
    model = raw_model if raw_model and raw_model != "unknown" else None
    trace_id = trajectory.get("trace_id") or "unknown"

    if not messages:
        raise EvolveException("generate_consistency_guidelines called with empty messages")

    from altk_evolve.config.guidelines import guidelines_settings

    debug_dir = guidelines_settings.debug_dir
    if debug_dir:
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"Could not create debug dir {debug_dir}: {e} — debug artifacts will be skipped")
            debug_dir = None
        else:
            _safe_write_debug(debug_dir / f"trajectory_{str(trace_id)[:8]}.json", trajectory)

    supported_params = get_supported_openai_params(
        model=options.guidelines_model,
        custom_llm_provider=options.custom_llm_provider,
    )
    supports_response_format = supported_params and "response_format" in supported_params
    response_schema_enabled = supports_response_schema(
        model=options.guidelines_model,
        custom_llm_provider=options.custom_llm_provider,
    )
    is_groq = options.custom_llm_provider == "groq" or options.guidelines_model.startswith("groq/")
    constrained_decoding_supported = bool(not is_groq and supports_response_format and response_schema_enabled)

    # Positional count of all assistant messages — used to validate segment_trajectory
    # step ranges, which are 1-indexed over every assistant turn (including skipped ones).
    n_positional_steps = sum(1 for msg in messages if msg.get("role") == "assistant")

    if trajectory_ir is None:
        trajectory_ir = transform_trajectory_to_IR(trajectory)
        logger.info(f"Created trajectory IR for {trajectory_ir.get('name', '')}")
    else:
        if not isinstance(trajectory_ir, dict):
            raise EvolveException(f"trajectory_ir must be a dict, got {type(trajectory_ir).__name__}")
        raw_steps = trajectory_ir.get("steps")
        if not isinstance(raw_steps, list):
            raise EvolveException(f"trajectory_ir['steps'] must be a list, got {type(raw_steps).__name__}")
        if len(raw_steps) == 0:
            raise EvolveException("trajectory_ir['steps'] cannot be empty")

        known_agent_names = {a.get("name") for a in config.get("agents", []) if a.get("name")}
        seen_step_numbers: set[int] = set()

        for idx, step in enumerate(raw_steps):
            if not isinstance(step, dict):
                raise EvolveException(f"Step {idx} in trajectory_ir['steps'] must be a dict, got {type(step).__name__}")
            if "name" not in step or not step["name"]:
                raise EvolveException(f"Step {idx} in trajectory_ir['steps'] missing required 'name'")
            if known_agent_names and step["name"] not in known_agent_names:
                raise EvolveException(
                    f"Step {idx} has unrecognized agent name '{step['name']}' not present in consistency config "
                    f"(known names: {sorted(known_agent_names)})"
                )
            if "step_number" not in step:
                raise EvolveException(
                    f"Step {idx} ('{step['name']}') missing required 'step_number' "
                    f"(1-based index among the {n_positional_steps} assistant turns in trajectory['messages'])"
                )
            step_num = step["step_number"]
            if not isinstance(step_num, int) or isinstance(step_num, bool):
                raise EvolveException(f"Step {idx} 'step_number' must be an integer, got {step_num!r}")
            if not (1 <= step_num <= n_positional_steps):
                raise EvolveException(
                    f"Step {idx} 'step_number' {step_num} is out of bounds; "
                    f"must be between 1 and {n_positional_steps} (total assistant turns in trajectory)"
                )
            if step_num in seen_step_numbers:
                raise EvolveException(f"Duplicate step_number {step_num} in trajectory_ir['steps']")
            seen_step_numbers.add(step_num)

            if "messages" not in step or not isinstance(step["messages"], list):
                raise EvolveException(f"Step {idx} ('{step['name']}') missing required 'messages' list")
            if "llm_params" not in step or not isinstance(step["llm_params"], dict):
                raise EvolveException(f"Step {idx} ('{step['name']}') missing required 'llm_params' dict")

            # Sanitise messages in place
            step["messages"] = _drop_non_input_message_keys(step["messages"])

        logger.info(f"Using caller-supplied trajectory IR for {trajectory_ir.get('name', '')} ({len(raw_steps)} steps)")

    steps = trajectory_ir.get("steps", [])
    n_scorable_steps = len(steps)
    if n_scorable_steps == 0:
        raise EvolveException("generate_consistency_guidelines called on trajectory with no steps")

    logger.info("Resampling trajectory IR")
    trajectory_ir = resample_trajectory(
        trajectory=trajectory_ir,
        samples=config.get("max_samples", 10),
        model_name=model or options.guidelines_model,
        max_steps=config.get("max_steps", -1),
        custom_llm_provider=options.custom_llm_provider,
    )

    logger.info(f"Computing consistency score card for {trajectory_ir.get('name', '')}")
    score_card, trajectory_ir = analyze_consistency(trajectory=trajectory_ir, config=config)
    if debug_dir:
        _safe_write_debug(debug_dir / f"trajectory_ir_{str(trace_id)[:8]}_cns.json", trajectory_ir)

    consistency_data = parse_consistency_score_card(score_card)
    if debug_dir:
        _safe_write_debug(debug_dir / f"consistency_score_card_{str(trace_id)[:8]}.json", score_card)

    # .get, not [], because a caller-supplied IR need not carry a task — the key is
    # transform_trajectory_to_IR's own output, not part of what a caller must provide.
    task_description = trajectory_ir.get("task") or DEFAULT_TASK_DESCRIPTION

    # --- Segmentation ---
    # Only attempt when every assistant message's content field allows a 1:1 step index
    # mapping between segment_trajectory and transform_trajectory_to_IR.
    subtasks = []
    if options.segmentation_enabled and n_scorable_steps >= SEGMENTATION_MIN_STEPS and _can_segment_trajectory(messages, options=options):
        try:
            from altk_evolve.llm.guidelines.segmentation import segment_trajectory

            subtasks = segment_trajectory(messages, options=options)
        except Exception as e:
            logger.warning(f"Segmentation failed, falling back to full trajectory: {e}")
            subtasks = []

    # A range the segmenter repeated is generated once, as on the other two paths
    # (subtask_slices). This path does not clamp, and segments only when no step is elided,
    # so a range's positions are exactly the steps it covers.
    valid_subtasks = []
    seen_ranges: set[tuple[int, int]] = set()
    for subtask in subtasks:
        step_range = (subtask.start_step, subtask.end_step)
        if not 1 <= subtask.start_step <= subtask.end_step <= n_positional_steps:
            logger.debug(
                f"Skipping subtask with out-of-range steps [{subtask.start_step}, {subtask.end_step}] (n_positional_steps={n_positional_steps})"
            )
        elif step_range in seen_ranges:
            logger.debug(f"Skipping subtask with repeated steps [{subtask.start_step}, {subtask.end_step}]")
        else:
            seen_ranges.add(step_range)
            valid_subtasks.append(subtask)

    if len(valid_subtasks) >= 2:
        logger.info(f"Segmented trajectory into {len(valid_subtasks)} subtasks")
        results = []
        for i, subtask in enumerate(valid_subtasks, 1):
            result = _generate_guideline_result(
                messages=messages,
                consistency_data=consistency_data,
                task_description=subtask.generalized_description,
                step_range=(subtask.start_step, subtask.end_step),
                constrained_decoding_supported=constrained_decoding_supported,
                debug_suffix=f"_seg{i}",
                config=config,
                debug_dir=debug_dir,
                trace_id=trace_id,
                options=options,
                trajectory_renderer=trajectory_renderer,
                context_messages=trajectory.get("context_messages"),
                rules=trajectory.get("rules"),
            )
            results.append(result)
        if debug_dir:
            _write_guidelines_debug(debug_dir, trace_id, results, "_consistency")
        return results

    # --- Full-trajectory fallback ---
    result = _generate_guideline_result(
        messages=messages,
        consistency_data=consistency_data,
        task_description=task_description,
        step_range=None,
        constrained_decoding_supported=constrained_decoding_supported,
        debug_suffix="",
        config=config,
        debug_dir=debug_dir,
        trace_id=trace_id,
        options=options,
        trajectory_renderer=trajectory_renderer,
        context_messages=trajectory.get("context_messages"),
        rules=trajectory.get("rules"),
    )
    if debug_dir:
        _write_guidelines_debug(debug_dir, trace_id, [result], "_consistency")
    return [result]


def _generate_fast_guideline_result(
    task_description: str,
    trajectory_slice: str,
    num_steps: int,
    constrained_decoding_supported: bool,
    debug_dir: Optional[Path] = None,
    trace_id: Any = "unknown",
    debug_suffix: str = "",
    *,
    options: GuidelineRuntime,
    supporting_context: str = "",
    rules: str | None = None,
) -> GuidelineGenerationResult:
    """Generate a single GuidelineGenerationResult for one segment (or the full trajectory)
    using the fast consistency pipeline: the LLM judges each step's confidence itself, in the
    same call that produces guidelines, rather than reading resampling-derived scores.
    """
    prompt = _CONSISTENCY_GUIDELINES_FAST_TEMPLATE.render(
        task_instruction=task_description,
        supporting_context=supporting_context,
        rules_section=render_rules(rules),
        num_steps=num_steps,
        trajectory_summary=trajectory_slice,
        constrained_decoding_supported=constrained_decoding_supported,
        extra_analysis_sentence=options.extra_analysis_sentence,
        extra_instructions=options.extra_instructions,
        trigger_rule=TRIGGER_RULE if options.trigger_as_condition else "",
    )

    if debug_dir:
        _safe_write_text_debug(debug_dir / f"prompt_{str(trace_id)[:8]}{debug_suffix}.txt", prompt)

    llm_messages = dispatch_llm_pre_call(
        [{"role": "user", "content": prompt}], purpose="consistency_guidelines_fast", model=options.guidelines_model
    )

    # enable_json_schema_validation=False, passed explicitly: LiteLLM would raise on a reply the
    # parsing below can repair, and that parsing validates against the same model (#488). Left
    # out, the argument falls back to LiteLLM's process-wide flag, which a host app may turn on.
    if constrained_decoding_supported:
        raw = (
            completion(
                model=options.guidelines_model,
                messages=llm_messages,
                response_format=GuidelineGenerationResponse,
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
        logger.warning(f"LLM returned empty response for fast consistency guideline generation. Model: {options.guidelines_model}")
        return GuidelineGenerationResult(guidelines=[], task_description=task_description)

    guidelines = parse_guideline_response(clean_response, "fast consistency")
    return GuidelineGenerationResult(guidelines=guidelines or [], task_description=task_description)


def generate_consistency_guidelines_fast(
    trajectory: dict,
    *,
    trajectory_renderer: Optional[Callable[..., str]] = None,
    options: GuidelineRuntime | None = None,
) -> list[GuidelineGenerationResult]:
    """Generate consistency-focused guidelines without resampling.

    Instead of resampling each decision step and computing an uncertainty score externally
    (see `generate_consistency_guidelines`), this asks the guideline-generation LLM to judge
    each step's confidence itself, in the same call that produces guidelines. That makes this
    pipeline as cheap as `generate_guidelines`: one LLM call per subtask (or the full
    trajectory), no resampling, no separate scoring pass.

    Segmentation and trajectory parsing reuse `generate_guidelines`' machinery
    (`parse_openai_agents_trajectory`, `segment_trajectory`) rather than the
    resampling-oriented IR built by `transform_trajectory_to_IR`, since nothing here needs to
    resample a step.

    Returns a list with one GuidelineGenerationResult per subtask (or one for the full
    trajectory), matching the shape returned by `generate_guidelines` and
    `generate_consistency_guidelines`.

    Debug artifacts (input trajectory, rendered prompt(s), guidelines JSON) are written when
    EVOLVE_DEBUG_DIR is set in the environment.

    Args:
        trajectory: dict with key `messages` (OpenAI-format conversation). `trace_id` is used
            to name debug artifacts when EVOLVE_DEBUG_DIR is set. `model` and `tools` are
            accepted for call-site parity with `generate_consistency_guidelines` but are not
            used — this pipeline never resamples.
        trajectory_renderer: optional callable replacing this pipeline's own trajectory
            rendering. Signature matches the accurate path's seam: `renderer(messages,
            consistency_data, *, step_range, config)`. On this path the fast pipeline passes
            `consistency_data={}`, `step_range=None`, `config={}` (empty dict rather than
            None, so a renderer written for the accurate seam that reads `config` does not
            crash), untrimmed `messages`, and skips segmentation — rendering the full
            trajectory once. `trajectory["rules"]` is still forwarded to the Rules and
            Constraints prompt section, as on the stock fast paths.
    """
    options = options or GuidelineRuntime.from_settings()
    messages = trajectory.get("messages", [])
    trace_id = trajectory.get("trace_id") or "unknown"
    if not messages:
        raise EvolveException("generate_consistency_guidelines_fast called with empty messages")

    debug_dir = guidelines_settings.debug_dir
    if debug_dir:
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"Could not create debug dir {debug_dir}: {e} — debug artifacts will be skipped")
            debug_dir = None
        else:
            _safe_write_debug(debug_dir / f"trajectory_{str(trace_id)[:8]}.json", trajectory)

    is_groq = options.custom_llm_provider == "groq" or options.guidelines_model.startswith("groq/")
    supported_params = get_supported_openai_params(
        model=options.guidelines_model,
        custom_llm_provider=options.custom_llm_provider,
    )
    supports_response_format = supported_params and "response_format" in supported_params
    response_schema_enabled = supports_response_schema(
        model=options.guidelines_model,
        custom_llm_provider=options.custom_llm_provider,
    )
    constrained_decoding_supported = bool(not is_groq and supports_response_format and response_schema_enabled)

    trajectory_data = parse_openai_agents_trajectory(messages, context_messages=trajectory.get("context_messages"), options=options)
    task_instruction = trajectory_data["task_instruction"]
    # Real agent steps in the rendered window, not list positions: the elision marker is not a
    # step. Same count as generate_guidelines' gate.
    n_steps = trajectory_data["num_steps"]

    # A caller-supplied renderer takes precedence over this pipeline's own trajectory
    # formatting -- same seam the accurate path exposes, so a caller that surfaces
    # system-prompt operational rules at the top of its render can rely on extra prompt
    # text that references them (via options.extra_* fields). Segmentation would require
    # per-segment rendering support (step_range to the renderer), which is a separate
    # change; for now, a supplied renderer renders the full trajectory once.
    if trajectory_renderer is not None:
        # A renderer written for the accurate seam that reads `config` (which the accurate
        # path normalises via `config = config or {}`) would crash here on `config.get(...)`
        # if we passed None. Pass an empty dict for the same reason, and document the
        # fast-path contract in this function's docstring.
        rendered = trajectory_renderer(messages, {}, step_range=None, config={}) or ""
        result = _generate_fast_guideline_result(
            task_description=task_instruction,
            trajectory_slice=rendered,
            num_steps=n_steps,
            constrained_decoding_supported=constrained_decoding_supported,
            debug_dir=debug_dir,
            trace_id=trace_id,
            options=options,
            supporting_context=render_supporting_context(trajectory.get("context_messages")),
            rules=trajectory.get("rules"),
        )
        if debug_dir:
            _write_guidelines_debug(debug_dir, trace_id, [result], "_consistency-fast")
        return [result]

    subtasks = []
    # No _can_segment_trajectory guard here: that checks alignment with
    # transform_trajectory_to_IR's numbering, which is the accurate path's concern. This
    # path builds steps_list from parse_openai_agents_trajectory, and segment_trajectory
    # calls the same function on the same messages, so the index spaces agree by
    # construction. Adding the guard would only disable segmentation for trajectory shapes
    # it already handles — native tool_calls, and parallel function calls in one message.
    if options.segmentation_enabled and n_steps >= SEGMENTATION_MIN_STEPS:
        from altk_evolve.llm.guidelines.segmentation import segment_trajectory  # avoid circular import

        try:
            subtasks = segment_trajectory(messages, options=options, context_messages=trajectory.get("context_messages"))
        except Exception as e:
            logger.warning(f"Trajectory segmentation failed, falling back to full trajectory: {e}")
            subtasks = []

    valid_slices = subtask_slices(subtasks, trajectory_data)
    if len(valid_slices) >= 2:
        results = [
            _generate_fast_guideline_result(
                task_description=subtask.generalized_description,
                trajectory_slice="\n\n".join(slice_steps),
                num_steps=real_steps,
                constrained_decoding_supported=constrained_decoding_supported,
                debug_dir=debug_dir,
                trace_id=trace_id,
                debug_suffix=f"_seg{i}",
                options=options,
                supporting_context=render_supporting_context(trajectory.get("context_messages")),
                rules=trajectory.get("rules"),
            )
            for i, (subtask, slice_steps, real_steps) in enumerate(valid_slices, 1)
        ]
        if debug_dir:
            _write_guidelines_debug(debug_dir, trace_id, results, "_consistency-fast")
        return results

    # Fallback: full trajectory.
    desc = one_pass_task_description(valid_slices, task_instruction)
    result = _generate_fast_guideline_result(
        task_description=desc,
        trajectory_slice=trajectory_data["trajectory_summary"],
        num_steps=trajectory_data["num_steps"],
        constrained_decoding_supported=constrained_decoding_supported,
        debug_dir=debug_dir,
        trace_id=trace_id,
        options=options,
        supporting_context=render_supporting_context(trajectory.get("context_messages")),
        rules=trajectory.get("rules"),
    )
    if debug_dir:
        _write_guidelines_debug(debug_dir, trace_id, [result], "_consistency-fast")
    return [result]
