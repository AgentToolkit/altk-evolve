"""τ²-bench records for accurate consistency mining (``tau … consistency=true``).

Reads tau2's ``results.json`` from a run of a two-phase ReAct agent (THINK, then ACT, per turn)
made with per-call capture: every agent message after the fixed opening greeting carries
``raw_data.react_capture``::

    {"model": "...",
     "think": {"messages": [...], "tools": null, "output": "<reasoning>"},
     "act":   {"messages": [...], "tools": [<openai tool schema>, ...]}}

``think.messages`` / ``act.messages`` are the exact inputs of that turn's two LLM calls (system
prompt, conversation, and the synthetic THINK / ACT prompt; the ACT prompt carries the
reasoning). The reasoning never enters the conversation, so it cannot be recovered from
``messages``; hence the captured calls. tau2-bench does not record them itself: the agent
adds them (see "tau2 consistency mining" in the README, "Recording requirements").

Each selected simulation becomes one record:

- **messages:** the system prompt, then the conversation with each turn's reasoning inserted as
  its own assistant message before that turn's response, so every agent LLM call is one assistant
  message. Each message is annotated with ``evolve_kind`` (system, greeting, think, act, user,
  tool) and agent messages with ``evolve_turn``; core drops such keys before any request.
- **inference_steps:** one step per agent LLM call, replayed with exactly its captured input.
  THINK outputs and ACT text replies are ``AnyAgent_content`` (text); ACT tool calls are
  ``AnyAgent_tool_calls`` with the bound tools. ``step_number`` is the call's 1-based position
  among the assistant messages (the greeting is position 1 and is not an LLM call, so it is not a
  step). No step sets ``raw_response_type``: the analyzer reads it only to drop resamples whose
  kind (text vs tool call) differs from the recorded one, and those switches are uncertainty to
  score.
- **outcome:** success when the reward is 1.0. Consistency generation does not read it; it
  becomes each guideline's evidence.

The ``tau`` trajectory renderer (registered here) shows the generator the system prompt, the user
messages, each turn's reasoning and response as ``Step k: AGENT REASONING`` /
``Step k: AGENT RESPONSE (text reply | tool calls)``, and tool results, with uncertainty markers
on scored steps (saying, for a flagged tool call, whether the tool or its arguments varied).
"""

from __future__ import annotations

import json

from altk_evolve.llm.guidelines.trajectory_renderers import register_trajectory_renderer

RENDERER = "tau"
CONTENT_STEP = "AnyAgent_content"
TOOL_CALLS_STEP = "AnyAgent_tool_calls"
KIND = "evolve_kind"
TURN = "evolve_turn"


# ---------------------------------------------------------------------------- reading
def _openai_tool_calls(tool_calls: list[dict] | None) -> list[dict]:
    return [
        {
            "id": call.get("id"),
            "type": "function",
            "function": {"name": call["name"], "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False)},
        }
        for call in tool_calls or []
    ]


def events(simulation: dict) -> list[dict]:
    """The conversation in order with each captured turn split into THINK and ACT.

    Kinds: greeting, user, tool, think, act. Agent events carry ``turn`` (1-based, shared by
    a turn's THINK and ACT) and ``position`` (1-based among assistant messages, counting the
    greeting). Raises ValueError for an agent message after the greeting without a capture.
    """
    out: list[dict] = []
    position = turn = 0
    for message in simulation.get("messages") or []:
        role = message.get("role")
        capture = (message.get("raw_data") or {}).get("react_capture") if role == "assistant" else None
        if role == "assistant" and capture:
            turn += 1
            position += 1
            out.append(
                {
                    "kind": "think",
                    "text": capture["think"]["output"] or "",
                    "input": capture["think"]["messages"],
                    "turn": turn,
                    "position": position,
                }
            )
            position += 1
            out.append(
                {
                    "kind": "act",
                    "text": message.get("content") or "",
                    "tool_calls": _openai_tool_calls(message.get("tool_calls")),
                    "input": capture["act"]["messages"],
                    "tools": capture["act"].get("tools"),
                    "model": capture.get("model"),
                    "turn": turn,
                    "position": position,
                }
            )
        elif role == "assistant":
            if position:  # only the first assistant message, the fixed greeting, is not an LLM call
                raise ValueError("agent message without react_capture (was the run made with call capture on?)")
            position += 1
            out.append({"kind": "greeting", "text": message.get("content") or "", "position": position})
        elif role == "user":
            out.append({"kind": "user", "text": message.get("content") or ""})
        elif role == "tool":
            out.append({"kind": "tool", "text": message.get("content") or "", "id": message.get("id"), "error": message.get("error")})
    if not turn:
        raise ValueError("no captured agent turn")
    return out


def _system_prompt(evs: list[dict]) -> str:
    first = next(e for e in evs if e["kind"] == "act")
    return str(first["input"][0]["content"])


def record_messages(evs: list[dict]) -> list[dict]:
    """OpenAI-format messages, one assistant message per agent LLM call (plus the greeting)."""
    messages: list[dict] = [{"role": "system", "content": _system_prompt(evs), KIND: "system"}]
    for e in evs:
        kind = e["kind"]
        if kind in ("greeting", "think"):
            message = {"role": "assistant", "content": e["text"], KIND: kind}
        elif kind == "act":
            message = {"role": "assistant", "content": e["text"] or None, KIND: kind}
            if e["tool_calls"]:
                message["tool_calls"] = e["tool_calls"]
        elif kind == "user":
            message = {"role": "user", "content": e["text"], KIND: kind}
        else:
            message = {"role": "tool", "tool_call_id": e["id"], "content": e["text"], KIND: kind}
            if e.get("error"):
                message["evolve_error"] = True
        if "turn" in e:
            message[TURN] = e["turn"]
        messages.append(message)
    return messages


def inference_steps(evs: list[dict], resample_model: str) -> list[dict]:
    """Every agent LLM call as a step, replayed with its captured input."""
    steps = []
    for e in evs:
        if e["kind"] == "think":
            steps.append(
                {
                    "name": CONTENT_STEP,
                    "step_number": e["position"],
                    "raw_response": e["text"],
                    "messages": e["input"],
                    "llm_params": {"model": resample_model},
                }
            )
        elif e["kind"] == "act":
            step = {
                "name": TOOL_CALLS_STEP if e["tool_calls"] else CONTENT_STEP,
                "step_number": e["position"],
                "raw_response": e["tool_calls"] or e["text"],
                "messages": e["input"],
                "llm_params": {"model": resample_model},
            }
            if e["tools"]:
                step["tools"] = e["tools"]
            steps.append(step)
    return steps


def plain_model(model: str | None) -> str | None:
    """'litellm_proxy/Azure/gpt-4.1' -> 'Azure/gpt-4.1'."""
    return model.split("litellm_proxy/", 1)[-1] if model else model


# ---------------------------------------------------------------------------- rendering
REASONING_LABEL = "AGENT REASONING"
RESPONSE_CHARS, TOOL_RESULT_CHARS, USER_MESSAGE_CHARS = 6000, 2500, 2500
HIGH_THRESHOLD, HIGH_CAP = 0.15, 5


def _fit(text: str | None, limit: int) -> tuple[str, bool]:
    text = text or ""
    return (text, False) if len(text) <= limit + 64 else (text[:limit], True)


def tool_call_qualifiers(ir: dict | None) -> dict[int, str]:
    """step_number -> what varied across a tool-call step's samples, from the per-field
    consistencies analysis writes into each IR step (function_name, function_arguments)."""
    out = {}
    for step in (ir or {}).get("steps", []):
        fields = (step.get("consistency") or {}).get("field_consistencies") or {}
        name_varied = (fields.get("function_name") or {}).get("consistency", 1.0) < 0.999
        args_varied = (fields.get("function_arguments") or {}).get("consistency", 1.0) < 0.999
        if name_varied and args_varied:
            out[step["step_number"]] = "uncertain about which tool to call and how to fill parameters"
        elif name_varied:
            out[step["step_number"]] = "uncertain about which tool to call"
        elif args_varied:
            out[step["step_number"]] = "uncertain about how to fill parameters"
    return out


def _markers(consistency_data: dict | None, config: dict | None, qualifiers: dict[int, str]) -> dict:
    threshold = (config or {}).get("high_uncertainty_threshold", HIGH_THRESHOLD)
    uncertainty = {int(k): v for k, v in ((consistency_data or {}).get("step_uncertainties") or {}).items()}
    ranked = sorted(uncertainty.items(), key=lambda kv: kv[1], reverse=True)
    high = {k: v for k, v in ranked[:HIGH_CAP] if v >= threshold}
    elevated = {} if high else {k: v for k, v in ranked[:1] if v > 0}

    def why(k: int) -> str:  # only flagged markers say what varied
        return f" — {qualifiers[k]}" if k in qualifiers else ""

    marks = {k: f" [⚠️ HIGH UNCERTAINTY: {v}{why(k)}]" for k, v in high.items()}
    marks.update({k: f" [⚠️ ELEVATED UNCERTAINTY: {v}{why(k)}]" for k, v in elevated.items()})
    for k, v in uncertainty.items():
        marks.setdefault(k, f" [uncertainty {v}]")
    return marks


def _tool_result(text: str) -> str:
    try:
        return json.dumps(json.loads(text), ensure_ascii=False)
    except (ValueError, TypeError):
        return text


def render(messages: list[dict], consistency_data: dict | None, config: dict | None = None, ir: dict | None = None) -> str:
    """The generator's view of a record built by this adapter (see the module docstring).

    Nothing after the agent's last call is shown (e.g. the user simulator's stop marker).
    """
    if not messages or messages[0].get(KIND) != "system":
        raise ValueError("the tau renderer needs tau consistency=true records")
    marks = _markers(consistency_data, config, tool_call_qualifiers(ir))
    lines = ["\n=== CONTEXT the agent already had ===", (messages[0].get("content") or "").strip("\n")]
    agent = [i for i, m in enumerate(messages) if m.get(KIND) in ("think", "act")]
    position = 0
    for message in messages[1 : (agent[-1] + 1) if agent else len(messages)]:
        kind = message.get(KIND)
        if message.get("role") == "assistant":
            position += 1
        if kind == "greeting":
            lines += ["\n=== AGENT MESSAGE (fixed opening greeting) ===", message.get("content") or ""]
        elif kind == "user":
            text, cut = _fit(message.get("content"), USER_MESSAGE_CHARS)
            lines += [f"\n=== USER MESSAGE{' (truncated)' if cut else ''} ===", text]
        elif kind == "think":
            text, cut = _fit(message.get("content"), RESPONSE_CHARS)
            lines += [f"\n=== Step {message[TURN]}: {REASONING_LABEL}{', truncated' if cut else ''}{marks.get(position, '')} ===", text]
        elif kind == "act":
            text = message.get("content") or ""
            if message.get("tool_calls"):
                calls = [f"- {c['function']['name']}({c['function']['arguments']})" for c in message["tool_calls"]]
                body, label = "\n".join(([text.strip()] if text.strip() else []) + ["TOOL CALLS:", *calls]), "tool calls"
            else:
                body, label = text, "text reply"
            body, cut = _fit(body, RESPONSE_CHARS)
            lines += [
                f"\n=== Step {message[TURN]}: AGENT RESPONSE ({label}{', truncated' if cut else ''}){marks.get(position, '')} ===",
                body,
            ]
        elif kind == "tool":
            text, cut = _fit(_tool_result(message.get("content") or ""), TOOL_RESULT_CHARS)
            lines += [
                f"\n=== OBSERVATION (tool result{', error' if message.get('evolve_error') else ''}{', truncated' if cut else ''}) ===",
                text,
            ]
    return "\n".join(lines) + "\n"


def renderer_factory(trajectory: dict, trajectory_ir: dict | None):
    """Registered as the ``tau`` renderer: renders the record's own messages, with
    tool-call qualifiers from the IR the analysis fills in."""

    def renderer(messages, consistency_data, step_range=None, config=None):
        return render(trajectory["messages"], consistency_data, config, trajectory_ir)

    return renderer


register_trajectory_renderer(RENDERER, renderer_factory)
