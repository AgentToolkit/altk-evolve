"""appworld consistency=true: records from captured lm_calls.jsonl, few-shot example kept as marked context."""

from __future__ import annotations

import json

import pytest

from experiments.guideline_pipeline.adapters import get_adapter
from experiments.guideline_pipeline.adapters.appworld_consistency import render

PROMPT = [
    {"role": "user", "content": "I am your supervisor ... example task: count playlists"},
    {"role": "assistant", "content": "demo step 1\n```python\nprint(1)\n```"},
    {"role": "user", "content": "Output:\n```\n1\n```"},
    {"role": "assistant", "content": "demo step 2\n```python\napis.supervisor.complete_task()\n```"},
    {"role": "user", "content": "Output:\nMarked the active task complete."},
    {"role": "user", "content": "**Key instructions**: act on your own"},
    {
        "role": "user",
        "content": "Using these APIs, now generate code to solve the actual task:\n\nMy name is: Ann. Task: Like a song.",
        "cache_control": {"type": "ephemeral"},
    },
]
CONSISTENCY = {"consistency": "true"}
COPIED: dict[str, object] = {"refusal": None, "annotations": [], "audio": None, "function_call": None, "tool_calls": None}


def _call(messages, response):
    return {"input": {"model": "Azure/gpt-4.1", "messages": messages}, "output": {"choices": [{"message": {"content": response}}]}}


def _task(tmp_path, responses, success=True, task="abc1234_1"):
    run = tmp_path / "run1"
    logs = run / "tasks" / task / "logs"
    logs.mkdir(parents=True)
    calls, history = [], [dict(m) for m in PROMPT]
    for k, response in enumerate(responses):
        calls.append(_call([dict(m) for m in history], response))
        history[-1].pop("cache_control", None)
        history += [
            {"role": "assistant", "content": response + "\n", **COPIED},
            {"role": "user", "content": f"Output:\n```\nresult {k}\n```", "cache_control": {"type": "ephemeral"}},
        ]
    (logs / "lm_calls.jsonl").write_text("\n".join(json.dumps(c) for c in calls) + "\n")
    (run / "evaluations").mkdir()
    entry = {"success": success, "difficulty": 2, "passes": [], "failures": [] if success else [{"requirement": "assert x", "trace": "t"}]}
    (run / "evaluations" / "train.json").write_text(json.dumps({"aggregate": {}, "individual": {task: entry}}))
    return run


def test_record_keeps_prompt_as_marked_context_and_scores_only_agent_calls(tmp_path):
    run = _task(
        tmp_path, ["step A\n```python\na()\n```", "step B\n```python\nb()\n```", "done\n```python\napis.supervisor.complete_task()\n```"]
    )
    (record,) = get_adapter("appworld", CONSISTENCY).records(run)
    kinds = [m["evolve_kind"] for m in record.messages]
    assert kinds == [
        "setup",
        "demo",
        "demo",
        "demo",
        "demo",
        "instructions",
        "task",
        "agent",
        "observation",
        "agent",
        "observation",
        "agent",
    ]
    assert [m.get("evolve_context", False) for m in record.messages][:7] == [True] * 6 + [False]
    assert all(not ({"cache_control"} | set(COPIED)) & set(m) for m in record.messages)
    assert record.messages[-1]["content"].startswith("done")
    assert [s["step_number"] for s in record.inference_steps] == [3, 4, 5]  # after the 2 example turns
    assert record.inference_steps[0]["raw_response"] == "step A\n```python\na()\n```"  # raw, not the history copy
    assert record.inference_steps[1]["messages"][-1]["content"].startswith("Output:")  # captured input as sent
    assert record.metadata["instruction"] == "Like a song." and record.metadata["lm_calls"] == 3
    task = next(m for m in record.messages if m["evolve_kind"] == "task")
    assert task["evolve_task_description"] == "Like a song." and task["content"].startswith("Using these APIs")
    assert record.outcome.success is True


def test_empty_response_is_not_a_step(tmp_path):
    run = _task(tmp_path, ["step A\n```python\na()\n```", ""], success=False)
    (record,) = get_adapter("appworld", CONSISTENCY).records(run)
    assert [s["step_number"] for s in record.inference_steps] == [3]
    assert record.outcome.success is False


def test_non_accumulating_calls_are_skipped(tmp_path, caplog):
    run = _task(tmp_path, ["a", "b"])
    path = run / "tasks" / "abc1234_1" / "logs" / "lm_calls.jsonl"
    calls = [json.loads(line) for line in path.read_text().splitlines()]
    calls[1]["input"]["messages"][3]["content"] = "edited"
    path.write_text("\n".join(json.dumps(c) for c in calls) + "\n")
    assert list(get_adapter("appworld", CONSISTENCY).records(run)) == []
    assert "does not extend" in caplog.text


def test_processor_task_description_is_the_instruction_alone(tmp_path):
    from altk_evolve.processing.builtin import _inference_ir

    run = _task(tmp_path, ["a\n```python\na()\n```"])
    (record,) = get_adapter("appworld", CONSISTENCY).records(run)
    assert _inference_ir(record.to_trajectory())["task"] == "Like a song."


def test_samples_from_reads_a_flat_debug_dir(tmp_path):
    run = _task(tmp_path, ["a\n```python\na()\n```", "b\n```python\nb()\n```"])
    (first,) = get_adapter("appworld", CONSISTENCY).records(run)
    cache = tmp_path / "debug"
    cache.mkdir()
    steps = [dict(s, sampling={"raw_samples": [s["step_number"]]}) for s in first.inference_steps]
    (cache / "trajectory_ir.abc1234_1_cns.json").write_text(json.dumps({"steps": steps}))
    (record,) = get_adapter("appworld", {"consistency": "true", "samples_from": str(cache)}).records(run)
    assert [s["sampling"]["raw_samples"] for s in record.inference_steps] == [[3], [4]]
    assert record.metadata["reused_samples"] == 2


def test_renderer_labels_the_example_and_numbers_the_agents_steps(tmp_path):
    run = _task(tmp_path, ["a\n```python\na()\n```", "b\n```python\nb()\n```"])
    (record,) = get_adapter("appworld", CONSISTENCY).records(run)
    text = render(record.model_dump()["messages"], {"step_uncertainties": {"4": 0.4}}, {"high_uncertainty_threshold": 0.15})
    assert "=== FEW-SHOT EXAMPLE" in text and "[example AGENT]" in text
    assert "=== Step 1: AGENT RESPONSE ===" in text
    assert "=== Step 2: AGENT RESPONSE [⚠️ HIGH UNCERTAINTY: 0.4] ===" in text
    assert text.index("=== TASK ===") < text.index("=== Step 1")


def test_options(tmp_path):
    adapter = get_adapter("appworld", {"consistency": "true", "resample_model": "m2", "splits": "train"})
    assert adapter.resample_model == "m2" and adapter.splits == {"train"}
    with pytest.raises(ValueError):
        get_adapter("appworld", {"consistency": "true", "nope": "1"})


@pytest.mark.parametrize("layout", ["flat_old_name", "nested"])
def test_samples_from_reads_older_and_nested_debug_dirs(tmp_path, layout):
    run = _task(tmp_path, ["a\n```python\na()\n```"])
    (first,) = get_adapter("appworld", CONSISTENCY).records(run)
    cache = tmp_path / "debug"
    target = cache / ("." if layout == "flat_old_name" else "abc1234_1")
    target.mkdir(parents=True)
    steps = [dict(s, sampling={"raw_samples": ["cached"]}) for s in first.inference_steps]
    (target / "trajectory_ir_abc1234_1_cns.json").write_text(json.dumps({"steps": steps}))
    (record,) = get_adapter("appworld", {"consistency": "true", "samples_from": str(cache)}).records(run)
    assert record.metadata["reused_samples"] == 1


def test_consistency_only_options_need_consistency(tmp_path):
    with pytest.raises(ValueError, match="need consistency=true"):
        get_adapter("appworld", {"resample_model": "m"})
    with pytest.raises(ValueError, match="samples_from must be a directory"):
        get_adapter("appworld", {"consistency": "true", "samples_from": str(tmp_path / "missing")})


def test_without_consistency_the_task_is_read_from_environment_io(tmp_path):
    run = _task(tmp_path, ["a\n```python\na()\n```"])
    # The fixture writes only lm_calls.jsonl, so the standard reader finds nothing to mine.
    assert list(get_adapter("appworld").records(run)) == []
    assert len(list(get_adapter("appworld", CONSISTENCY).records(run))) == 1


def test_render_rejects_records_without_annotations():
    with pytest.raises(ValueError, match="consistency=true"):
        render([{"role": "user", "content": "t"}, {"role": "assistant", "content": "a"}], {})


def test_profile_validates_and_names_the_registered_renderer():
    from pathlib import Path

    from altk_evolve.llm.guidelines.trajectory_renderers import registered_trajectory_renderers
    from altk_evolve.processing.builtin import GuidelineConfig

    config = json.loads((Path(__file__).parents[1] / "profiles" / "appworld_consistency.json").read_text())["processors"][0]["config"]
    validated = GuidelineConfig.model_validate(config)
    assert validated.trajectory_renderer == "appworld" and "appworld" in registered_trajectory_renderers()
    assert {"guidelines_model", "custom_llm_provider"}.isdisjoint(config)


def test_processor_passes_the_steps_and_the_appworld_renderer(tmp_path, monkeypatch):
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
    config = json.loads((Path(__file__).parents[1] / "profiles" / "appworld_consistency.json").read_text())["processors"][0]["config"]
    (record,) = get_adapter("appworld", CONSISTENCY).records(_task(tmp_path, ["a\n```python\na()\n```"]))
    GuidelineProcessor.from_config(config).process(record.to_trajectory(), context=ProcessorContext("op"))
    assert seen["ir"]["task"] == "Like a song." and [s["step_number"] for s in seen["ir"]["steps"]] == [3]
    assert "=== Step 1: AGENT RESPONSE [⚠️ HIGH UNCERTAINTY: 0.5] ===" in seen["text"]
