"""Captured inference steps and named trajectory renderers in the guideline processor."""

from __future__ import annotations

import pytest

from altk_evolve.llm.guidelines import trajectory_renderers
from altk_evolve.processing.builtin import GuidelineConfig, GuidelineProcessor
from altk_evolve.processing.models import ProcessorContext, Trajectory
from altk_evolve.schema.exceptions import EvolveException
from altk_evolve.schema.guidelines import Guideline, GuidelineGenerationResult

STEPS = [
    {
        "name": "AnyAgent_content",
        "step_number": 1,
        "raw_response": "think",
        "messages": [{"role": "user", "content": "q"}],
        "llm_params": {"model": "m"},
    },
    {
        "name": "AnyAgent_tool_calls",
        "step_number": 2,
        "raw_response": [],
        "messages": [{"role": "user", "content": "q2"}],
        "llm_params": {"model": "m"},
        "tools": [{"type": "function"}],
    },
]


def _result():
    return [
        GuidelineGenerationResult(
            task_description="task", guidelines=[Guideline(content="g", rationale="r", category="strategy", trigger="t")]
        )
    ]


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(trajectory_renderers, "_REGISTRY", {})
    return trajectory_renderers


def _trajectory(**kw):
    return Trajectory(
        messages=[{"role": "user", "content": "the task"}, {"role": "assistant", "content": "a"}, {"role": "assistant", "content": "b"}],
        trace_id="trace-123456789",
        **kw,
    )


def test_accurate_passes_captured_steps_as_ir_and_leaves_trajectory_unchanged(monkeypatch):
    seen = {}

    def accurate(data, *, options, trajectory_ir=None, trajectory_renderer=None):
        seen.update(data=data, ir=trajectory_ir, renderer=trajectory_renderer)
        trajectory_ir["steps"][0]["sampling"] = {"raw_samples": ["x"]}  # analysis writes in place
        return _result()

    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines", accurate)
    processor = GuidelineProcessor.from_config(
        GuidelineConfig(guidelines_mode="consistency", consistency_method="accurate", segmentation_enabled=False)
    )
    trajectory = _trajectory(inference_steps=STEPS)
    processor.process(trajectory, context=ProcessorContext("op"))
    assert seen["ir"]["task"] == "the task"
    assert seen["ir"]["name"] == "Trajectory trace-12"
    assert [s["step_number"] for s in seen["ir"]["steps"]] == [1, 2]
    assert seen["renderer"] is None
    assert "sampling" not in trajectory.inference_steps[0]  # deep-copied


def test_accurate_without_captured_steps_calls_generator_as_before(monkeypatch):
    calls = []

    def accurate(data, *, options):  # the pre-existing signature: no new keywords sent
        calls.append(data)
        return _result()

    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines", accurate)
    processor = GuidelineProcessor.from_config(
        GuidelineConfig(guidelines_mode="consistency", consistency_method="accurate", segmentation_enabled=False)
    )
    processor.process(_trajectory(), context=ProcessorContext("op"))
    assert len(calls) == 1 and calls[0]["inference_steps"] is None


@pytest.mark.parametrize("method", ["fast", "accurate"])
def test_named_renderer_is_built_per_trajectory_with_the_ir(method, registry, monkeypatch):
    built = []

    def factory(trajectory, ir):
        built.append((trajectory["trace_id"], ir))
        return lambda messages, consistency_data, step_range=None, config=None: "RENDERED"

    registry.register_trajectory_renderer("test-renderer", factory)
    seen = {}

    def generator(data, *, options, trajectory_ir=None, trajectory_renderer=None):
        seen["ir"], seen["text"] = trajectory_ir, trajectory_renderer([], {})
        return _result()

    target = "generate_consistency_guidelines_fast" if method == "fast" else "generate_consistency_guidelines"
    monkeypatch.setattr(f"altk_evolve.llm.guidelines.consistency_guidelines.{target}", generator)
    processor = GuidelineProcessor.from_config(
        GuidelineConfig(
            guidelines_mode="consistency", consistency_method=method, segmentation_enabled=False, trajectory_renderer="test-renderer"
        )
    )
    processor.process(_trajectory(inference_steps=STEPS), context=ProcessorContext("op"))
    assert seen["text"] == "RENDERED"
    assert built[0][0] == "trace-123456789"
    if method == "accurate":
        assert built[0][1] is seen["ir"]  # the renderer sees the IR that analysis fills in
    else:
        assert built[0][1] is None and seen["ir"] is None


def test_unknown_renderer_fails_at_processing_with_available_names(registry, monkeypatch):
    monkeypatch.setattr(trajectory_renderers, "entry_points", lambda group: [])
    registry.register_trajectory_renderer("known", lambda t, ir: lambda *a, **k: "")
    monkeypatch.setattr("altk_evolve.llm.guidelines.consistency_guidelines.generate_consistency_guidelines", lambda data, **kw: _result())
    processor = GuidelineProcessor.from_config(
        GuidelineConfig(
            guidelines_mode="consistency", consistency_method="accurate", segmentation_enabled=False, trajectory_renderer="missing"
        )
    )
    with pytest.raises(EvolveException, match=r"Unknown trajectory renderer 'missing' \(available: known\)"):
        processor.process(_trajectory(), context=ProcessorContext("op"))


def test_register_rejects_a_different_factory_under_a_taken_name(registry):
    def first(t, ir):
        return lambda *a, **k: ""

    registry.register_trajectory_renderer("r", first)
    registry.register_trajectory_renderer("r", first)  # same factory: no-op
    with pytest.raises(EvolveException, match="already registered"):
        registry.register_trajectory_renderer("r", lambda t, ir: lambda *a, **k: "")


def test_task_message_may_carry_its_own_task_description(monkeypatch):
    from altk_evolve.processing.builtin import _inference_ir

    messages = [
        {"role": "user", "content": "few-shot setup", "evolve_context": True},
        {"role": "user", "content": "Lead-in. My name is X. Task: do it.", "evolve_task_description": "do it."},
        {"role": "assistant", "content": "a"},
    ]
    t = Trajectory(messages=messages, trace_id="t", inference_steps=STEPS[:1])
    assert _inference_ir(t)["task"] == "do it."
    messages[1].pop("evolve_task_description")
    assert _inference_ir(Trajectory(messages=messages, trace_id="t", inference_steps=STEPS[:1]))["task"].startswith("Lead-in.")


def test_renderer_name_is_a_config_addition_defaulting_to_none():
    assert GuidelineConfig.config_additions["trajectory_renderer"] is None
    assert GuidelineConfig().trajectory_renderer is None


def test_debug_file_names_use_the_whole_trace_id():
    from altk_evolve.llm.guidelines.consistency_guidelines import _debug_id

    # Ids sharing their first characters (task variants) must not share debug files.
    assert _debug_id("07b42fd_1") == "07b42fd_1"
    assert _debug_id("07b42fd_1") != _debug_id("07b42fd_2")
    # An id that has to change keeps a digest of the original, so sanitising cannot merge two.
    assert _debug_id("run 1") != _debug_id("run_1")
    assert _debug_id("run 1").startswith("run_1-")
    assert _debug_id("x" * 500) != _debug_id("x" * 501)
    assert len(_debug_id("x" * 500)) == 120
    assert _debug_id("") == "unknown"
    # "." never appears, so a segment suffix (".seg1") cannot be mistaken for part of an id.
    assert "." not in _debug_id("task.1")
    assert _debug_id("07b42fd_1") + ".seg1" != _debug_id("07b42fd_1_seg1")


def test_task_may_come_from_the_supporting_history(monkeypatch):
    from altk_evolve.processing.builtin import _inference_ir

    t = Trajectory(
        context_messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "the task"}],
        messages=[{"role": "assistant", "content": "a"}],
        trace_id="t",
        inference_steps=STEPS[:1],
    )
    assert _inference_ir(t)["task"] == "the task"


def test_task_override_is_read_whatever_the_content_form():
    from altk_evolve.processing.builtin import _inference_ir

    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Lead-in. Solve it"}], "evolve_task_description": "Solve it"},
        {"role": "assistant", "content": "a"},
    ]
    assert _inference_ir(Trajectory(messages=messages, trace_id="t", inference_steps=STEPS[:1]))["task"] == "Solve it"


@pytest.mark.parametrize("with_renderer", [False, True])
def test_default_rendering_window_does_not_gate_a_named_renderer(with_renderer):
    from unittest.mock import MagicMock, patch

    from altk_evolve.config.guideline_runtime import GuidelineRuntime
    from altk_evolve.llm.guidelines.consistency_guidelines import MAX_RENDERED_STEPS, _generate_guideline_result

    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = '{"guidelines": []}'
    beyond = MAX_RENDERED_STEPS + 1
    with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as llm:
        _generate_guideline_result(
            options=GuidelineRuntime.from_settings(),
            messages=[{"role": "assistant", "content": f"step {i}"} for i in range(beyond)],
            consistency_data={"step_uncertainties": {beyond: 0.5}},
            task_description="t",
            step_range=None,
            constrained_decoding_supported=False,
            debug_suffix="",
            config={"skip_on_no_uncertainty": True},
            trajectory_renderer=(lambda *a, **k: "all steps") if with_renderer else None,
        )
    # The only uncertain step lies beyond the default rendering's window: the default
    # rendering skips the trajectory, a renderer that may show the step does not.
    assert llm.called is with_renderer


def test_debug_ids_never_raise_and_artifact_kinds_stay_apart():
    from altk_evolve.llm.guidelines.consistency_guidelines import _debug_id

    # An unpaired surrogate cannot stop generation through its debug file name.
    assert _debug_id("run\ud800").startswith("run_-")
    # The analysed IR ("trajectory_ir.<id>_cns") can no longer equal an input trajectory's
    # name ("trajectory_<id>") for an id that begins "ir_".
    assert f"trajectory_ir.{_debug_id('task_1234')}_cns.json" != f"trajectory_{_debug_id('ir_task_1234_cns')}.json"


def test_task_is_the_first_user_message_even_as_text_blocks():
    from altk_evolve.processing.builtin import _inference_ir

    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Solve A"}, {"type": "image_url", "image_url": {"url": "x"}}]},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "Thanks"},
    ]
    assert _inference_ir(Trajectory(messages=messages, trace_id="t", inference_steps=STEPS[:1]))["task"] == "Solve A"
