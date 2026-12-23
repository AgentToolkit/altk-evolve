"""tau consistency=true: captured τ²-bench ReAct runs -> records with inference_steps, plus the tau renderer."""

from __future__ import annotations

import json

import pytest

from altk_evolve.llm.guidelines.trajectory_renderers import get_trajectory_renderer_factory
from experiments.guideline_pipeline.adapters import get_adapter
from experiments.guideline_pipeline.adapters.tau_consistency import CONTENT_STEP, TOOL_CALLS_STEP, render

SYSTEM = {"role": "system", "content": "POLICY"}


def _capture(reasoning, history, tools=True):
    return {
        "model": "litellm_proxy/Azure/gpt-4.1",
        "think": {"messages": [SYSTEM, *history, {"role": "user", "content": "THINK"}], "tools": None, "output": reasoning},
        "act": {
            "messages": [SYSTEM, *history, {"role": "user", "content": f"ACT {reasoning}"}],
            "tools": [{"type": "function", "function": {"name": "get"}}] if tools else None,
        },
    }


def _simulation(task_id, reward=1.0, trial=0, captured=True):
    hello = {"role": "user", "content": "I want to cancel"}
    return {
        "task_id": task_id,
        "trial": trial,
        "reward_info": {"reward": reward},
        "messages": [
            {"role": "assistant", "content": "Hi! How can I help you today?"},
            hello,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "name": "get", "arguments": {"id": "R1"}}],
                "raw_data": {"react_capture": _capture("look it up", [hello])} if captured else None,
            },
            {"role": "tool", "id": "c1", "content": '{"status": "ok"}'},
            {"role": "assistant", "content": "Done.", "raw_data": {"react_capture": _capture("confirm", [hello])}},
            {"role": "user", "content": "###STOP###"},
        ],
    }


@pytest.fixture
def run(tmp_path):
    sims = [_simulation("1"), _simulation("2", reward=0.0), _simulation("1", trial=1), _simulation("3", captured=False)]
    (tmp_path / "results.json").write_text(json.dumps({"simulations": sims}))
    (tmp_path / "split.json").write_text(json.dumps({"train": ["1", "3"], "test": ["2"]}))
    return tmp_path


def test_records_carry_every_agent_call_as_a_step_numbered_by_assistant_position(run):
    records = list(get_adapter("tau", {"consistency": "true", "tasks": "1"}).records(run))
    assert [r.trace_id for r in records] == ["1"]
    record = records[0]
    assert [m["role"] for m in record.messages] == [
        "system",
        "assistant",
        "user",
        "assistant",
        "assistant",
        "tool",
        "assistant",
        "assistant",
        "user",
    ]
    assert [(s["name"], s["step_number"]) for s in record.inference_steps] == [
        (CONTENT_STEP, 2),
        (TOOL_CALLS_STEP, 3),
        (CONTENT_STEP, 4),
        (CONTENT_STEP, 5),
    ]
    think, act = record.inference_steps[:2]
    assert think["raw_response"] == "look it up" and "tools" not in think
    assert act["messages"][-1]["content"] == "ACT look it up" and act["tools"][0]["function"]["name"] == "get"
    assert act["raw_response"][0]["function"] == {"name": "get", "arguments": '{"id": "R1"}'}
    assert all("raw_response_type" not in s for s in record.inference_steps)
    assert all(s["llm_params"] == {"model": "Azure/gpt-4.1"} for s in record.inference_steps)
    assert record.outcome.success is True and record.batch.batch_id == "trial0"


def test_split_file_selects_and_uncaptured_runs_are_skipped(run, caplog):
    adapter = get_adapter("tau", {"consistency": "true", "split_file": str(run / "split.json"), "splits": "train"})
    assert [r.trace_id for r in adapter.records(run)] == ["1"]  # 3 has no capture
    assert "skipping task 3" in caplog.text
    default = get_adapter("tau", {"consistency": "true", "split_file": str(run / "split.json")})
    assert "2" not in [r.trace_id for r in default.records(run)]  # test split excluded by default


def test_trial_and_failed_outcome(run):
    assert [r.trace_id for r in get_adapter("tau", {"consistency": "true", "trial": "1"}).records(run)] == ["1"]
    two = next(r for r in get_adapter("tau", {"consistency": "true", "tasks": "2"}).records(run))
    assert two.outcome.success is False


def test_samples_from_attaches_cached_samples_by_name_and_response(run, tmp_path):
    first = next(get_adapter("tau", {"consistency": "true", "tasks": "1"}).records(run))
    cached = [dict(s, step_number=s["step_number"] - 1, sampling={"raw_samples": [s["step_number"]]}) for s in first.inference_steps[:2]]
    (tmp_path / "cache" / "1").mkdir(parents=True)
    (tmp_path / "cache" / "1" / "trajectory_ir.1_cns.json").write_text(json.dumps({"steps": cached}))
    record = next(get_adapter("tau", {"consistency": "true", "tasks": "1", "samples_from": str(tmp_path / "cache")}).records(run))
    assert [s.get("sampling") for s in record.inference_steps] == [{"raw_samples": [2]}, {"raw_samples": [3]}, None, None]
    assert record.metadata["reused_samples"] == 2
    assert record.batch.revision != first.batch.revision


def test_options_are_validated():
    with pytest.raises(ValueError, match="splits needs split_file"):
        get_adapter("tau", {"consistency": "true", "splits": "train"})
    with pytest.raises(ValueError, match="trial must be an integer"):
        get_adapter("tau", {"consistency": "true", "trial": "x"})
    with pytest.raises(ValueError, match="Unknown tau option"):
        get_adapter("tau", {"consistency": "true", "nope": "1"})


def test_renderer_shows_turns_and_flags_the_uncertain_tool_call(run):
    record = next(get_adapter("tau", {"consistency": "true", "tasks": "1"}).records(run))
    ir = {
        "steps": [
            dict(
                record.inference_steps[1],
                consistency={"field_consistencies": {"function_name": {"consistency": 1.0}, "function_arguments": {"consistency": 0.5}}},
            )
        ]
    }
    renderer = get_trajectory_renderer_factory("tau")(record.model_dump(), ir)
    text = renderer([], {"step_uncertainties": {"3": 0.4, "2": 0.0}}, config={"high_uncertainty_threshold": 0.15})
    assert "=== AGENT MESSAGE (fixed opening greeting) ===" in text
    assert "=== Step 1: AGENT REASONING [uncertainty 0.0] ===" in text
    assert "=== Step 1: AGENT RESPONSE (tool calls) [⚠️ HIGH UNCERTAINTY: 0.4 — uncertain about how to fill parameters] ===" in text
    assert "=== Step 2: AGENT RESPONSE (text reply) ===" in text
    assert "###STOP###" not in text  # nothing after the agent's last call
    assert text == render(
        record.model_dump()["messages"], {"step_uncertainties": {"3": 0.4, "2": 0.0}}, {"high_uncertainty_threshold": 0.15}, ir
    )


def test_consistency_records_have_their_own_batch_source(run):
    record = next(get_adapter("tau", {"consistency": "true", "tasks": "1"}).records(run))
    assert record.batch.source == "tau" and record.batch.conversation_id == f"{run.name}/1"


def test_the_earlier_name_reads_the_same_records(run):
    old = next(get_adapter("tau-retail", {"consistency": "true", "tasks": "1"}).records(run))
    new = next(get_adapter("tau", {"consistency": "true", "tasks": "1"}).records(run))
    assert old.batch == new.batch


def test_options_that_do_not_apply_are_rejected():
    with pytest.raises(ValueError, match="include_policy and include_scenario do not apply"):
        get_adapter("tau", {"consistency": "true", "include_policy": "true"})
    with pytest.raises(ValueError, match="need consistency=true"):
        get_adapter("tau", {"trial": "1"})


def test_a_run_without_captures_fails_with_the_recording_requirements(tmp_path):
    (tmp_path / "results.json").write_text(json.dumps({"simulations": [_simulation("3", captured=False)]}))
    with pytest.raises(ValueError, match="Recording requirements"):
        list(get_adapter("tau", {"consistency": "true"}).records(tmp_path))


def test_a_directory_without_results_json_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="No τ²-bench results.json"):
        list(get_adapter("tau", {"consistency": "true"}).records(tmp_path))


def test_render_rejects_records_without_annotations():
    with pytest.raises(ValueError, match="consistency=true"):
        render([{"role": "user", "content": "t"}], {})


def test_profile_validates_and_names_the_registered_renderer():
    from pathlib import Path

    from altk_evolve.llm.guidelines.trajectory_renderers import registered_trajectory_renderers
    from altk_evolve.processing.builtin import GuidelineConfig

    config = json.loads((Path(__file__).parents[1] / "profiles" / "tau_consistency.json").read_text())["processors"][0]["config"]
    assert GuidelineConfig.model_validate(config).trajectory_renderer == "tau" and "tau" in registered_trajectory_renderers()
    assert {"guidelines_model", "custom_llm_provider"}.isdisjoint(config)


def test_processor_passes_the_steps_and_the_tau_renderer(run, monkeypatch):
    from pathlib import Path

    import altk_evolve.llm.guidelines.consistency_guidelines as cg
    from altk_evolve.processing.builtin import GuidelineProcessor
    from altk_evolve.processing.models import ProcessorContext
    from altk_evolve.schema.guidelines import GuidelineGenerationResult

    seen: dict = {}

    def fake(trajectory, *, options, trajectory_ir=None, trajectory_renderer=None, **_):
        seen.update(ir=trajectory_ir, text=trajectory_renderer(trajectory["messages"], {"step_uncertainties": {3: 0.5}}))
        return [GuidelineGenerationResult(guidelines=[], task_description=trajectory_ir["task"])]

    monkeypatch.setattr(cg, "generate_consistency_guidelines", fake)
    config = json.loads((Path(__file__).parents[1] / "profiles" / "tau_consistency.json").read_text())["processors"][0]["config"]
    record = next(get_adapter("tau", {"consistency": "true", "tasks": "1"}).records(run))
    GuidelineProcessor.from_config(config).process(record.to_trajectory(), context=ProcessorContext("op"))
    assert seen["ir"]["task"] == "I want to cancel" and [s["step_number"] for s in seen["ir"]["steps"]] == [2, 3, 4, 5]
    assert "=== Step 1: AGENT RESPONSE (tool calls) [⚠️ HIGH UNCERTAINTY: 0.5] ===" in seen["text"]
