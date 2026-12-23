"""AppWorld records for accurate consistency mining (``--adapter-option consistency=true``).

Instead of ``logs/environment_io.md``, each task is read from ``logs/lm_calls.jsonl``, which the
ReAct agent's runner writes natively: one line per LLM call, ``{"input": {"messages": [...],
...}, "output": {"choices": [...], ...}}``. Consistency mining then replays every call with
exactly its captured input.

The agent's prompt is a conversation: a setup message, a worked few-shot example of another task
written as an earlier exchange (assistant code turns and ``Output:`` user turns), the key
instructions and then the task. Each call's input is the previous call's input plus its response
and the resulting observation, so the last call's input plus its response is the whole
trajectory.

Each task becomes one record:

- **messages:** that whole conversation, in order. Every message carries ``evolve_kind``
  (``setup``, ``demo``, ``instructions``, ``task``, ``agent``, ``observation``); the task message
  also carries ``evolve_task_description`` (the instruction alone, without the prompt's fixed
  lead-in and the user's identity: the guidelines' task description, which generation,
  consolidation and retrieval use); the prompt messages before the task carry
  ``evolve_context: true`` (seen by the agent, not part of its trajectory). Core drops such keys
  before any request. ``cache_control`` and the response fields the runner copies into history
  (``refusal``, ``annotations``, ``audio``, ``function_call``, ``tool_calls``) are dropped. The
  last call's response, which no later input contains, ends it.
- **inference_steps:** one ``AnyAgent_content`` (text: thought + code) step per agent call,
  replayed with its captured input (few-shot example included). The recorded response is the raw
  model output (the history may add a trailing newline, or keep only the first code block when
  the model wrote several). ``step_number`` is the call's position among the assistant messages,
  so it counts the example's assistant turns first: those turns have no step and are never
  resampled or scored. A call whose response is empty (an API error ended the task) is no step.

The ``appworld`` trajectory renderer (registered here) shows the generator the setup, the few-shot
example (labelled as an earlier conversation shown to the agent, not scored), the key
instructions, the task, then ``Step k: AGENT RESPONSE`` (k = 1.. over the agent's own calls) with
uncertainty markers, each followed by its observation.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from altk_evolve.llm.guidelines.trajectory_renderers import register_trajectory_renderer

logger = logging.getLogger(__name__)

RENDERER = "appworld"
STEP = "AnyAgent_content"
KIND, CONTEXT, TASK_DESCRIPTION = "evolve_kind", "evolve_context", "evolve_task_description"
_DROP = {"cache_control", "refusal", "annotations", "audio", "function_call", "tool_calls"}
# Mirrors of core's marker rules (format_trajectory_data); the generation prompt describes
# exactly this vocabulary.
HIGH_THRESHOLD, HIGH_CAP = 0.15, 5
RESPONSE_CHARS, OBSERVATION_CHARS = 6000, 2500


def instruction_of(task_message: str) -> str:
    """The task's instruction: the text after the task message's last ``Task:`` (the prompt
    renders ``Task: {{ instruction }}`` last), or the whole message when it has no ``Task:``."""
    head, sep, tail = task_message.rpartition("Task:")
    return tail.strip() if sep else task_message.strip()


def _clean(message: dict) -> dict:
    return {k: v for k, v in message.items() if k not in _DROP and not (k == "name" and v is None)}


def response_of(call: dict) -> str:
    choices = (call.get("output") or {}).get("choices") or []
    content = ((choices[0] if choices else {}).get("message") or {}).get("content")
    return content if isinstance(content, str) else ""


def read_calls(path: Path) -> list[dict]:
    """The task's LLM calls; a truncated last line (a killed run) is dropped with a warning."""
    calls = []
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            calls.append(json.loads(line))
        except ValueError:
            if i == len(lines) - 1:
                logger.warning("%s: dropping an unreadable last line", path)
                break
            raise
    return calls


def conversation(calls: list[dict]) -> tuple[list[dict], int]:
    """(annotated messages, number of few-shot assistant turns) from a task's calls.

    Raises ValueError when the calls do not accumulate (each input = the previous input + one
    assistant turn + one observation turn), which this reconstruction relies on.
    """
    inputs = [[_clean(m) for m in c["input"]["messages"]] for c in calls]
    for k in range(len(inputs) - 1):
        a, b = inputs[k], inputs[k + 1]
        if b[: len(a)] != a or [m["role"] for m in b[len(a) :]] != ["assistant", "user"]:
            raise ValueError(f"call {k + 2}'s input does not extend call {k + 1}'s")
    prompt = inputs[0]
    if not prompt or prompt[-1]["role"] != "user":
        raise ValueError("the first call's input does not end with the task (a user message)")
    task_index = len(prompt) - 1
    last_demo_assistant = max((i for i, m in enumerate(prompt[:task_index]) if m["role"] == "assistant"), default=None)
    demo_end = (last_demo_assistant + 1) if last_demo_assistant is not None else 0  # index of the example's last output
    messages = []
    for i, m in enumerate(inputs[-1]):
        m = dict(m)
        if i == 0:
            m[KIND], m[CONTEXT] = "setup", True
        elif i < task_index and i <= demo_end:
            m[KIND], m[CONTEXT] = "demo", True
        elif i < task_index:
            m[KIND], m[CONTEXT] = "instructions", True
        elif i == task_index:
            m[KIND] = "task"
            m[TASK_DESCRIPTION] = instruction_of(m.get("content") or "")
        else:
            m[KIND] = "agent" if m["role"] == "assistant" else "observation"
        messages.append(m)
    messages.append({"role": "assistant", "content": response_of(calls[-1]), KIND: "agent"})
    n_demo = sum(1 for m in prompt[:task_index] if m["role"] == "assistant")
    return messages, n_demo


def inference_steps(calls: list[dict], n_demo: int, resample_model: str | None) -> list[dict]:
    steps = []
    for k, call in enumerate(calls):
        response = response_of(call)
        if not response.strip():
            continue
        captured = call["input"]
        steps.append(
            {
                "name": STEP,
                "step_number": n_demo + k + 1,
                "raw_response": response,
                "messages": captured["messages"],
                "llm_params": {"model": resample_model or captured.get("model")},
            }
        )
    return steps


def _fit(text: str | None, limit: int) -> tuple[str, bool]:
    text = text or ""
    return (text, False) if len(text) <= limit + 64 else (text[:limit], True)


def _markers(consistency_data: dict | None, config: dict | None) -> dict[int, str]:
    threshold = (config or {}).get("high_uncertainty_threshold", HIGH_THRESHOLD)
    uncertainty = {int(k): v for k, v in ((consistency_data or {}).get("step_uncertainties") or {}).items()}
    ranked = sorted(uncertainty.items(), key=lambda kv: kv[1], reverse=True)
    high = {k: v for k, v in ranked[:HIGH_CAP] if v >= threshold}
    elevated = {} if high else {k: v for k, v in ranked[:1] if v > 0}
    marks = {k: f" [⚠️ HIGH UNCERTAINTY: {v}]" for k, v in high.items()}
    marks.update({k: f" [⚠️ ELEVATED UNCERTAINTY: {v}]" for k, v in elevated.items()})
    for k, v in uncertainty.items():
        marks.setdefault(k, f" [uncertainty {v}]")
    return marks


def render(messages: list[dict], consistency_data: dict | None, config: dict | None = None) -> str:
    """The trajectory section of the generation prompt, from a consistency=true record's messages."""
    if not any(m.get(KIND) == "task" for m in messages):
        raise ValueError("the appworld renderer needs appworld consistency=true records")
    marks = _markers(consistency_data, config)
    lines: list[str] = []
    position = step = 0  # position: among all assistant messages (IR step numbers); step: the agent's own
    demo_open = False
    for m in messages:
        kind, content = m.get(KIND), m.get("content") or ""
        if m.get("role") == "assistant":
            position += 1
        if kind == "setup":
            lines += ["\n=== CONTEXT the agent already had: setup ===", content.strip("\n")]
        elif kind == "demo":
            if not demo_open:
                lines.append(
                    "\n=== FEW-SHOT EXAMPLE (another task, shown to the agent as an earlier conversation; not part of this trajectory, not scored) ==="
                )
                demo_open = True
            lines += [f"[example {'AGENT' if m['role'] == 'assistant' else 'OUTPUT'}]", content.strip("\n")]
        elif kind == "instructions":
            lines += ["\n=== CONTEXT the agent already had: instructions ===", content.strip("\n")]
        elif kind == "task":
            lines += ["\n=== TASK ===", content.strip("\n")]
        elif kind == "agent":
            step += 1
            body, cut = _fit(content, RESPONSE_CHARS)
            lines += [f"\n=== Step {step}: AGENT RESPONSE{' (truncated)' if cut else ''}{marks.get(position, '')} ===", body.strip("\n")]
        elif kind == "observation":
            body, cut = _fit(content, OBSERVATION_CHARS)
            lines += [f"\n=== OBSERVATION{' (truncated)' if cut else ''} ===", body.strip("\n")]
    return "\n".join(lines) + "\n"


def renderer_factory(trajectory: dict, trajectory_ir: dict | None):
    """Registered as ``appworld``: renders the record's own (annotated) messages."""

    def renderer(messages, consistency_data, step_range=None, config=None):
        return render(trajectory["messages"], consistency_data, config)

    return renderer


register_trajectory_renderer(RENDERER, renderer_factory)
