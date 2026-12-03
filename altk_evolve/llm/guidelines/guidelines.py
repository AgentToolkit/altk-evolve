from altk_evolve.llm.guidelines.context import render_rules, render_supporting_context
import json
import logging
import re
from json import JSONDecodeError
from typing import TYPE_CHECKING

from jinja2 import Template
from altk_evolve.telemetry import model_completion as completion
from litellm import get_supported_openai_params, supports_response_schema
from pydantic import ValidationError

from altk_evolve.config.llm import llm_settings  # noqa: F401
from altk_evolve.config.evolve import evolve_config  # noqa: F401
from altk_evolve.config.guideline_prompts import load_guidelines_template
from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.hooks.manager import dispatch_llm_pre_call
from altk_evolve.llm.guidelines.segmentation import SEGMENTATION_MIN_STEPS, one_pass_task_description, subtask_slices
from altk_evolve.schema.exceptions import EvolveException
from altk_evolve.schema.guidelines import (
    DEFAULT_TASK_DESCRIPTION,
    Guideline,
    GuidelineGenerationResponse,
    GuidelineGenerationResult,
)
from altk_evolve.utils.utils import clean_llm_response, literals_with_ambiguous_control_escapes

if TYPE_CHECKING:
    from altk_evolve.processing.models import TrajectoryOutcome

logger = logging.getLogger(__name__)


def _guidelines_template(name: str) -> Template:
    """The template for a ``guidelines_prompt`` name; see ``altk_evolve.config.guideline_prompts``."""
    return load_guidelines_template(name)


# Bounds on the evaluator's report rendered into the prompt.
_MAX_FAILED_CHECKS = 10
_MAX_CHECK_CHARS = 500
_MAX_DETAIL_CHARS = 2500

# Bounds on the tools catalog rendered into the prompt: one line per tool, the whole list
# cut at a line boundary once it exceeds the budget.
_MAX_TOOL_DESCRIPTION_CHARS = 200
_MAX_TOOLS_CATALOG_CHARS = 3000


def _tool_name_and_description(tool: object) -> tuple[str, str] | None:
    """Name and description of one tool, in the OpenAI shape or a flat ``{"name", ...}`` one."""
    if not isinstance(tool, dict):
        return None
    function = tool.get("function")
    spec: dict = function if isinstance(function, dict) else tool
    name = spec.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    description = spec.get("description")
    return name.strip(), description if isinstance(description, str) else ""


def render_tools_catalog(tools: list[dict] | None) -> str:
    """The tools the agent had, one ``- name: first line of description`` per tool.

    Only the first line of a description is kept, and it is cut at
    ``_MAX_TOOL_DESCRIPTION_CHARS``: the generator needs to know which tools exist and roughly
    what each does, not their parameters. A catalog longer than ``_MAX_TOOLS_CATALOG_CHARS``
    ends with a line saying how many tools were left out. Tools without a name are skipped,
    and a repeated name is listed once. Returns "" when there is no tool to list.
    """
    unique: dict[str, str] = {}
    for tool in tools or []:
        entry = _tool_name_and_description(tool)
        if entry is not None:
            unique.setdefault(*entry)
    lines: list[str] = []
    used = 0
    for index, (name, description) in enumerate(unique.items()):
        first_line = next((line.strip() for line in description.splitlines() if line.strip()), "")
        if len(first_line) > _MAX_TOOL_DESCRIPTION_CHARS:
            first_line = first_line[:_MAX_TOOL_DESCRIPTION_CHARS].rstrip() + "..."
        line = f"- {name}: {first_line}" if first_line else f"- {name}"
        if lines and used + len(line) + 1 > _MAX_TOOLS_CATALOG_CHARS:
            lines.append(f"- ... and {len(unique) - index} more")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


# Matches one escape at a time: group 1 is a complete, valid JSON escape (\u only counts
# when four hex digits follow, so LaTeX like \underbrace is repaired rather than left as
# an invalid \u that fails to parse either way); group 2 is any other escaped character,
# i.e. a lone backslash needing doubling. Valid pairs are *consumed*, not looked past —
# with a lookahead, the second half of a correct \\ was re-examined as the start of a new
# escape, so `\\d` became `\\\d` and the response stayed unparseable. A trailing lone
# backslash matches group 2 as empty and is still doubled.
_JSON_ESCAPE_RE = re.compile(r'\\(?:(["\\/bfnrt]|u[0-9a-fA-F]{4})|(.|$))', re.DOTALL)


def _escape_lone_backslashes(text: str) -> str:
    """Double every backslash that does not already start a valid JSON escape."""
    return _JSON_ESCAPE_RE.sub(lambda m: m.group(0) if m.group(1) else "\\\\" + m.group(2), text)


def parse_guideline_response(clean_response: str, context: str) -> list[Guideline] | None:
    """Parse a guideline-generation LLM response, repairing the malformations models
    commonly emit, and log whichever repair was needed.

    Tries the response as-is first, then these repairs. The backslash repair composes with
    either shape repair, so a response with both problems is still recovered:

    1. Lone backslashes escaped — models emit LaTeX-style ``\\( \\)`` inside string
       values, which is not a valid JSON escape sequence and fails to parse at all.
    2. A bare top-level array wrapped under the ``guidelines`` key — a bare ``[...]``
       parses as valid JSON but doesn't match the schema, so it fails validation
       rather than parsing. Seen when the provider can't enforce a response schema.
    3. ``guidelines`` decoded from a string of JSON — asked for structured output, some
       models return the whole answer encoded once more under its own key,
       ``{"guidelines": "{\\"guidelines\\": [...]}"}``. A response schema doesn't prevent
       it: claude-sonnet-5 through a LiteLLM proxy does it (#488). The decoded text is held
       to the same rule as the response: the backslash repair applies to it too, and only
       text that needed that repair has its control escapes checked (see below).

    A repair that succeeds is logged at INFO, so a prompt or model that keeps producing
    off-contract output stays visible instead of being silently rescued.

    Args:
        clean_response: Response text, already passed through ``clean_llm_response``.
        context: Pipeline name for log messages, e.g. ``"consistency"``.

    Returns:
        The parsed guidelines, or None if no variant validated — in which case the
        failure has already been logged, so callers need only handle the empty case.
    """
    variants: list[tuple[str, str]] = [("", clean_response)]
    escaped = _escape_lone_backslashes(clean_response)
    if escaped != clean_response:
        variants.append(("escaped lone backslashes", escaped))

    # Report the failure the unrepaired response produced — the later errors are
    # artifacts of the repair attempts and say less about what the model actually did.
    first_error: Exception | None = None

    for parse_repair, text in variants:
        try:
            parsed = json.loads(text)
        except JSONDecodeError as e:
            first_error = first_error or e
            continue

        # Each candidate: the shape repair it needed, the payload, any decoded text whose control
        # escapes are suspect with why, and the string it was decoded from, if any.
        payloads: list[tuple[str, object, list[str], str, str | None]] = [("", parsed, [], "", None)]
        if isinstance(parsed, list):
            payloads.append(('wrapped a bare array under "guidelines"', {"guidelines": parsed}, [], "", None))
        payloads += _string_encoded_candidates(parsed, response_repaired=bool(parse_repair))

        for shape_repair, payload, suspect_texts, suspect_reason, decoded_from in payloads:
            try:
                guidelines = GuidelineGenerationResponse.model_validate(payload).guidelines
            except ValidationError as e:
                first_error = first_error or e
                continue
            repairs = [r for r in (parse_repair, shape_repair) if r]
            # Only a response that needed the backslash repair is suspect: that is the
            # evidence the model was not escaping backslashes, which is what makes its
            # remaining \t/\n/\r ambiguous. A well-formed response keeps its control escapes.
            # Decoded text follows the same rule (see _string_encoded_candidates).
            ambiguous = literals_with_ambiguous_control_escapes(text) if parse_repair else []
            if decoded_from is not None:
                # The decoded string's own literal is left to the scan of the decoded text below.
                # Its \n there can be the decoded JSON's indentation, which no lost backslash makes:
                # one would leave a raw newline inside a decoded string, and decoding rejects that.
                ambiguous = [literal for literal in ambiguous if _literal_value(literal) != decoded_from]
            reason = "escaping lone backslashes made it parse"
            if not ambiguous and suspect_texts:
                ambiguous = [literal for suspect in suspect_texts for literal in literals_with_ambiguous_control_escapes(suspect)]
                reason = suspect_reason
            if ambiguous:
                # Fail closed: a plausible-looking guideline with silently corrupted text is
                # worse than none, and the operator can regenerate. Whole response, not just
                # the offending literal — a guideline set is generated as one unit, and
                # dropping part of it would silently change what the model was asked for.
                logger.warning(
                    f"Discarding {context} guideline response: {reason}, but "
                    f"{len(ambiguous)} string literal(s) still carry a single-backslash \\t/\\n/\\r/\\b/\\f, "
                    "which this model's escaping makes as likely to be a path or regex as a control "
                    f"character. First: {repr(ambiguous[0][:200])}"
                )
                return None
            if repairs:
                logger.info(f"Recovered {context} guideline response after repair: {'; '.join(repairs)}.")
            return guidelines

    logger.warning(f"Failed to parse {context} guideline response: {first_error}. Response: {repr(clean_response[:500])}")
    return None


def _literal_value(literal: str) -> object:
    """The value of a JSON string literal, or None if it doesn't decode."""
    try:
        return json.loads(literal)
    except JSONDecodeError:
        return None


def _string_encoded_candidates(parsed: object, *, response_repaired: bool) -> list[tuple[str, object, list[str], str, str | None]]:
    """Candidates for a response whose ``guidelines`` arrived as a string of JSON, for
    ``parse_guideline_response``: the shape repair, the payload, the decoded text whose control
    escapes are suspect with why, and the string it was decoded from.

    The decoded text is held to the same rule as the response. It is decoded as it is first,
    then with its lone backslashes escaped. Only text that needed that repair shows its
    backslashes going unescaped, so only then are its \\t/\\n/\\r/\\b/\\f checked: text that
    parses as it is keeps its control escapes, a real newline in a step included, as a response
    sent once does. When the response itself needed the repair, its decoded text is checked too.
    """
    if not isinstance(parsed, dict) or not isinstance(parsed.get("guidelines"), str):
        return []
    inner = parsed["guidelines"]
    label = 'decoded "guidelines" from a JSON string'
    candidates: list[tuple[str, object, list[str], str, str | None]] = []
    decoded, names = GuidelineGenerationResponse.decode_string_fields(parsed)
    if names:
        candidates.append((label, decoded, [inner] if response_repaired else [], "escaping lone backslashes made it parse", inner))
    escaped = _escape_lone_backslashes(inner)
    if escaped != inner:
        decoded, names = GuidelineGenerationResponse.decode_string_fields({**parsed, "guidelines": escaped})
        if names:
            candidates.append(
                (
                    f"{label}, escaping lone backslashes in it",
                    decoded,
                    [escaped],
                    "escaping lone backslashes made its guidelines, sent as a string of JSON, parse",
                    inner,
                )
            )
    return candidates


def trajectory_step_window(total_steps: int, *, max_steps: int, tail_steps: int) -> tuple[int, int]:
    """How many steps to keep from the start and the end of a ``total_steps``-step trajectory.

    The tail is carved out of the ``max_steps`` budget rather than added to it, so the
    rendered step count never exceeds the budget however the two are set. ``tail_steps`` is
    clamped to leave at least one head step. ``EvolveConfig`` and ``GuidelineRuntime`` both
    reject ``tail_steps >= max_steps``, so the clamp only matters to a caller passing raw
    numbers (or an unvalidated ``model_construct``); it is a guard, not the rule.

    Returns ``(head, tail)``. A trajectory within budget returns ``(total_steps, 0)``, and so
    does any configuration with ``tail_steps == 0`` — that is the historical head-only
    truncation, which is still the default.
    """
    if total_steps <= max_steps:
        return total_steps, 0
    tail = min(max(tail_steps, 0), max_steps - 1)
    return max_steps - tail, tail


def parse_openai_agents_trajectory(
    messages: list[dict], *, context_messages: list[dict] | None = None, options: GuidelineRuntime | None = None
) -> dict:
    """
    Parse OpenAI Agents SDK trajectory from streamer.to_input_list().

    Rendering is bounded by three settings on ``options`` (defaulting to the ``EVOLVE_*``
    environment, see ``EvolveConfig``): ``trajectory_max_steps`` steps,
    ``trajectory_max_step_chars`` characters per step, and ``trajectory_tail_steps`` of the
    step budget reserved for the end of the run. The defaults reproduce the previously
    hard-coded 50 steps / 2000 characters, head-only.

    **Head+tail elision.** With ``trajectory_tail_steps`` above 0, a trajectory over budget
    keeps its first and last steps and drops the middle, because the end of a run is where
    its outcome is and a head-only window never shows it. The gap is rendered as a marker
    entry in ``steps_list``, not silently closed: ``steps_list`` and
    ``trajectory_summary`` must stay the same sequence (the summary is the joined list), or
    the 1-based indices ``segment_trajectory`` returns would address different steps than
    the segmenter saw. For the same reason ``**Step n**`` labels number *list positions*,
    so the marker occupies a position of its own and the label of a step still equals its
    index. ``num_steps`` counts real steps only.

    Returns:
        dict with:
        - task_instruction: The task description
        - agent_steps: List of agent reasoning/actions
        - function_calls: List of tool/function calls made
        - num_steps: Total number of agent actions
        - steps_list: Individual formatted step strings (before joining), for subtask slicing
        - steps_omitted: Steps dropped to fit the budget (0 when the whole run is rendered)
        - marker_index: 0-based position of the elision marker in steps_list, or None
    """
    options = options or GuidelineRuntime.from_settings()
    agent_steps: list[dict[str, str | dict]] = []
    function_calls: list[dict[str, str | dict]] = []
    task_instruction: str | None = next(
        (m["content"][:2000] for m in (context_messages or []) if m.get("role") == "user" and isinstance(m.get("content"), str)), None
    )

    for message in messages:
        # Extract task instruction from first user message
        if message.get("role") == "user" and task_instruction is None:
            if isinstance(message["content"], str):
                task_instruction = message["content"]
            else:
                raise EvolveException("First user message was not a task instruction.")

        # Extract assistant reasoning/messages
        if message.get("role") == "assistant":
            content = message.get("content", "")
            tool_calls = message.get("tool_calls")
            if isinstance(content, str) and content.strip():
                agent_steps.append({"type": "reasoning", "content": content, "raw": message})

            # Extract function calls (Agents SDK / Responses API shape: content is a list
            # of function_call items)
            if isinstance(content, list):
                for assistant_response in content:
                    if assistant_response["type"] == "function_call":
                        function_call = {
                            "type": "function_call",
                            "name": assistant_response["function"]["name"],
                            "arguments": assistant_response["function"]["arguments"],
                            "call_id": assistant_response["id"],
                            "raw": assistant_response,
                        }
                        function_calls.append(function_call)

                        # Add to agent steps as an action
                        args_str = assistant_response["function"]["arguments"]
                        try:
                            args: dict = json.loads(args_str)
                            args_display = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
                            function_description = f"{assistant_response['function']['name']}({args_display})"
                        except JSONDecodeError:
                            function_description = f"{assistant_response['function']['name']}({args_str})"

                        agent_steps.append(
                            {
                                "type": "action",
                                "content": function_description,
                                "raw": assistant_response,
                            }
                        )
                    else:
                        raise EvolveException(f"Unhandled assistant content type in list `{assistant_response['type']}`")

            # Extract function calls (native Chat Completions / Phoenix shape: content is
            # null and the call list lives in tool_calls)
            elif tool_calls:
                for call in tool_calls:
                    func = call.get("function", {})
                    name = func.get("name", "unknown")
                    args_str = func.get("arguments", "")
                    function_calls.append(
                        {
                            "type": "function_call",
                            "name": name,
                            "arguments": args_str,
                            "call_id": call.get("id", "unknown_call"),
                            "raw": call,
                        }
                    )

                    try:
                        args = json.loads(args_str) if isinstance(args_str, str) else args_str
                        if not isinstance(args, dict):
                            raise TypeError("tool-call arguments must be a JSON object")
                        args_display = ", ".join(f"{k}={json.dumps(v)}" for k, v in args.items())
                        function_description = f"{name}({args_display})"
                    except (JSONDecodeError, TypeError):
                        function_description = f"{name}({args_str})"

                    agent_steps.append(
                        {
                            "type": "action",
                            "content": function_description,
                            "raw": call,
                        }
                    )
            # Any other shape (e.g. empty content and no tool_calls) contributes no steps.

    head, tail = trajectory_step_window(len(agent_steps), max_steps=options.trajectory_max_steps, tail_steps=options.trajectory_tail_steps)
    steps_omitted = len(agent_steps) - head - tail
    kept: list[dict[str, str | dict] | None] = list(agent_steps[:head])
    if tail:
        # None marks the gap. It takes a position in the list so that a step's label still
        # matches its index, and travels into any subtask slice that spans the elision.
        # Only the elided window gets a marker: head-only truncation is the historical
        # default, and announcing it would change what every existing caller's prompt says.
        kept.append(None)
        kept.extend(agent_steps[-tail:])

    max_step_chars = options.trajectory_max_step_chars
    steps_list = []
    for i, step in enumerate(kept, 1):
        if step is None:
            # States the run's true length, not a range: labels number list positions, so a
            # "steps a-b" range would contradict the label of the first tail step.
            steps_list.append(f"**[... {steps_omitted} intermediate step(s) omitted; {len(agent_steps)} steps in the full run ...]**")
            continue
        step_type = step["type"]
        content = step["content"]
        # Truncate long content
        if len(content) > max_step_chars:
            content = content[:max_step_chars] + "..."

        if step_type == "reasoning":
            steps_list.append(f"**Step {i} - Reasoning:**\n{content}")
        elif step_type == "action":
            steps_list.append(f"**Step {i} - Action:**\n{content}")

    return {
        "task_instruction": task_instruction or DEFAULT_TASK_DESCRIPTION,
        "trajectory_summary": "\n\n".join(steps_list),
        "steps_list": steps_list,
        "function_calls": function_calls,
        "num_steps": len([s for s in kept if s is not None and s["type"] in ["action", "reasoning"]]),
        "steps_omitted": steps_omitted,
        "marker_index": head if tail else None,
    }


def _generate_guidelines_for_segment(
    task_description: str,
    trajectory_slice: str,
    num_steps: int,
    constrained_decoding_supported: bool,
    *,
    options: GuidelineRuntime,
    supporting_context: str = "",
    rules: str | None = None,
    outcome: "TrajectoryOutcome | None" = None,
    segmented: bool = False,
    tools_catalog: str = "",
) -> GuidelineGenerationResult:
    """Generate guidelines for a single trajectory slice (full or subtask).

    An outcome switches the prompt to its outcome-grounded rules; without one the
    prompt is unchanged. ``segmented`` marks the slice as one subtask of a longer
    trajectory, so a failure prompt allows an empty result for a slice that did not
    contribute to the failure.
    """
    outcome_context: dict = {}
    if outcome is not None:
        detail = outcome.detail
        if detail and len(detail) > _MAX_DETAIL_CHARS:
            detail = detail[:_MAX_DETAIL_CHARS] + "\n... [truncated]"
        outcome_context = {
            "outcome": outcome,
            "failed_checks": [
                check if len(check) <= _MAX_CHECK_CHARS else check[:_MAX_CHECK_CHARS] + " ... [truncated]"
                for check in outcome.failed_checks[:_MAX_FAILED_CHECKS]
            ],
            "omitted_checks": max(0, len(outcome.failed_checks) - _MAX_FAILED_CHECKS),
            "detail": detail,
            "segmented": segmented,
        }
    prompt = _guidelines_template(options.guidelines_prompt).render(
        task_instruction=task_description,
        supporting_context=supporting_context,
        rules_section=render_rules(rules),
        num_steps=num_steps,
        trajectory_summary=trajectory_slice,
        constrained_decoding_supported=constrained_decoding_supported,
        tools_catalog=tools_catalog,
        **outcome_context,
    )

    llm_messages = dispatch_llm_pre_call(
        [{"role": "user", "content": prompt}], purpose="guideline_generation", model=options.guidelines_model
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
        logger.warning(f"LLM returned empty response for guideline generation. Model: {options.guidelines_model}")
        return GuidelineGenerationResult(guidelines=[], task_description=task_description)
    guidelines = parse_guideline_response(clean_response, "standard") or []
    return GuidelineGenerationResult(guidelines=guidelines, task_description=task_description)


def generate_guidelines(
    messages: list[dict],
    *,
    options: GuidelineRuntime | None = None,
    context_messages: list[dict] | None = None,
    rules: str | None = None,
    outcome: "TrajectoryOutcome | None" = None,
    tools: list[dict] | None = None,
) -> list[GuidelineGenerationResult]:
    """Generate guidelines from a trajectory, optionally segmented into subtasks.

    Segmentation is **disabled by default** (EVOLVE_SEGMENTATION_ENABLED=true enables it).
    The two modes trade off against each other, so neither is strictly better:

    - **Disabled (default).** One LLM call for the whole trajectory. A failed attempt and
      the correction that followed stay in the same context, so the lesson is stated once,
      consistently. The cost is that task_description is the raw first user message
      verbatim — including any user-specific values it contains — and every guideline from
      one trajectory shares it. Since task_description is the clustering key
      (clustering.py) and the retrieval ranking key (retrieval.py), it no longer
      distinguishes subtasks within a trajectory.
    - **Enabled.** One LLM call per subtask, each result carrying the subtask's
      generalized description as task_description. That is the more precise clustering
      key, but a subtask boundary can fall between a failed attempt and its correction,
      in which case the failing segment yields confident guidelines asserting the wrong
      approach with no access to the correction.

    The default is disabled because the contradictory-guideline failure is the more
    damaging of the two in measured end-to-end runs. See docs/guides/configuration.md for
    the evidence and for when to turn it back on.

    ``rules`` is optional text holding rules, policies, or constraints the agent had to
    follow (for example a domain policy). When given, it is rendered in its own prompt
    section, whole and untruncated, and every guideline must stay consistent with it;
    without it the prompt is unchanged.

    ``tools`` is the agent's tools schema (OpenAI format), as the consistency pipelines take
    it from ``trajectory["tools"]``. With ``options.guidelines_include_tools`` on, their names
    and one-line descriptions are rendered in the prompt so guidelines name only tools the
    agent has. With the setting off, or ``tools`` empty or absent, the prompt is unchanged.

    Returns a list with one GuidelineGenerationResult per subtask (or one for the full
    trajectory when segmentation is disabled, the rendered trajectory has fewer than
    SEGMENTATION_MIN_STEPS real steps, or segmentation yields fewer than 2 distinct usable
    subtask slices).
    """
    options = options or GuidelineRuntime.from_settings()
    # Load the prompt before any LLM call. A processing profile checks its prompt when it is
    # published, but a runtime built from the environment (save_trajectory or a sync without a
    # profile) is not checked, and segmentation calls the model before the prompt is rendered.
    _guidelines_template(options.guidelines_prompt)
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

    trajectory_data = parse_openai_agents_trajectory(messages, context_messages=context_messages, options=options)
    task_instruction = trajectory_data["task_instruction"]
    # Real agent steps in the rendered window: the elision marker takes a list position but is
    # not a step, so it is not counted (the consistency paths gate on real steps too).
    n_steps = trajectory_data["num_steps"]

    subtasks = []
    # Same gate as both consistency paths: a trajectory this short is generated in one pass.
    if options.segmentation_enabled and n_steps >= SEGMENTATION_MIN_STEPS:
        from altk_evolve.llm.guidelines.segmentation import segment_trajectory  # avoid circular import

        try:
            subtasks = segment_trajectory(messages, options=options)
        except Exception as e:
            logger.warning(f"Trajectory segmentation failed, falling back to full trajectory: {e}")
            subtasks = []

    tools_catalog = render_tools_catalog(tools) if options.guidelines_include_tools else ""
    valid_slices = subtask_slices(subtasks, trajectory_data)
    if len(valid_slices) >= 2:
        return [
            _generate_guidelines_for_segment(
                task_description=subtask.generalized_description,
                trajectory_slice="\n\n".join(slice_steps),
                num_steps=real_steps,
                constrained_decoding_supported=constrained_decoding_supported,
                options=options,
                supporting_context=render_supporting_context(context_messages),
                rules=rules,
                outcome=outcome,
                segmented=True,
                tools_catalog=tools_catalog,
            )
            for subtask, slice_steps, real_steps in valid_slices
        ]

    # Fallback: full trajectory.
    desc = one_pass_task_description(valid_slices, task_instruction)
    return [
        _generate_guidelines_for_segment(
            task_description=desc,
            trajectory_slice=trajectory_data["trajectory_summary"],
            num_steps=trajectory_data["num_steps"],
            constrained_decoding_supported=constrained_decoding_supported,
            options=options,
            supporting_context=render_supporting_context(context_messages),
            rules=rules,
            outcome=outcome,
            tools_catalog=tools_catalog,
        )
    ]
