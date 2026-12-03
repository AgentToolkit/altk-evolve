"""EVOLVE_GUIDELINES_INCLUDE_TOOLS: the tools passed with a trajectory (as consistency gets them) are listed in the standard prompt."""

import json
from unittest.mock import Mock, patch

import pytest

from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.llm.guidelines.guidelines import (
    _MAX_TOOL_DESCRIPTION_CHARS,
    _MAX_TOOLS_CATALOG_CHARS,
    generate_guidelines,
    render_tools_catalog,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("default_trajectory_window")]

TOOLS = [
    {"type": "function", "function": {"name": "list_tables", "description": "List the tables in a schema.\nArgs: ...", "parameters": {}}},
    {"name": "run_query", "description": "Run an SQL query."},
]
MESSAGES = [
    {"role": "user", "content": "Show the largest table"},
    {"role": "assistant", "content": "I will look it up."},
]


class TestRenderToolsCatalog:
    def test_lists_name_and_first_description_line_of_both_shapes(self):
        assert render_tools_catalog(TOOLS) == "- list_tables: List the tables in a schema.\n- run_query: Run an SQL query."

    @pytest.mark.parametrize("tools", [None, [], [{"type": "function"}, {"name": ""}, "not a tool", {"function": {"name": 3}}]])
    def test_nothing_to_list_is_empty(self, tools):
        assert render_tools_catalog(tools) == ""

    def test_a_tool_without_description_is_listed_by_name(self):
        assert render_tools_catalog([{"name": "ping"}, {"name": "pong", "description": 7}]) == "- ping\n- pong"

    def test_a_repeated_name_is_listed_once(self):
        assert render_tools_catalog([{"name": "a", "description": "first"}, {"name": "a", "description": "second"}]) == "- a: first"

    def test_a_long_description_is_cut(self):
        line = render_tools_catalog([{"name": "a", "description": "x" * 1000}])
        assert line == "- a: " + "x" * _MAX_TOOL_DESCRIPTION_CHARS + "..."

    def test_a_long_catalog_says_how_many_tools_were_left_out(self):
        tools = [{"name": f"tool_{i:03}", "description": "d" * 100} for i in range(100)]
        catalog = render_tools_catalog(tools)
        lines = catalog.splitlines()

        assert len("\n".join(lines[:-1])) <= _MAX_TOOLS_CATALOG_CHARS
        assert lines[-1] == f"- ... and {100 - (len(lines) - 1)} more"
        assert lines[0].startswith("- tool_000: ")


def _reply():
    response = Mock()
    response.choices = [Mock()]
    response.choices[0].message.content = json.dumps({"guidelines": []})
    return response


@patch("altk_evolve.llm.guidelines.guidelines.completion", return_value=_reply())
@patch("altk_evolve.llm.guidelines.guidelines.supports_response_schema", return_value=True)
@patch("altk_evolve.llm.guidelines.guidelines.get_supported_openai_params", return_value=["response_format"])
class TestGenerationPrompt:
    @staticmethod
    def _prompt(mock_completion) -> str:
        return str(mock_completion.call_args.kwargs["messages"][0]["content"])

    @pytest.mark.parametrize("prompt_name", ["default", "environment-grounded"])
    def test_tools_are_listed_when_enabled(self, _params, _schema, mock_completion, prompt_name):
        options = GuidelineRuntime(guidelines_include_tools=True, guidelines_prompt=prompt_name)
        generate_guidelines(MESSAGES, options=options, tools=TOOLS)

        prompt = self._prompt(mock_completion)
        assert "# Available Tools\n" in prompt
        assert "- list_tables: List the tables in a schema.\n- run_query: Run an SQL query.\n" in prompt
        assert "may recommend a tool the agent did not use" in prompt
        assert prompt.index("# Available Tools") < prompt.index("# Agent Trajectory")

    def test_off_by_default_the_prompt_is_the_baseline(self, _params, _schema, mock_completion):
        generate_guidelines(MESSAGES, options=GuidelineRuntime(), tools=TOOLS)
        with_tools_off = self._prompt(mock_completion)
        generate_guidelines(MESSAGES, options=GuidelineRuntime())

        assert "Available Tools" not in with_tools_off
        assert self._prompt(mock_completion) == with_tools_off

    @pytest.mark.parametrize("tools", [None, [], [{"type": "function"}]])
    def test_enabled_without_tools_the_prompt_is_unchanged(self, _params, _schema, mock_completion, tools):
        generate_guidelines(MESSAGES, options=GuidelineRuntime(guidelines_include_tools=True), tools=tools)
        with_tools_arg = self._prompt(mock_completion)
        generate_guidelines(MESSAGES, options=GuidelineRuntime())

        assert "Available Tools" not in with_tools_arg
        assert self._prompt(mock_completion) == with_tools_arg

    def test_every_segment_gets_the_tools(self, _params, _schema, mock_completion, monkeypatch):
        from altk_evolve.llm.guidelines import segmentation
        from altk_evolve.schema.guidelines import SubtaskSegment

        messages = [{"role": "user", "content": "task"}] + [{"role": "assistant", "content": f"step {i}"} for i in range(6)]
        monkeypatch.setattr(
            segmentation,
            "segment_trajectory",
            lambda *_, **__: [
                SubtaskSegment(generalized_description="first", purpose="p", start_step=1, end_step=3),
                SubtaskSegment(generalized_description="second", purpose="p", start_step=4, end_step=6),
            ],
        )
        options = GuidelineRuntime(guidelines_include_tools=True, segmentation_enabled=True)
        results = generate_guidelines(messages, options=options, tools=TOOLS)

        assert [r.task_description for r in results] == ["first", "second"]
        prompts = [call.kwargs["messages"][0]["content"] for call in mock_completion.call_args_list]
        assert len(prompts) == 2
        assert all("- run_query: Run an SQL query." in prompt for prompt in prompts)


class TestProcessor:
    @staticmethod
    def _calls(monkeypatch, **config):
        from altk_evolve.processing.builtin import GuidelineConfig, GuidelineProcessor
        from altk_evolve.processing.models import ProcessorContext, Trajectory
        from altk_evolve.schema.guidelines import GuidelineGenerationResult

        calls = []

        def generate(messages, **kwargs):
            calls.append(kwargs)
            return [GuidelineGenerationResult(task_description="task", guidelines=[])]

        monkeypatch.setattr("altk_evolve.llm.guidelines.guidelines.generate_guidelines", generate)
        processor = GuidelineProcessor.from_config(GuidelineConfig(guidelines_mode="standard", **config))
        processor.process(Trajectory(messages=MESSAGES, tools=TOOLS), context=ProcessorContext("op"))
        return calls

    def test_passes_the_trajectory_tools_when_enabled(self, monkeypatch):
        (call,) = self._calls(monkeypatch, guidelines_include_tools=True)
        assert call["tools"] == TOOLS
        assert call["options"].guidelines_include_tools is True

    def test_does_not_pass_tools_when_disabled(self, monkeypatch):
        (call,) = self._calls(monkeypatch, guidelines_include_tools=False)
        assert "tools" not in call

    def test_the_setting_comes_from_the_environment(self, monkeypatch):
        from altk_evolve.config.evolve import EvolveConfig
        from altk_evolve.processing.builtin import GuidelineConfig

        monkeypatch.setenv("EVOLVE_GUIDELINES_INCLUDE_TOOLS", "true")
        config = EvolveConfig(_env_file=None)
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config", config)

        assert config.guidelines_include_tools is True
        assert GuidelineConfig().guidelines_include_tools is True
        assert GuidelineRuntime.from_settings().guidelines_include_tools is True

    def test_a_revision_stored_before_the_setting_ran_without_tools(self):
        from altk_evolve.processing.builtin import GuidelineConfig

        assert GuidelineConfig.config_additions["guidelines_include_tools"] is False


@patch("altk_evolve.llm.guidelines.guidelines.completion", return_value=_reply())
@patch("altk_evolve.llm.guidelines.guidelines.supports_response_schema", return_value=True)
@patch("altk_evolve.llm.guidelines.guidelines.get_supported_openai_params", return_value=["response_format"])
class TestSaveTrajectory:
    """MCP save_trajectory hands its tools argument to standard generation as it does to consistency."""

    @pytest.fixture(autouse=True)
    def _standard_mode_with_tools(self, monkeypatch, default_trajectory_window):
        # After default_trajectory_window, which turns the setting off.
        import altk_evolve.config.evolve
        from altk_evolve.config.guidelines import guidelines_settings

        monkeypatch.setattr(guidelines_settings, "guidelines_mode", "standard")
        monkeypatch.setattr(altk_evolve.config.evolve.evolve_config, "guidelines_include_tools", True)

    @staticmethod
    def _save(tools):
        from altk_evolve.frontend.mcp.mcp_server import save_trajectory

        with patch("altk_evolve.frontend.mcp.mcp_server.get_client"):
            save_trajectory(trajectory_data=json.dumps(MESSAGES), task_id="t", tools=tools)

    def test_passed_tools_are_listed(self, _params, _schema, mock_completion):
        self._save(json.dumps(TOOLS))
        assert "- run_query: Run an SQL query." in TestGenerationPrompt._prompt(mock_completion)

    @pytest.mark.parametrize("tools", [None, "", "[]"])
    def test_absent_or_empty_tools_are_not_used(self, _params, _schema, mock_completion, tools):
        self._save(tools)
        assert "Available Tools" not in TestGenerationPrompt._prompt(mock_completion)

    def test_off_passed_tools_are_not_used(self, _params, _schema, mock_completion, monkeypatch):
        import altk_evolve.config.evolve

        monkeypatch.setattr(altk_evolve.config.evolve.evolve_config, "guidelines_include_tools", False)
        self._save(json.dumps(TOOLS))
        assert "Available Tools" not in TestGenerationPrompt._prompt(mock_completion)
