"""The CUGA adapter's consistency=true records and the ``cuga`` renderer, on synthetic bundles."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from altk_evolve.llm.guidelines.trajectory_renderers import registered_trajectory_renderers
from altk_evolve.processing.builtin import GuidelineConfig, GuidelineProcessor
from altk_evolve.processing.models import ProcessorContext, Trajectory
from altk_evolve.schema.guidelines import GuidelineGenerationResult

from experiments.guideline_pipeline.adapters import AdapterRecord
from experiments.guideline_pipeline.adapters.cuga import CugaAdapter
from experiments.guideline_pipeline.adapters.cuga_consistency import NO_SUMMARY, TURN, render

pytestmark = pytest.mark.unit

BUNDLE = Path(__file__).parent / "fixtures" / "cuga_bundle_demo"
PROFILE = Path(__file__).parents[1] / "profiles" / "cuga_consistency.json"

SYSTEM = "# ROLE\nYou are a customer service agent."
PURPOSE = "Purpose: Testing that the agent refuses a cancellation the policy does not allow."
CUSTOMER = "Hi, I'd like to cancel my reservation EHGLP3."


def flattened(messages: list[dict]) -> str:
    names = {"system": "System", "user": "Human", "assistant": "AI", "tool": "Tool"}
    return "\n".join(f"{names[m['role']]}: {m['content']}" for m in messages)


def write_bundle(tmp_path: Path, tasks: dict[str, dict], benchmark: str = "tau2") -> Path:
    bundle = tmp_path / "bundle"
    (bundle / "trajectories").mkdir(parents=True)
    metadata = {
        "bundle_version": "2",
        "benchmark": benchmark,
        "run": {"eval_key": "train"},
        "runtime_config": {"env_vars": {"MODEL_NAME": "Azure/gpt-4.1"}},
    }
    (bundle / "metadata.json").write_text(json.dumps(metadata))
    for task_id, task in tasks.items():
        (bundle / "trajectories" / f"{task_id}.json").write_text(json.dumps(task))
    return bundle


def codeact_task(intent: str = PURPOSE) -> dict:
    """Two main-agent calls: code that runs (reflected on), then a text answer."""
    first = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": CUSTOMER}]
    reply1 = "I'll look up the reservation.\n```python\nprint(await get_reservation_details('EHGLP3'))\n```"
    observation = "Execution output:\n{'cabin': 'basic_economy'}"
    second = [*first, {"role": "assistant", "content": reply1}, {"role": "user", "content": observation}]
    reply2 = "Basic economy reservations cannot be cancelled."
    return {
        "task_id": "0",
        "intent": intent,
        "score": 1.0,
        "steps": [
            {
                "name": "Raw_Assistant_Response",
                "data": reply1,
                "prompts": [{"role": "system", "value": flattened(first)}, {"role": "assistant", "value": reply1}],
            },
            {"name": "Assistant_code", "data": "print(await get_reservation_details('EHGLP3'))"},
            {"name": "User_output", "data": "{'cabin': 'basic_economy'}"},
            {
                "name": "User_return",
                "data": observation,
                "prompts": [
                    {"role": "system", "value": "System: reflect"},
                    {"role": "assistant", "value": "STATUS: found it\nNEXT: explain the policy"},
                ],
            },
            {
                "name": "Raw_Assistant_Response",
                "data": reply2,
                "prompts": [{"role": "system", "value": flattened(second)}, {"role": "assistant", "value": reply2}],
            },
        ],
    }


TOOLS = [{"type": "function", "function": {"name": "get_reservation_details", "parameters": {"type": "object"}}}]
CALL = {"type": "function", "id": "call_1", "function": {"name": "get_reservation_details", "arguments": '{"reservation_id": "EHGLP3"}'}}


def structured(messages: list[dict], response: dict) -> list[dict]:
    return [
        {"role": "system", "value": "System: (flattened)"},
        {"role": "chat_messages_json", "value": json.dumps(messages)},
        {"role": "tools_json", "value": json.dumps(TOOLS)},
        {"role": "response_message_json", "value": json.dumps(response)},
        {"role": "assistant", "value": response.get("content") or ""},
    ]


def fc_task() -> dict:
    """A tool call, then a text answer; function-calling mode runs no reflection."""
    first = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": CUSTOMER}]
    call = {"role": "assistant", "content": None, "tool_calls": [CALL]}
    result = {"role": "tool", "tool_call_id": "call_1", "content": '{"cabin": "basic_economy"}'}
    second: list[dict] = [*first, call, result]
    answer = {"role": "assistant", "content": "Basic economy reservations cannot be cancelled."}
    return {
        "task_id": "1",
        "intent": "",
        "score": 0.0,
        "steps": [
            {"name": "Assistant_tool_calls", "data": json.dumps([{"name": "get_reservation_details"}]), "prompts": structured(first, call)},
            {
                "name": "Tool_results",
                "data": json.dumps([{"name": "get_reservation_details", "status": "success", "content": '{"cabin": "basic_economy"}'}]),
            },
            {"name": "Raw_Assistant_Response", "data": answer["content"], "prompts": structured(second, answer)},
        ],
    }


def record(bundle: Path, task_id: str, **options: str) -> AdapterRecord:
    return {r.trace_id: r for r in CugaAdapter().configure({"consistency": "true", **options}).records(bundle)}[task_id]


def steps(rec: AdapterRecord) -> list[dict]:
    assert rec.inference_steps is not None
    return rec.inference_steps


def test_consistency_implies_agent_view_and_rejects_steps():
    assert CugaAdapter().configure({"consistency": "true"}).conversion == "agent_view"
    with pytest.raises(ValueError, match="needs conversion=agent_view"):
        CugaAdapter().configure({"consistency": "true", "conversion": "steps"})
    with pytest.raises(ValueError, match="resample_model needs consistency=true"):
        CugaAdapter().configure({"resample_model": "m"})


def test_tau2_codeact_steps_replay_each_call_with_its_recorded_input(tmp_path: Path):
    rec = record(write_bundle(tmp_path, {"0": codeact_task()}), "0")
    first, second = steps(rec)
    assert [s["name"] for s in steps(rec)] == ["AnyAgent_content", "AnyAgent_content"]
    assert [s["step_number"] for s in steps(rec)] == [1, 2]
    assert first["messages"] == [{"role": "system", "content": SYSTEM}, {"role": "user", "content": CUSTOMER}]
    assert second["messages"][-1]["content"].startswith("Execution output:")
    assert first["llm_params"] == {"model": "Azure/gpt-4.1"}  # the bundle's MODEL_NAME
    assert "tools" not in first
    # τ²'s intent is the test description; the task is the customer's opening message.
    assert next(m for m in rec.messages if m["role"] == "user")["content"] == CUSTOMER
    assert sum(1 for m in rec.messages if m["role"] == "assistant") == len(steps(rec))


def test_resample_model_overrides_the_record_model(tmp_path: Path):
    rec = record(write_bundle(tmp_path, {"0": codeact_task()}), "0", resample_model="openai/other")
    assert {s["llm_params"]["model"] for s in steps(rec)} == {"openai/other"}


def test_tau2_function_calling_steps_keep_tool_calls_and_tools(tmp_path: Path):
    rec = record(write_bundle(tmp_path, {"1": fc_task()}), "1")
    call, answer = steps(rec)
    assert call["name"] == "AnyAgent_tool_calls" and call["raw_response_type"] == "tool_calls"
    assert call["raw_response"] == [CALL] and call["tools"] == TOOLS
    assert answer["name"] == "AnyAgent_content" and answer["raw_response"] == "Basic economy reservations cannot be cancelled."
    # The structured input is replayed as recorded, tool_calls and tool_call_id included.
    assert answer["messages"][2]["tool_calls"] == [CALL] and answer["messages"][3]["tool_call_id"] == "call_1"


def test_an_empty_intent_is_read_in_a_tau2_run(tmp_path: Path):
    # fc_task's intent is "": τ²-bench retail records none, and the run is still discovered.
    assert record(write_bundle(tmp_path, {"1": fc_task()}), "1").trace_id == "1"


def test_outside_tau2_an_unmatched_intent_is_not_guessed(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    bundle = write_bundle(tmp_path, {"0": codeact_task(), "2": codeact_task(intent=CUSTOMER)}, benchmark="appworld")
    records = {r.trace_id for r in CugaAdapter().configure({"consistency": "true"}).records(bundle)}
    assert records == {"2"}
    assert "task message not found" in caplog.text


def test_each_assistant_message_carries_its_render_data(tmp_path: Path):
    rec = record(write_bundle(tmp_path, {"0": codeact_task()}), "0")
    turns = [m[TURN] for m in rec.messages if m["role"] == "assistant"]
    assert [t["has_code"] for t in turns] == [True, False]
    assert turns[0]["reflection"].startswith("STATUS: found it") and turns[0]["executed"]
    assert turns[0]["system_prompt"] == SYSTEM and turns[0]["task"] == CUSTOMER


def test_codeact_render(tmp_path: Path):
    rec = record(write_bundle(tmp_path, {"0": codeact_task()}), "0")
    text = render(rec.messages, {"step_uncertainties": {1: 0.4, 2: 0.0}}, config={"high_uncertainty_threshold": 0.15})
    assert "=== CONTEXT the agent already had ===\n" + SYSTEM in text
    assert "=== TASK (as the agent received it) ===\n" + CUSTOMER in text
    assert "=== Step 1: AGENT RESPONSE (reasoning + code) [⚠️ HIGH UNCERTAINTY: 0.4] ===" in text
    assert "=== OBSERVATION (summary of the execution result) ===\nSTATUS: found it" in text
    assert "=== Step 2: AGENT RESPONSE (no code) [uncertainty 0.0] ===" in text
    assert PURPOSE not in text


def test_codeact_render_says_when_no_summary_was_written(tmp_path: Path):
    task = codeact_task()
    task["steps"][3].pop("prompts")  # the reflection call was not recorded
    rec = record(write_bundle(tmp_path, {"0": task}), "0")
    assert "=== OBSERVATION (summary of the execution result) ===\n" + NO_SUMMARY in render(rec.messages, {})


def test_function_calling_render(tmp_path: Path):
    rec = record(write_bundle(tmp_path, {"1": fc_task()}), "1")
    text = render(rec.messages, {"step_uncertainties": {1: 0.3}})
    assert "=== USER MESSAGE (as the agent received it) ===\n" + CUSTOMER in text
    assert "=== Step 1: AGENT RESPONSE (tool calls) [⚠️ HIGH UNCERTAINTY: 0.3] ===" in text
    assert '- get_reservation_details({"reservation_id": "EHGLP3"})' in text
    assert "=== OBSERVATION (tool results) ===\n- get_reservation_details [success]" in text
    assert "=== Step 2: AGENT RESPONSE (text reply) ===" in text


def test_render_rejects_records_without_render_data():
    with pytest.raises(ValueError, match="consistency=true"):
        render([{"role": "system", "content": "s"}, {"role": "assistant", "content": "a"}], {})


def test_consistency_and_agent_view_records_differ_in_revision(tmp_path: Path):
    bundle = write_bundle(tmp_path, {"0": codeact_task()})
    plain = {r.trace_id: r for r in CugaAdapter().configure({"conversion": "agent_view"}).records(bundle)}["0"]
    assert plain.inference_steps is None
    assert record(bundle, "0").batch.revision != plain.batch.revision


def test_a_run_without_recorded_prompts_fails_with_the_recording_requirements(tmp_path: Path):
    task = codeact_task()
    for step in task["steps"]:
        step.pop("prompts", None)
    with pytest.raises(ValueError, match="Recording requirements"):
        list(CugaAdapter().configure({"consistency": "true"}).records(write_bundle(tmp_path, {"0": task})))


def test_appworld_bundle_records_keep_the_example_conversation_out_of_messages(tmp_path: Path):
    bundle = Path(shutil.copytree(BUNDLE, tmp_path / "evaluation_bundle"))
    rec = {r.trace_id: r for r in CugaAdapter().configure({"consistency": "true"}).records(bundle)}["demo_01_1"]
    plain = {r.trace_id: r for r in CugaAdapter().configure({"conversion": "agent_view"}).records(bundle)}["demo_01_1"]
    # The replayed input keeps everything the agent was sent; the messages stay the agent view.
    assert [{k: v for k, v in m.items() if k != TURN} for m in rec.messages] == plain.messages
    assert len(steps(rec)[0]["messages"]) >= len([m for m in plain.messages if m["role"] != "assistant"])


def test_profile_validates_and_names_the_registered_renderer():
    config = json.loads(PROFILE.read_text())["processors"][0]["config"]
    validated = GuidelineConfig.model_validate(config)
    assert validated.trajectory_renderer == "cuga" and "cuga" in registered_trajectory_renderers()
    assert {"model", "guidelines_model", "custom_llm_provider"}.isdisjoint(config)


def test_processor_passes_the_steps_and_the_cuga_renderer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import altk_evolve.llm.guidelines.consistency_guidelines as cg

    seen: dict = {}

    def fake(trajectory, *, options, trajectory_ir=None, trajectory_renderer=None, **_):
        seen.update(ir=trajectory_ir, text=trajectory_renderer(trajectory["messages"], {"step_uncertainties": {1: 0.5}}))
        return [GuidelineGenerationResult(guidelines=[], task_description=trajectory_ir["task"])]

    monkeypatch.setattr(cg, "generate_consistency_guidelines", fake)
    config = json.loads(PROFILE.read_text())["processors"][0]["config"]
    rec = record(write_bundle(tmp_path, {"0": codeact_task()}), "0")
    GuidelineProcessor.from_config(config).process(
        Trajectory.model_validate(rec.to_trajectory().model_dump()), context=ProcessorContext("op")
    )
    assert seen["ir"]["task"] == CUSTOMER and len(seen["ir"]["steps"]) == 2
    assert "=== Step 1: AGENT RESPONSE (reasoning + code) [⚠️ HIGH UNCERTAINTY: 0.5] ===" in seen["text"]


def test_a_tool_call_reply_without_text_keeps_an_empty_output(tmp_path: Path):
    task = fc_task()
    # A merged helper call (the final-answer classifier) leaves its reply among the flattened entries.
    task["steps"][0]["prompts"].append({"role": "assistant", "value": '{"auto_continue": true}'})
    task["steps"][0]["prompts"].insert(0, {"role": "assistant", "value": '{"auto_continue": true}'})
    rec = record(write_bundle(tmp_path, {"1": task}), "1")
    first = next(m for m in rec.messages if m["role"] == "assistant")
    assert first[TURN]["output"] == ""
    assert "auto_continue" not in render(rec.messages, {})
