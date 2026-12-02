"""User messages after the task, and tool results, rendered as trajectory steps behind two flags.

Off (the default), the trajectory renders as it always has: the task and the agent's own steps.
"""

import pytest

from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.llm.guidelines.guidelines import parse_openai_agents_trajectory

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("default_trajectory_window")]

CHAT = [
    {"role": "user", "content": "Collect statistics on SALES.ORDERS."},
    {"role": "assistant", "content": "Run: RUNSTATS ON TABLE SALES.ORDERS."},
    {"role": "user", "content": "I asked you to do it. Do it."},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "run_sql", "arguments": '{"sql": "RUNSTATS ON TABLE SALES.ORDERS"}'}},
            {"id": "c2", "type": "function", "function": {"name": "get_stats_time", "arguments": '{"table": "SALES.ORDERS"}'}},
        ],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "DB20000I The RUNSTATS command completed successfully."},
    {"role": "tool", "tool_call_id": "c2", "content": [{"type": "text", "text": "STATS_TIME=2026-12-01"}]},
    {"role": "assistant", "content": "Statistics are collected."},
]


def _parse(messages=CHAT, **flags):
    return parse_openai_agents_trajectory(messages, options=GuidelineRuntime(**flags))


def test_off_by_default_renders_only_the_agents_steps():
    result = _parse()
    assert result["task_instruction"] == "Collect statistics on SALES.ORDERS."
    assert "I asked you to do it" not in result["trajectory_summary"]
    assert "DB20000I" not in result["trajectory_summary"]
    assert result["num_steps"] == 4
    assert GuidelineRuntime().trajectory_include_user_messages is False
    assert GuidelineRuntime().trajectory_include_tool_results is False


def test_later_user_messages_become_user_steps():
    result = _parse(trajectory_include_user_messages=True)
    assert result["steps_list"][1] == "**Step 2 - User:**\nI asked you to do it. Do it."
    # The task is not repeated as a step.
    assert "**Step 1 - User:**" not in result["trajectory_summary"]
    assert result["num_steps"] == 5


def test_tool_results_become_observations_named_after_their_call():
    steps = _parse(trajectory_include_tool_results=True)["steps_list"]
    assert steps[3] == "**Step 4 - Observation (run_sql):**\nDB20000I The RUNSTATS command completed successfully."
    # List content is joined text; the name comes from the call the result answers.
    assert steps[4] == "**Step 5 - Observation (get_stats_time):**\nSTATS_TIME=2026-12-01"


def test_both_flags_render_the_conversation_in_order():
    steps = _parse(trajectory_include_user_messages=True, trajectory_include_tool_results=True)["steps_list"]
    kinds = [step.split(" - ", 1)[1].split(":", 1)[0] for step in steps]
    assert kinds == ["Reasoning", "User", "Action", "Action", "Observation (run_sql)", "Observation (get_stats_time)", "Reasoning"]
    assert [step.split(" - ", 1)[0] for step in steps] == [f"**Step {i}" for i in range(1, 8)]


def test_an_unmatched_or_empty_tool_result_is_still_shown():
    messages = [{"role": "user", "content": "task"}, {"role": "tool", "tool_call_id": "nope", "content": ""}]
    assert _parse(messages, trajectory_include_tool_results=True)["steps_list"] == ["**Step 1 - Observation (tool):**\n(no output)"]


def test_an_empty_user_message_adds_no_step():
    messages = [{"role": "user", "content": "task"}, {"role": "user", "content": "  "}]
    assert _parse(messages, trajectory_include_user_messages=True)["steps_list"] == []


def test_a_truncated_observation_says_how_much_is_missing():
    messages = [{"role": "user", "content": "task"}, {"role": "tool", "content": "x" * 30}]
    [step] = _parse(messages, trajectory_include_tool_results=True, trajectory_max_step_chars=10)["steps_list"]
    assert step.endswith("x" * 10 + "\n[... 20 more characters omitted]")


def test_new_steps_count_toward_the_step_budget():
    result = _parse(trajectory_include_user_messages=True, trajectory_include_tool_results=True, trajectory_max_steps=3)
    assert len(result["steps_list"]) == 3
    assert result["steps_omitted"] == 4


def test_the_flags_come_from_the_environment(monkeypatch):
    from altk_evolve.config.evolve import EvolveConfig

    monkeypatch.setenv("EVOLVE_TRAJECTORY_INCLUDE_USER_MESSAGES", "true")
    monkeypatch.setenv("EVOLVE_TRAJECTORY_INCLUDE_TOOL_RESULTS", "true")
    config = EvolveConfig(_env_file=None)
    assert (config.trajectory_include_user_messages, config.trajectory_include_tool_results) == (True, True)


def test_a_profile_stored_before_the_flags_resolves_with_them_off(monkeypatch):
    from altk_evolve.config.evolve import evolve_config
    from altk_evolve.processing import ProcessingManager, ProcessorRegistry
    from altk_evolve.processing.builtin import GuidelineProcessor

    registry = ProcessorRegistry()
    registry.register(GuidelineProcessor)
    manager = ProcessingManager(registry=registry)
    legacy = manager.validate({"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {}}]}).manifest()
    keys = ("trajectory_include_user_messages", "trajectory_include_tool_results")
    for key in keys:
        del legacy["processors"][0]["config"][key]
    manager.repository.put("legacy_render", legacy, expected_revision=0)

    for key in keys:
        monkeypatch.setattr(evolve_config, key, True)
    config = manager.resolve("legacy_render", revision=1).manifest()["processors"][0]["config"]
    assert [config[key] for key in keys] == [False, False]
    # A profile published now captures the environment.
    current = manager.validate({"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {}}]}).manifest()
    assert [current["processors"][0]["config"][key] for key in keys] == [True, True]


# --- Segmentation sees the same steps as generation ---

CONTEXT = [{"role": "user", "content": "Earlier: keep statistics current on SALES tables."}]


def _segmentation_prompt(messages, options, **kwargs):
    from unittest.mock import MagicMock, patch

    from altk_evolve.llm.guidelines.segmentation import segment_trajectory

    response = MagicMock()
    response.choices[0].message.content = '{"subtasks": []}'
    with (
        patch("altk_evolve.llm.guidelines.segmentation.completion", return_value=response) as completion,
        patch("altk_evolve.llm.guidelines.segmentation.get_supported_openai_params", return_value=[]),
        patch("altk_evolve.llm.guidelines.segmentation.supports_response_schema", return_value=False),
    ):
        segment_trajectory(messages, options=options, **kwargs)
    return completion.call_args.kwargs["messages"][-1]["content"]


def test_segmentation_renders_the_steps_generation_renders_when_context_supplies_the_task():
    """With context_messages supplying the task, the first user message in ``messages`` is a
    User step. A segmenter that parsed without the context took it as the task instead, so its
    positions were one behind the steps_list the subtask ranges slice."""
    options = GuidelineRuntime(trajectory_include_user_messages=True)
    generated = parse_openai_agents_trajectory(CHAT, context_messages=CONTEXT, options=options)
    assert generated["steps_list"][0] == "**Step 1 - User:**\nCollect statistics on SALES.ORDERS."

    prompt = _segmentation_prompt(CHAT, options, context_messages=CONTEXT)
    assert generated["trajectory_summary"] in prompt
    # Without context the two parses are the same as before.
    assert _parse(trajectory_include_user_messages=True)["trajectory_summary"] in _segmentation_prompt(CHAT, options)


@pytest.mark.parametrize("module_path", ["altk_evolve.llm.guidelines.guidelines", "altk_evolve.llm.guidelines.consistency_guidelines"])
def test_standard_and_fast_paths_forward_context_messages_to_the_segmenter(module_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    import importlib

    module = importlib.import_module(module_path)
    messages = [{"role": "user", "content": "task"}] + [{"role": "assistant", "content": f"step {i}"} for i in range(6)]
    options = GuidelineRuntime(segmentation_enabled=True, trajectory_include_user_messages=True)
    response = MagicMock()
    response.choices[0].message.content = '{"guidelines": []}'
    with (
        patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=[]) as segment,
        patch.object(module, "completion", return_value=response),
        patch.object(module, "get_supported_openai_params", return_value=[]),
        patch.object(module, "supports_response_schema", return_value=False),
    ):
        if module_path.endswith(".guidelines"):
            module.generate_guidelines(messages, options=options, context_messages=CONTEXT)
        else:
            module.generate_consistency_guidelines_fast({"messages": messages, "context_messages": CONTEXT}, options=options)
    assert segment.call_args.kwargs["context_messages"] == CONTEXT


# --- Accurate path: segment positions must be assistant positions ---

# Assistant steps interleaved with tool results. Every assistant message is a non-empty string,
# so the shape alone passes the accurate path's alignment gate.
INTERLEAVED = [{"role": "user", "content": "Tidy the SALES tables."}]
for _i in range(1, 7):
    INTERLEAVED += [
        {"role": "assistant", "content": f"Action A{_i}"},
        {"role": "tool", "tool_call_id": f"c{_i}", "content": f"Result O{_i}"},
    ]


def test_accurate_gate_declines_when_tool_results_or_user_messages_shift_positions():
    from altk_evolve.llm.guidelines.consistency_guidelines import _can_segment_trajectory

    assert _can_segment_trajectory(INTERLEAVED, options=GuidelineRuntime()) is True
    assert _can_segment_trajectory(INTERLEAVED, options=GuidelineRuntime(trajectory_include_tool_results=True)) is False
    with_user = INTERLEAVED + [{"role": "user", "content": "Thanks, now also SALES.ITEMS."}, {"role": "assistant", "content": "A7"}]
    assert _can_segment_trajectory(with_user, options=GuidelineRuntime(trajectory_include_user_messages=True)) is False


def test_accurate_gate_keeps_segmenting_when_the_flags_add_no_step():
    from altk_evolve.llm.guidelines.consistency_guidelines import _can_segment_trajectory

    actions_only = [m for m in INTERLEAVED if m["role"] != "tool"]
    options = GuidelineRuntime(trajectory_include_tool_results=True, trajectory_include_user_messages=True)
    assert _can_segment_trajectory(actions_only, options=options) is True
    # Added steps past a head-only window shift nothing the segmenter can reach.
    tail_result = actions_only + [{"role": "tool", "tool_call_id": "c9", "content": "late"}]
    assert (
        _can_segment_trajectory(tail_result, options=GuidelineRuntime(trajectory_max_steps=6, trajectory_include_tool_results=True)) is True
    )


@pytest.mark.parametrize("include_tool_results", [False, True])
def test_accurate_path_renders_the_action_a_segment_names(include_tool_results):
    """A segment's 2-2 is O1 to a segmenter that renders tool results, but A2 to the accurate
    renderer, which numbers assistant messages only. With tool results included the accurate
    path must not segment; without them, segment 2-2 must render A2."""
    from unittest.mock import MagicMock, patch

    from altk_evolve.llm.guidelines import consistency_guidelines as module
    from altk_evolve.schema.guidelines import SubtaskSegment

    options = GuidelineRuntime(segmentation_enabled=True, trajectory_include_tool_results=include_tool_results, analysis_config={})
    subtasks = [
        SubtaskSegment(generalized_description="first", start_step=1, end_step=1, purpose="p"),
        SubtaskSegment(generalized_description="second", start_step=2, end_step=2, purpose="p"),
    ]
    with (
        patch.object(
            module, "resample_trajectory", side_effect=lambda *a, **k: module.transform_trajectory_to_IR({"messages": INTERLEAVED})
        ),
        patch.object(
            module,
            "analyze_consistency",
            side_effect=lambda **kw: ({"steps": [], "aggregate_trajectory_uncertainty": 0.5}, kw["trajectory"]),
        ),
        patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=subtasks) as segment,
        patch.object(module, "_generate_guideline_result", return_value=MagicMock(guidelines=[])) as generate,
    ):
        module.generate_consistency_guidelines({"trace_id": "t", "messages": INTERLEAVED}, options=options)

    ranges = [c.kwargs["step_range"] for c in generate.call_args_list]
    if include_tool_results:
        segment.assert_not_called()
        assert ranges == [None]
    else:
        assert ranges == [(1, 1), (2, 2)]
        rendered = module.format_trajectory_data(INTERLEAVED, {"step_uncertainties": {}}, step_range=(2, 2))
        assert "Action A2" in rendered and "Result O1" not in rendered
