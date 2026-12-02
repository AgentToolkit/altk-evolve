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
