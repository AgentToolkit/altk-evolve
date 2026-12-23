"""CUGA records for accurate consistency mining (``--adapter-option consistency=true``).

Builds on ``conversion=agent_view``: the record's ``messages`` are the main agent's
conversation, with one assistant message per main-agent call. On top of that:

- **inference_steps:** one step per main-agent call (``Raw_Assistant_Response``, and in
  function-calling runs ``Assistant_tool_calls``), replayed with that call's exact recorded
  input: the system prompt, CUGA's example conversation, the history and the newest user
  message including the ``## Available Variables`` block CUGA adds only at call time. A text
  reply (CodeAct's reasoning + code, or a function-calling text answer) is an
  ``AnyAgent_content`` step; a reply with native tool calls is an ``AnyAgent_tool_calls``
  step carrying the bound tools. ``step_number`` is the call's position among the assistant
  messages, so it matches the message the call produced.
- **render data:** each assistant message carries ``evolve_cuga_turn``, what the ``cuga``
  renderer shows for that call (its response, tool calls and results, the reflection model's
  summary, the user messages it answered). Core drops ``evolve_*`` keys before any request.

The recorded inputs are what the agent was sent, so they include CUGA's ``## User Context``
block (the user's name, email and phone, on AppWorld); resampling sends them to the
resampling model again, as the original run did, and debug artifacts contain them. The
task description stays the task message without that block (see ``cuga_agent_view``).

Recording requirement: each main-agent call's ``prompts`` must hold the call's flattened
input (role ``system``) and reply (role ``assistant``); function-calling runs must also hold
the structured entries ``chat_messages_json``, ``tools_json`` and ``response_message_json``.
CUGA's SDK path does not record prompts by itself; see the CUGA section of the README.

The ``cuga`` renderer lays the trajectory out for the generator: the agent's full system
prompt as context, the task, then one "AGENT RESPONSE" section per call with its uncertainty
marker, followed by what came back. In CodeAct runs that is the reflection model's summary of
the execution result (OBSERVATION); in function-calling runs it is the tool results, and the
customer's messages are shown as USER MESSAGE sections. CUGA's example conversation is never
rendered: it is a fixed example about another task and only invites guidelines about it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from altk_evolve.llm.guidelines.trajectory_renderers import register_trajectory_renderer

from experiments.guideline_pipeline.adapters.cuga_agent_view import (
    agent_turns,
    strip_available_variables,
    strip_user_context,
    task_message_index,
)

RENDERER = "cuga"
TURN = "evolve_cuga_turn"
CONTENT_STEP = "AnyAgent_content"
TOOL_CALLS_STEP = "AnyAgent_tool_calls"

# Mirrors of altk-evolve's marker rules (format_trajectory_data); the generation prompt
# describes exactly this vocabulary, so it must not drift.
DEFAULT_HIGH_UNCERTAINTY_THRESHOLD = 0.15
HIGH_MARKER_CAP = 5
MAX_RENDERED_STEPS = 50

TRUNCATION_SLACK = 64
RESPONSE_CHARS = 6000
EXECUTION_OUTPUT_CHARS = 2500
USER_MESSAGE_CHARS = 2500
NO_SUMMARY = "(no summary generated)"


def inference_steps(trajectory: dict, model: str) -> list[dict[str, Any]]:
    """One consistency step per main-agent call, with the call's recorded input."""
    steps = []
    for k, turn in enumerate(agent_turns(trajectory), start=1):
        structured = turn["response_message"] is not None
        step: dict[str, Any] = {
            "name": TOOL_CALLS_STEP if turn["tool_calls"] else CONTENT_STEP,
            "step_number": k,
            "raw_response": turn["tool_calls"] or turn["output"],
            "raw_response_type": "tool_calls" if turn["tool_calls"] else "content",
            # A structured capture keeps tool_calls / tool_call_id, so the replay is a valid chat.
            "messages": [dict(m) for m in turn["input"]]
            if structured
            else [{"role": m["role"], "content": m["content"]} for m in turn["input"]],
            "llm_params": {"model": model},
        }
        if turn["tools"]:
            step["tools"] = turn["tools"]
        steps.append(step)
    return steps


def annotate(messages: list[dict], trajectory: dict, *, first_user_is_task: bool = False) -> list[dict]:
    """``messages`` with each assistant message carrying its call's render data."""
    turns = agent_turns(trajectory)
    task_idx = task_message_index(turns[0]["input"], trajectory.get("intent", ""), first_user_is_task=first_user_is_task) if turns else 0
    data = [
        {
            "output": turn["output"],
            "has_code": bool(turn["code"]),
            "function_calling": bool(turn["tools"]),
            "tool_calls": turn["tool_calls"],
            "tool_results": turn["tool_results"],
            "executed": turn["execution_output"] is not None,
            "reflection": turn["reflection"],
            "user_messages": _new_user_messages(turn["input"], task_idx if k == 0 else None) if turn["tools"] else [],
        }
        for k, turn in enumerate(turns)
    ]
    if turns:
        # CUGA extends the system prompt during a session (e.g. observed tool-output shapes),
        # so the context and the task are shown as the first call received them.
        first = turns[0]["input"]
        data[0]["system_prompt"] = str(first[0].get("content") or "") if first and first[0].get("role") == "system" else ""
        data[0]["task"] = strip_user_context(str(first[task_idx].get("content") or "")) if first else ""
    out, k = [], 0
    for message in messages:
        message = dict(message)
        if message.get("role") == "assistant":
            if k >= len(data):
                raise ValueError("more assistant messages than main-agent calls")
            message[TURN] = data[k]
            k += 1
        out.append(message)
    if k != len(data):
        raise ValueError(f"{len(data)} main-agent calls but {k} assistant messages")
    return out


def _new_user_messages(messages: list[dict], task_idx: int | None) -> list[str]:
    """User messages after the agent's previous reply in this call's input (for the first
    call: after the task message, which is rendered separately)."""
    if task_idx is not None:
        start = task_idx + 1
    else:
        start = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1) + 1
    out = []
    for m in messages[start:]:
        if m.get("role") == "user":
            text = strip_available_variables(str(m.get("content") or "")).strip()
            if text:
                out.append(text)
    return out


def _fit(text: Any, limit: int) -> tuple[str, bool]:
    text = "" if text is None else str(text)
    if len(text) <= limit + TRUNCATION_SLACK:
        return text, False
    return text[:limit], True


def _markers(consistency_data: dict, step_range, config) -> dict[int, str]:
    threshold = (config or {}).get("high_uncertainty_threshold", DEFAULT_HIGH_UNCERTAINTY_THRESHOLD)
    unc = dict((consistency_data or {}).get("step_uncertainties") or {})
    if step_range:
        unc = {k: v for k, v in unc.items() if step_range[0] <= k <= step_range[1]}
    unc = {k: v for k, v in unc.items() if k <= MAX_RENDERED_STEPS}
    ranked = sorted(unc.items(), key=lambda kv: kv[1], reverse=True)
    high = {k: v for k, v in ranked[:HIGH_MARKER_CAP] if v >= threshold}
    elevated = {} if high else {k: v for k, v in ranked[:1] if v > 0}
    markers = {k: f" [⚠️ HIGH UNCERTAINTY: {v}]" for k, v in high.items()}
    markers.update({k: f" [⚠️ ELEVATED UNCERTAINTY: {v}]" for k, v in elevated.items()})
    for k, v in unc.items():
        markers.setdefault(k, f" [uncertainty {v}]")
    return markers


def _render_tool_calls(text: str, tool_calls: list[dict]) -> str:
    calls = []
    for c in tool_calls:
        fn = c.get("function") or {}
        calls.append(f"- {fn.get('name') or c.get('name')}({fn.get('arguments') or c.get('args') or ''})")
    return "\n".join(([text.strip()] if text and text.strip() else []) + ["TOOL CALLS:", *calls])


def _render_tool_results(results: Any) -> str:
    if isinstance(results, str):  # the tracker logs Tool_results as a JSON string
        try:
            results = json.loads(results)
        except ValueError:
            pass
    if not results:
        return "(no tool results recorded)"
    out = []
    for r in results if isinstance(results, list) else [results]:
        if isinstance(r, dict):
            out.append(f"- {r.get('name')} [{r.get('status', '')}]: {r.get('content', '')}")
        else:
            out.append(f"- {r}")
    return "\n".join(out)


def render(messages: list[dict], consistency_data: dict | None, *, step_range=None, config: dict | None = None) -> str:
    """The trajectory section of the generation prompt, from annotated agent-view messages."""
    turns = [m[TURN] for m in messages if m.get("role") == "assistant" and TURN in m]
    if not turns or not messages or messages[0].get("role") != "system":
        raise ValueError("the cuga renderer needs consistency=true CUGA records")
    markers = _markers(consistency_data or {}, step_range, config)
    function_calling = turns[0]["function_calling"]
    lines = [
        "\n=== CONTEXT the agent already had ===",
        turns[0]["system_prompt"].strip("\n"),
        f"\n=== {'USER MESSAGE' if function_calling else 'TASK'} (as the agent received it) ===",
        turns[0]["task"],
    ]
    for k, turn in enumerate(turns, start=1):
        if step_range and not (step_range[0] <= k <= step_range[1]):
            continue
        if k > MAX_RENDERED_STEPS:
            break
        # Function-calling turns show the customer messages the agent is answering (tool
        # results arrive as tool messages). CodeAct's user messages also carry sandbox output,
        # which the OBSERVATION below summarises, so they are not shown.
        for text in turn["user_messages"]:
            msg, cut = _fit(text, USER_MESSAGE_CHARS)
            lines += [f"\n=== USER MESSAGE{' (truncated)' if cut else ''} ===", msg]
        if turn["tool_calls"]:
            body, cut = _fit(_render_tool_calls(turn["output"], turn["tool_calls"]), RESPONSE_CHARS)
            kind = "tool calls"
        else:
            body, cut = _fit(turn["output"], RESPONSE_CHARS)
            kind = "text reply" if turn["function_calling"] else ("reasoning + code" if turn["has_code"] else "no code")
        lines += [f"\n=== Step {k}: AGENT RESPONSE ({kind}{', truncated' if cut else ''}){markers.get(k, '')} ===", body]
        # Function-calling mode runs no reflection, so the tool results are the observation.
        if turn["tool_calls"] and not turn["reflection"]:
            results, cut = _fit(_render_tool_results(turn["tool_results"]), EXECUTION_OUTPUT_CHARS)
            lines += [f"\n=== OBSERVATION (tool results{', truncated' if cut else ''}) ===", results]
            continue
        # A step whose code ran always gets an OBSERVATION; when the reflection model wrote no
        # summary that is said explicitly rather than filled in from the raw output.
        if turn["executed"] or turn["reflection"]:
            lines += ["\n=== OBSERVATION (summary of the execution result) ===", (turn["reflection"] or "").strip() or NO_SUMMARY]
    return "\n".join(lines) + "\n"


def renderer_factory(trajectory: dict, trajectory_ir: dict | None) -> Callable[..., str]:
    def renderer(messages, consistency_data, step_range=None, config=None) -> str:
        return render(messages, consistency_data, step_range=step_range, config=config)

    return renderer


register_trajectory_renderer(RENDERER, renderer_factory)
