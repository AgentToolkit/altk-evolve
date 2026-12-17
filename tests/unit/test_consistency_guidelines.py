"""Tests for trajectory-to-IR transformation in consistency_guidelines.py."""

from altk_evolve.config.guideline_runtime import GuidelineRuntime

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from altk_evolve.llm.guidelines.consistency_guidelines import (
    _can_segment_trajectory,
    _classify_step_response,
    _drop_non_input_message_keys,
    _is_well_formed_tool_calls,
    _strip_orphaned_tool_messages,
    format_trajectory_data,
    parse_consistency_score_card,
    transform_trajectory_to_IR,
)

from altk_evolve.schema.guidelines import GuidelineGenerationResult

# The window is pinned because subtask ranges are positions in the rendered steps.
pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("default_trajectory_window")]

# Sentinel for "omit the key entirely", distinct from any value the key could hold.
_UNSET = object()


SAMPLE_TOOLS = [{"type": "function", "function": {"name": "add", "parameters": {}}}]


class TestIsWellFormedToolCalls:
    def test_well_formed_list(self):
        assert _is_well_formed_tool_calls([{"id": "1", "type": "function", "function": {"name": "add", "arguments": "{}"}}]) is True

    def test_empty_list_is_not_well_formed(self):
        assert _is_well_formed_tool_calls([]) is False

    def test_missing_function_name_is_not_well_formed(self):
        assert _is_well_formed_tool_calls([{"id": "1", "function": {}}]) is False

    def test_non_list_is_not_well_formed(self):
        assert _is_well_formed_tool_calls("not a list") is False
        assert _is_well_formed_tool_calls(None) is False


class TestClassifyStepResponse:
    def test_plain_content(self):
        response_type, raw = _classify_step_response({"role": "assistant", "content": "Hello there"})
        assert response_type == "content"
        assert raw == "Hello there"

    def test_well_formed_tool_calls(self):
        msg = {
            "role": "assistant",
            "tool_calls": [{"id": "1", "type": "function", "function": {"name": "add", "arguments": "{}"}}],
        }
        response_type, raw = _classify_step_response(msg)
        assert response_type == "tool_calls"
        assert "add" in raw

    def test_malformed_tool_calls_is_other(self):
        msg = {"role": "assistant", "tool_calls": [{"id": "1"}]}
        response_type, _ = _classify_step_response(msg)
        assert response_type == "other"

    def test_empty_content_and_no_tool_calls_is_other(self):
        response_type, _ = _classify_step_response({"role": "assistant", "content": None})
        assert response_type == "other"

    def test_blank_content_is_other(self):
        response_type, _ = _classify_step_response({"role": "assistant", "content": "   "})
        assert response_type == "other"


class TestTransformTrajectoryToIR:
    def test_openai_agent_naming_when_tools_present(self):
        """Trajectories with a real tools schema (native protocol, e.g. openai_agents) get
        the OpenAIAgent prefix."""
        trajectory = {
            "trace_id": "trace_abc12345",
            "model": "gpt-4o",
            "tools": SAMPLE_TOOLS,
            "messages": [
                {"role": "user", "content": "What is 2+3?"},
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "1", "type": "function", "function": {"name": "add", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "1", "content": "5"},
                {"role": "assistant", "content": "The answer is 5."},
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        step_names = [s["name"] for s in ir["steps"]]
        assert step_names == ["OpenAIAgent_tool_calls", "OpenAIAgent_content"]

    def test_any_agent_naming_when_tools_absent(self):
        """Trajectories without a real tools schema get the AnyAgent prefix for content steps.
        AnyAgent_tool_calls steps are skipped because we lack the tools schema needed to
        instruct the model to call tools — resampling without it would produce bogus results."""
        trajectory = {
            "trace_id": "trace_def67890",
            "model": "gpt-4o",
            "tools": None,
            "messages": [
                {"role": "user", "content": "What is 2+3?"},
                {"role": "assistant", "content": "result = add(2, 3)\nfinal_answer(result)"},
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "1", "type": "function", "function": {"name": "add", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "1", "content": "5"},
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        step_names = [s["name"] for s in ir["steps"]]
        # AnyAgent_tool_calls is skipped — no tools schema means we can't faithfully resample
        assert step_names == ["AnyAgent_content"]
        # Positional numbering: content step is position 1, skipped tool_calls step
        # consumes position 2 — so the scorable step retains step_number=1.
        assert ir["steps"][0]["step_number"] == 1

    def test_skipped_step_advances_step_number(self):
        """A skipped step (AnyAgent_tool_calls) consumes its positional slot so that
        the scorable step that follows gets the correct positional step_number.
        This keeps IR step_numbers aligned with format_trajectory_data's positional
        counting, preventing uncertainty markers from landing on the wrong step."""
        trajectory = {
            "trace_id": "trace_skip_test",
            "model": "gpt-4o",
            "tools": None,
            "messages": [
                {"role": "user", "content": "Pay rent"},
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "1", "type": "function", "function": {"name": "transfer", "arguments": "{}"}}],
                },  # skipped (AnyAgent_tool_calls) — consumes position 1
                {"role": "assistant", "content": "Rent has been paid successfully."},  # position 2
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        assert [s["name"] for s in ir["steps"]] == ["AnyAgent_content"]
        # The reasoning step follows the skipped tool_calls step, so it must be
        # step_number=2, not 1 — matching format_trajectory_data's positional count.
        assert ir["steps"][0]["step_number"] == 2

    def test_other_and_unscorable_steps_are_skipped(self):
        """Steps classified as 'other' (malformed/degenerate) are excluded from the IR —
        they cannot be meaningfully resampled, so creating a step for them would only
        incur LLM cost and then be silently dropped by the scorer."""
        trajectory = {
            "trace_id": "trace_xyz11111",
            "model": "gpt-4o",
            "tools": None,
            "messages": [
                {"role": "user", "content": "Do something"},
                {"role": "assistant", "content": None},  # degenerate → "other"
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        assert ir["steps"] == []

    def test_tool_calls_step_carries_tools_schema(self):
        trajectory = {
            "trace_id": "trace_qqq99999",
            "model": "gpt-4o",
            "tools": SAMPLE_TOOLS,
            "messages": [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "1", "type": "function", "function": {"name": "add", "arguments": "{}"}}],
                },
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        assert ir["steps"][0]["tools"] == SAMPLE_TOOLS

    def test_content_step_also_carries_tools_schema_for_openai_agent(self):
        """Content steps from a tool-equipped agent must also receive the tools schema.

        Without it the model can infer tool names from message history and generate a
        tool call with no schema to validate against, causing providers such as Groq to
        return tool_use_failed (400).
        """
        trajectory = {
            "trace_id": "trace_content_tools",
            "model": "gpt-4o",
            "tools": SAMPLE_TOOLS,
            "messages": [
                {"role": "user", "content": "What is 2+3?"},
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "1", "type": "function", "function": {"name": "add", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "1", "content": "5"},
                {"role": "assistant", "content": "The answer is 5."},
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        tool_calls_step, content_step = ir["steps"]
        assert tool_calls_step["raw_response_type"] == "tool_calls"
        assert content_step["raw_response_type"] == "content"
        assert content_step["tools"] == SAMPLE_TOOLS, "content step must carry tools too"

    def test_content_step_does_not_carry_tools_for_any_agent(self):
        """AnyAgent trajectories have no tools schema; content steps must not get a tools key."""
        trajectory = {
            "trace_id": "trace_any_agent_no_tools",
            "model": "gpt-4o",
            "tools": None,
            "messages": [
                {"role": "user", "content": "What is 2+3?"},
                {"role": "assistant", "content": "The answer is 5."},
            ],
        }

        ir = transform_trajectory_to_IR(trajectory)

        assert "tools" not in ir["steps"][0]


class TestStripOrphanedToolMessages:
    def test_keeps_tool_message_preceded_by_tool_calls(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "add"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "5"},
        ]
        result = _strip_orphaned_tool_messages(messages)
        assert len(result) == 3

    def test_strips_tool_message_with_no_preceding_tool_calls(self):
        """gen_ai format: intermediate assistant message has text only, no tool_calls —
        the following tool message must be removed or the LLM API returns a 400."""
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "thinking..."},
            {"role": "tool", "tool_call_id": "1", "content": "5"},
        ]
        result = _strip_orphaned_tool_messages(messages)
        assert result == [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "thinking..."},
        ]

    def test_keeps_non_tool_messages_unchanged(self):
        messages = [
            {"role": "system", "content": "You are a helper."},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        assert _strip_orphaned_tool_messages(messages) == messages

    def test_empty_list(self):
        assert _strip_orphaned_tool_messages([]) == []

    def test_strips_only_orphaned_not_all_tool_messages(self):
        """Second tool message is valid (preceded by tool_calls); first is orphaned."""
        messages = [
            {"role": "assistant", "content": "none"},  # no tool_calls
            {"role": "tool", "content": "orphan"},  # orphaned → stripped
            {"role": "assistant", "tool_calls": [{"id": "2", "function": {"name": "f"}}]},
            {"role": "tool", "content": "valid"},  # valid → kept
        ]
        result = _strip_orphaned_tool_messages(messages)
        tool_messages = [m for m in result if m.get("role") == "tool"]
        assert len(tool_messages) == 1
        assert tool_messages[0]["content"] == "valid"


class TestDropNonInputMessageKeys:
    def test_producer_annotations_are_dropped(self):
        """Groq rejects unknown properties outright:

        'messages.2' : for 'role:tool' the following must be
        satisfied[('messages.2' : property 'outcome' is unsupported)]

        so a trajectory annotated by its producer would fail every sample of the
        step it annotates rather than simply carrying extra context.
        """
        messages = [
            {"role": "user", "content": "file it", "feedback": {"rating": "up"}},
            {"role": "tool", "tool_call_id": "1", "content": "done", "outcome": {"status": "success"}},
        ]

        assert _drop_non_input_message_keys(messages) == [
            {"role": "user", "content": "file it"},
            {"role": "tool", "tool_call_id": "1", "content": "done"},
        ]

    def test_spec_keys_survive(self):
        messages = [
            {"role": "system", "content": "be helpful", "name": "sys"},
            {"role": "user", "content": "hello", "name": "alice"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "1", "content": "5"},
        ]

        assert _drop_non_input_message_keys(messages) == messages

    def test_tool_role_drops_name_key(self):
        """Tool messages must not have `name` on ChatCompletions API requests."""
        messages = [{"role": "tool", "tool_call_id": "1", "name": "get_weather", "content": "5"}]
        assert _drop_non_input_message_keys(messages) == [{"role": "tool", "tool_call_id": "1", "content": "5"}]

    def test_list_content_is_passed_through_untouched(self):
        """The Responses-API function_call shape lives inside `content`; filtering is
        top-level only, or the parser would lose the calls it derives actions from."""
        content = [{"type": "function_call", "id": "c1", "function": {"name": "f", "arguments": "{}"}}]
        messages = [{"role": "assistant", "content": content, "trace_id": "t"}]

        result = _drop_non_input_message_keys(messages)

        assert result == [{"role": "assistant", "content": content}]

    def test_untouched_messages_are_not_copied(self):
        """A clean message is returned as-is, so the common path allocates nothing."""
        messages = [{"role": "user", "content": "hi"}]

        result = _drop_non_input_message_keys(messages)

        assert result[0] is messages[0]

    def test_empty_list(self):
        assert _drop_non_input_message_keys([]) == []

    def test_original_messages_are_not_mutated_in_place(self):
        """_drop_non_input_message_keys must not modify the caller's input dictionary."""
        original_msg = {"role": "tool", "tool_call_id": "1", "content": "done", "outcome": {"status": "success"}}
        messages = [original_msg]

        result = _drop_non_input_message_keys(messages)

        assert "outcome" in original_msg, "caller's message dict must not be mutated in-place"
        assert "outcome" not in result[0]

    def test_ir_step_prefixes_are_sanitised(self):
        """The IR is what resampling replays, so the annotations must be gone by then."""
        trajectory = {
            "messages": [
                {"role": "user", "content": "file it"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "f"}}]},
                {"role": "tool", "tool_call_id": "1", "content": "done", "outcome": {"status": "success"}},
                {"role": "assistant", "content": "filed"},
            ],
            "trace_id": "t",
            "tools": [{"type": "function", "function": {"name": "f"}}],
        }

        ir = transform_trajectory_to_IR(trajectory)

        prefix_keys = {key for step in ir["steps"] for msg in step["messages"] for key in msg}
        assert "outcome" not in prefix_keys


class TestParseConsistencyScoreCard:
    def test_extracts_step_uncertainties(self):
        score_card = {
            "task": "Add two numbers",
            "aggregate_trajectory_uncertainty": 0.15,
            "steps": [
                {"step_number": 1, "step_uncertainty": 0.05},
                {"step_number": 2, "step_uncertainty": 0.25},
            ],
        }
        result = parse_consistency_score_card(score_card)
        assert result["step_uncertainties"] == {1: 0.05, 2: 0.25}
        assert result["task"] == "Add two numbers"
        assert result["aggregate_trajectory_uncertainty"] == 0.15

    def test_skips_steps_missing_uncertainty(self):
        score_card = {
            "steps": [
                {"step_number": 1, "step_uncertainty": 0.1},
                {"step_number": 2},  # no step_uncertainty
            ]
        }
        result = parse_consistency_score_card(score_card)
        assert 2 not in result["step_uncertainties"]
        assert 1 in result["step_uncertainties"]

    def test_empty_score_card(self):
        result = parse_consistency_score_card({})
        assert result["step_uncertainties"] == {}
        assert result["task"] is None


class TestCanSegmentTrajectory:
    def test_non_empty_string_content_is_safe(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "Thought: let me solve this."},
        ]
        assert _can_segment_trajectory(messages) is True

    def test_list_content_with_single_function_call_is_safe(self):
        messages = [
            {"role": "assistant", "content": [{"type": "function_call", "function": {"name": "add"}}]},
        ]
        assert _can_segment_trajectory(messages) is True

    def test_tool_calls_key_is_not_safe(self):
        # chat completions format: tool_calls key present, content null
        messages = [
            {"role": "assistant", "tool_calls": [{"function": {"name": "add"}}], "content": None},
        ]
        assert _can_segment_trajectory(messages) is False

    def test_list_content_with_two_function_calls_is_not_safe(self):
        # parallel tool calls: 2 parse_openai steps, 1 IR step → mismatch
        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "function_call", "function": {"name": "add"}},
                    {"type": "function_call", "function": {"name": "multiply"}},
                ],
            },
        ]
        assert _can_segment_trajectory(messages) is False

    def test_list_content_with_zero_function_calls_is_not_safe(self):
        # 0 parse_openai steps, 1 IR step → mismatch
        messages = [
            {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
        ]
        assert _can_segment_trajectory(messages) is False

    def test_empty_string_content_is_not_safe(self):
        # parse_openai skips empty strings; IR counts them
        messages = [{"role": "assistant", "content": ""}]
        assert _can_segment_trajectory(messages) is False

    def test_whitespace_only_content_is_not_safe(self):
        messages = [{"role": "assistant", "content": "   "}]
        assert _can_segment_trajectory(messages) is False

    def test_none_content_is_not_safe(self):
        messages = [{"role": "assistant", "content": None}]
        assert _can_segment_trajectory(messages) is False

    def test_non_assistant_messages_are_ignored(self):
        messages = [
            {"role": "system", "content": None},
            {"role": "user", "content": "What is 2+3?"},
            {"role": "tool", "content": "5"},
            {"role": "assistant", "content": "The answer is 5."},
        ]
        assert _can_segment_trajectory(messages) is True

    @staticmethod
    def _long_trajectory(n_steps: int) -> list[dict]:
        return [{"role": "user", "content": "hi"}] + [{"role": "assistant", "content": f"step {i}"} for i in range(1, n_steps + 1)]

    def test_a_long_trajectory_is_safe_with_the_default_head_only_window(self, monkeypatch):
        """Head-only truncation shortens the segmenter's reach without moving any index:
        position n is still positional step n, which is what the IR numbering counts."""
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.trajectory_max_steps", 5)
        assert _can_segment_trajectory(self._long_trajectory(20)) is True

    def test_an_elided_trajectory_is_not_safe(self, monkeypatch):
        """With a tail configured, the kept tail steps sit at list positions that no longer
        equal their positional step numbers, while transform_trajectory_to_IR counts straight
        through the gap — so the indices segment_trajectory returns would address the wrong
        IR steps."""
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.trajectory_max_steps", 5)
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.trajectory_tail_steps", 2)
        assert _can_segment_trajectory(self._long_trajectory(20)) is False

    def test_a_short_trajectory_stays_safe_when_elision_is_configured(self, monkeypatch):
        """Nothing is elided below the step budget, so the setting alone must not disable
        segmentation for trajectories it never touches."""
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.trajectory_max_steps", 5)
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.trajectory_tail_steps", 2)
        assert _can_segment_trajectory(self._long_trajectory(4)) is True

    def test_an_unparseable_trajectory_falls_back_instead_of_raising_under_elision(self, caplog):
        """With a tail set, the guard parses the messages itself. A parser error there must
        degrade to "don't segment", as the same error inside segment_trajectory does, rather
        than escape after resampling has already run."""
        from altk_evolve.llm.guidelines import consistency_guidelines as module

        messages = [{"role": "user", "content": [{"type": "text", "text": "task"}]}] + [
            {"role": "assistant", "content": f"step {i}"} for i in range(1, 21)
        ]
        options = GuidelineRuntime(segmentation_enabled=True, trajectory_tail_steps=2, analysis_config={})
        resampled = []

        def resample(*args, **kwargs):
            resampled.append(True)
            return module.transform_trajectory_to_IR({"messages": messages})

        with (
            patch.object(module, "resample_trajectory", side_effect=resample),
            patch.object(
                module,
                "analyze_consistency",
                side_effect=lambda **kw: ({"steps": [], "aggregate_trajectory_uncertainty": 0.5}, kw["trajectory"]),
            ),
            patch.object(module, "_generate_guideline_result", return_value=MagicMock(guidelines=[])) as mock_gen,
            caplog.at_level(logging.WARNING),
        ):
            results = module.generate_consistency_guidelines({"trace_id": "t", "messages": messages}, options=options)

        assert resampled
        assert len(results) == 1
        assert mock_gen.call_args.kwargs.get("step_range") is None
        assert "falling back to full trajectory" in caplog.text

    def test_mixed_safe_messages_are_safe(self):
        # string content step followed by single-function_call step
        messages = [
            {"role": "assistant", "content": "Thought: I will call add."},
            {"role": "assistant", "content": [{"type": "function_call", "function": {"name": "add"}}]},
        ]
        assert _can_segment_trajectory(messages) is True

    def test_one_unsafe_message_makes_whole_trajectory_unsafe(self):
        messages = [
            {"role": "assistant", "content": "Thought: I will call add."},
            {"role": "assistant", "tool_calls": [{"function": {"name": "add"}}], "content": None},
        ]
        assert _can_segment_trajectory(messages) is False

    def test_empty_messages_list_is_safe(self):
        # no assistant messages → no violations → safe (vacuously true)
        assert _can_segment_trajectory([]) is True


class TestFormatTrajectoryData:
    """Tests for format_trajectory_data's step rendering and uncertainty markers."""

    def test_includes_assistant_steps(self):
        messages = [
            {"role": "user", "content": "What is 2+3?"},
            {"role": "assistant", "content": "The answer is 5."},
        ]
        consistency_data = {"step_uncertainties": {1: 0.05}}
        result = format_trajectory_data(messages, consistency_data)
        assert "The answer is 5." in result
        assert "Step 1" in result

    def test_skips_non_assistant_messages(self):
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "Be helpful."},
            {"role": "assistant", "content": "hello"},
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        assert "hi" not in result
        assert "Be helpful" not in result
        assert "hello" in result

    def test_marks_high_uncertainty_steps(self):
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        consistency_data = {"step_uncertainties": {1: 0.05, 2: 0.30}}
        result = format_trajectory_data(messages, consistency_data)
        assert "HIGH UNCERTAINTY" in result
        assert "step two" in result

    def test_formats_tool_calls_step(self):
        messages = [
            {
                "role": "assistant",
                "tool_calls": [{"function": {"name": "add", "arguments": '{"a": 2, "b": 3}'}}],
            }
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        assert "add(" in result
        assert "Agent tool calls" in result

    def test_truncates_long_content(self):
        long_content = "x" * 600
        messages = [{"role": "assistant", "content": long_content}]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        assert "..." in result
        assert len(result) < len(long_content)

    def test_step_range_renders_only_steps_in_range(self):
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
            {"role": "assistant", "content": "step three"},
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}}, step_range=(2, 3))
        assert "step one" not in result
        assert "step two" in result
        assert "step three" in result

    def test_step_range_single_step(self):
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}}, step_range=(1, 1))
        assert "step one" in result
        assert "step two" not in result

    def test_step_range_filters_uncertainty_markers_to_range(self):
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        # step 1 has high uncertainty, step 2 does not — range covers only step 2
        consistency_data = {"step_uncertainties": {1: 0.35, 2: 0.05}}
        result = format_trajectory_data(messages, consistency_data, step_range=(2, 2))
        assert "HIGH UNCERTAINTY" not in result
        assert "step two" in result

    def test_step_range_marks_uncertainty_within_range(self):
        """Uncertainty markers still apply correctly to steps kept by a step_range filter."""
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        consistency_data = {"step_uncertainties": {1: 0.05, 2: 0.35}}
        result = format_trajectory_data(messages, consistency_data, step_range=(2, 2))
        assert "HIGH UNCERTAINTY" in result
        assert "step two" in result

    def test_marks_uncertainty_not_high_when_below_high_threshold(self):
        """A non-zero score below the high threshold must be labeled UNCERTAINTY, not
        HIGH — the label must never claim a threshold that wasn't actually met
        (default high=0.15)."""
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        consistency_data = {"step_uncertainties": {1: 0.02, 2: 0.1029}}
        result = format_trajectory_data(messages, consistency_data)
        assert "UNCERTAINTY: 0.1029" in result
        assert "UNCERTAINTY: 0.02" in result
        assert "HIGH UNCERTAINTY" not in result

    def test_a_peak_in_the_old_band_is_high_not_sub_threshold(self):
        """0.17 sits between the retired 0.2 and the current 0.15, so it is the one score
        whose label depends on the threshold this PR changed: HIGH now, sub-threshold at 0.2.

        Every other marker test uses scores well clear of both values, which left the
        default free to drift back to 0.2 with the suite still green.
        """
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        consistency_data = {"step_uncertainties": {1: 0.02, 2: 0.17}}
        result = format_trajectory_data(messages, consistency_data)
        assert "HIGH UNCERTAINTY: 0.17" in result
        # Step 1 (0.02) still carries the generic UNCERTAINTY tier.
        assert "[⚠️ UNCERTAINTY: 0.02]" in result

    def test_every_nonzero_step_gets_a_marker(self):
        """Every non-zero step that didn't clear HIGH gets the generic UNCERTAINTY tier,
        no matter how small the score. The old ELEVATED fallback only marked rank-1 when no
        step cleared HIGH; the new behavior marks every non-zero step regardless."""
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        consistency_data = {"step_uncertainties": {1: 0.02, 2: 0.05}}
        result = format_trajectory_data(messages, consistency_data)
        # Both steps have non-zero uncertainty below HIGH, so both get UNCERTAINTY.
        assert "[⚠️ UNCERTAINTY: 0.02]" in result
        assert "[⚠️ UNCERTAINTY: 0.05]" in result
        assert "HIGH UNCERTAINTY" not in result

    def test_all_sub_threshold_steps_get_marked(self):
        """All non-zero sub-threshold steps carry a UNCERTAINTY marker, not just the top one."""
        messages = [{"role": "assistant", "content": f"step {i}"} for i in range(1, 6)]
        consistency_data = {"step_uncertainties": {1: 0.01, 2: 0.02, 3: 0.03, 4: 0.04, 5: 0.05}}
        result = format_trajectory_data(messages, consistency_data)
        # All five non-zero sub-threshold steps get UNCERTAINTY markers.
        assert result.count("[⚠️ UNCERTAINTY") == 5
        assert "HIGH UNCERTAINTY" not in result

    def test_no_marker_when_every_step_is_fully_consistent(self):
        """Zero is the only score that earns no marker at all — a trajectory with no
        measurable uncertainty on any step renders with no markers."""
        messages = [
            {"role": "assistant", "content": "step one"},
            {"role": "assistant", "content": "step two"},
        ]
        consistency_data = {"step_uncertainties": {1: 0.0, 2: 0.0}}
        result = format_trajectory_data(messages, consistency_data)
        assert "HIGH UNCERTAINTY" not in result
        assert "UNCERTAINTY: 0.0" not in result

    def test_caps_high_markers_at_five_and_rest_get_uncertainty(self):
        """At most HIGH_MARKER_CAP steps carry the HIGH marker, even when more clear the
        threshold — the lower-scoring ones above the bar fall through to UNCERTAINTY."""
        messages = [{"role": "assistant", "content": f"step {i}"} for i in range(1, 8)]
        consistency_data = {"step_uncertainties": {1: 0.9, 2: 0.8, 3: 0.7, 4: 0.6, 5: 0.5, 6: 0.4, 7: 0.3}}
        result = format_trajectory_data(messages, consistency_data)
        assert result.count("HIGH UNCERTAINTY") == 5
        assert "HIGH UNCERTAINTY: 0.4" not in result
        assert "HIGH UNCERTAINTY: 0.3" not in result
        # The two steps that didn't make the HIGH cut (0.4 and 0.3) still carry the generic
        # UNCERTAINTY marker rather than going unmarked.
        assert "[⚠️ UNCERTAINTY: 0.4]" in result
        assert "[⚠️ UNCERTAINTY: 0.3]" in result

    def test_window_clamp_decides_the_tier_when_high_slots_are_contested(self):
        """The ranking is clamped to the rendered window: out-of-window steps cannot win
        HIGH slots and push an in-window step down to UNCERTAINTY. Without the clamp,
        HIGH_MARKER_CAP out-of-window steps scoring above an in-window step would win
        every HIGH slot (and never render), leaving the in-window step wearing an
        UNCERTAINTY marker when it should be HIGH."""
        from altk_evolve.llm.guidelines.consistency_guidelines import HIGH_MARKER_CAP, MAX_RENDERED_STEPS

        messages = [{"role": "assistant", "content": f"step {i}"} for i in range(MAX_RENDERED_STEPS + 10)]
        # Five out-of-window scores all higher than the in-window step at 0.9 — enough to
        # fill every HIGH slot by rank. The in-window step clears the 0.15 threshold itself,
        # so with the clamp it earns HIGH; without the clamp it gets bumped to UNCERTAINTY.
        scores = {MAX_RENDERED_STEPS + i + 1: 0.95 for i in range(HIGH_MARKER_CAP)}
        scores[5] = 0.9

        result = format_trajectory_data(messages, {"step_uncertainties": scores})
        assert "Step 5 [⚠️ HIGH UNCERTAINTY: 0.9]" in result
        assert "UNCERTAINTY: 0.9]" not in result.replace("HIGH UNCERTAINTY: 0.9", "")

    def test_window_clamp_prevents_zero_markers_for_an_in_window_flap(self):
        """Also pins the simpler case the earlier test covered: an in-window step with
        measurable uncertainty must receive a marker even when another step with higher
        score lives out-of-window."""
        from altk_evolve.llm.guidelines.consistency_guidelines import MAX_RENDERED_STEPS

        messages = [{"role": "assistant", "content": f"step {i}"} for i in range(MAX_RENDERED_STEPS + 10)]
        out_of_window = MAX_RENDERED_STEPS + 5

        for label, scores in [
            ("out-of-window above HIGH threshold", {5: 0.02, out_of_window: 0.9}),
            ("out-of-window still sub-threshold", {5: 0.02, out_of_window: 0.09}),
        ]:
            result = format_trajectory_data(messages, {"step_uncertainties": scores})
            markers = result.count("HIGH UNCERTAINTY") + result.count("[⚠️ UNCERTAINTY")
            assert markers >= 1, label

    def test_marker_does_not_depend_on_uncertainty_insertion_order(self):
        """`sorted` is stable, so with equal scores an unclamped ranking let dict insertion
        order decide whether a marker appeared at all. Window clamp fixes this: the in-window
        step gets its UNCERTAINTY marker regardless of insertion order."""
        from altk_evolve.llm.guidelines.consistency_guidelines import MAX_RENDERED_STEPS

        messages = [{"role": "assistant", "content": f"step {i}"} for i in range(MAX_RENDERED_STEPS + 10)]
        far = MAX_RENDERED_STEPS + 5

        in_first = format_trajectory_data(messages, {"step_uncertainties": {5: 0.02, far: 0.02}})
        out_first = format_trajectory_data(messages, {"step_uncertainties": {far: 0.02, 5: 0.02}})

        # Both orderings yield exactly one marker (on in-window step 5); the far step
        # never renders.
        assert in_first.count("[⚠️ UNCERTAINTY") == 1
        assert out_first.count("[⚠️ UNCERTAINTY") == 1

    def test_tool_calls_none_does_not_crash(self):
        # Raw OpenAI message dumps always carry tool_calls: null
        messages = [{"role": "assistant", "content": "hello", "tool_calls": None}]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        assert "Agent reasoning" in result

    def test_tool_calls_invalid_json_args_preserves_name_and_raw_args(self):
        messages = [
            {
                "role": "assistant",
                "tool_calls": [{"function": {"name": "execute_sql", "arguments": "SELECT * FROM t WHERE"}}],
            }
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        # Function name and raw args must both be preserved — not just the call id
        assert "execute_sql" in result
        assert "SELECT * FROM t WHERE" in result

    def test_tool_calls_non_object_json_args_does_not_crash(self):
        messages = [
            {
                "role": "assistant",
                "tool_calls": [{"function": {"name": "run", "arguments": '"just_a_string"'}}],
            }
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        assert "run" in result

    def test_tool_calls_missing_function_key_does_not_crash(self):
        messages = [
            {
                "role": "assistant",
                "tool_calls": [{"id": "call_1"}],
            }
        ]
        result = format_trajectory_data(messages, {"step_uncertainties": {}})
        assert "Agent tool calls" in result


class TestSegmentationGuard:
    """Segmentation must not fire on single-step trajectories."""

    def _make_sampled_ir(self):
        return {
            "task": "test",
            "name": "Trajectory test",
            "steps": [
                {
                    "name": "AnyAgent_content",
                    "step_number": 1,
                    "raw_response": "answer",
                    "raw_response_type": "content",
                    "messages": [],
                    "llm_params": {"model": None},
                    "sampling": {"num_samples": 1, "raw_samples": ["answer"]},
                }
            ],
        }

    def test_single_step_trajectory_skips_segmentation(self, monkeypatch):
        """A trajectory with too few scorable steps falls back to full-trajectory generation
        instead of segmenting, even if the segmenter itself returns subtasks.

        The flag is forced on deliberately: segmentation_enabled now short-circuits the same
        `if`, so with the shipped default this test would pass even if the step-count guard
        were deleted. Enabling it keeps the guard itself under test."""
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", True)

        mock_segment = MagicMock(
            return_value=[
                MagicMock(start_step=1, end_step=1, generalized_description="subtask A"),
                MagicMock(start_step=1, end_step=1, generalized_description="subtask B"),
                MagicMock(start_step=1, end_step=1, generalized_description="subtask C"),
            ]
        )
        mock_score_card = {"steps": [], "aggregate_trajectory_uncertainty": 0.5}
        mock_sampled_ir = self._make_sampled_ir()

        trajectory = {
            "trace_id": "test-single",
            "messages": [
                {"role": "user", "content": "What is 2+2?"},
                {"role": "assistant", "content": "The answer is 4."},
            ],
        }

        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.resample_trajectory") as mock_resample,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.analyze_consistency") as mock_analyze,
            patch("altk_evolve.llm.guidelines.consistency_guidelines._generate_guideline_result") as mock_gen,
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", mock_segment),
        ):
            mock_resample.return_value = mock_sampled_ir
            mock_analyze.return_value = (mock_score_card, mock_sampled_ir)
            mock_gen.return_value = MagicMock(guidelines=[])
            generate_consistency_guidelines(trajectory)
            # segment_trajectory should never have been called for a 1-step trajectory
            mock_segment.assert_not_called()
            # _generate_guideline_result called once (full trajectory), not 3× (per fake subtask)
            assert mock_gen.call_count == 1
            _, kwargs = mock_gen.call_args
            assert kwargs.get("step_range") is None


@pytest.mark.unit
class TestSegmentationFloorAndFastPathScope:
    """The two segmentation changes, each of which survived a full-suite mutation before."""

    def _fast_trajectory(self, n_steps, with_tool_calls=False):
        """A trajectory whose parse_openai_agents_trajectory steps_list has n_steps entries."""
        messages = [{"role": "user", "content": "do the thing"}]
        for i in range(n_steps):
            if with_tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": f"c{i}", "type": "function", "function": {"name": "act", "arguments": "{}"}},
                            {"id": f"d{i}", "type": "function", "function": {"name": "also", "arguments": "{}"}},
                        ],
                    }
                )
                messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "ok"})
            else:
                messages.append({"role": "assistant", "content": f"reasoning step {i}"})
        return {"trace_id": "t", "messages": messages}

    def _run_fast(self, trajectory, subtasks, monkeypatch):
        """Run the fast pipeline with segment_trajectory stubbed; return its mock.

        segmentation_enabled is forced on: it is a deployment setting that a local .env can
        switch off, and these tests are about the gate's own conditions, not that setting.
        """
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", True)

        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})

        with (
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=subtasks) as mock_segment,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            generate_consistency_guidelines_fast(trajectory)
        return mock_segment

    def _subtask(self, start, end):
        from altk_evolve.schema.guidelines import SubtaskSegment

        return SubtaskSegment(generalized_description="d", start_step=start, end_step=end, purpose="p")

    def test_fast_path_segments_a_native_tool_calls_trajectory(self, monkeypatch):
        """Regression for a capability, not a bug: `_can_segment_trajectory` guards alignment
        with transform_trajectory_to_IR, which the fast path never builds. Gating on it here
        disabled segmentation for native tool_calls and for parallel calls in one message —
        both of which parse_openai_agents_trajectory handles."""
        trajectory = self._fast_trajectory(3, with_tool_calls=True)  # 3 msgs x 2 calls = 6 steps
        mock_segment = self._run_fast(trajectory, [self._subtask(1, 3), self._subtask(4, 6)], monkeypatch)
        mock_segment.assert_called_once()

    def test_fast_path_floor_does_not_segment_below_the_minimum(self, monkeypatch):
        from altk_evolve.llm.guidelines.consistency_guidelines import SEGMENTATION_MIN_STEPS

        mock_segment = self._run_fast(self._fast_trajectory(SEGMENTATION_MIN_STEPS - 1), [], monkeypatch)
        mock_segment.assert_not_called()

    def test_fast_path_floor_segments_at_the_minimum(self, monkeypatch):
        from altk_evolve.llm.guidelines.consistency_guidelines import SEGMENTATION_MIN_STEPS

        n = SEGMENTATION_MIN_STEPS
        mock_segment = self._run_fast(self._fast_trajectory(n), [self._subtask(1, 2), self._subtask(3, n)], monkeypatch)
        mock_segment.assert_called_once()

    def test_fast_path_generates_a_repeated_subtask_range_once(self, monkeypatch):
        """A segmenter that returns the same range twice must not turn one slice into two
        generation calls (#293)."""
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", True)
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})
        subtasks = [self._subtask(1, 3), self._subtask(1, 3), self._subtask(4, 6)]

        with (
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=subtasks),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            generate_consistency_guidelines_fast(self._fast_trajectory(6))

        prompts = [c.kwargs["messages"][-1]["content"] for c in mock_completion.call_args_list]
        assert len(prompts) == 2
        assert "reasoning step 0" in prompts[0] and "reasoning step 3" not in prompts[0]
        assert "reasoning step 3" in prompts[1] and "reasoning step 0" not in prompts[1]

    @pytest.mark.parametrize(
        "ranges,expected",
        [
            pytest.param([(1, 3)], "Kept 0", id="one-range-returned-once"),
            pytest.param([(1, 3), (1, 3)], "Kept 0", id="one-range-returned-twice"),
            pytest.param([(9, 9)], "do the thing", id="no-usable-range"),
        ],
    )
    def test_fast_path_one_pass_description_depends_on_distinct_ranges(self, ranges, expected, monkeypatch):
        """A range the segmenter repeated is keyed like one it returned once: by its
        generalized description, not the raw user message.

        The one call must also see the whole trajectory, not the partial range: with the
        fast path's ">= 2 slices" threshold lowered to 1, a lone [1,3] on 6 steps was
        generated from steps 1-3 only and the call count and description still matched."""
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast
        from altk_evolve.schema.guidelines import SubtaskSegment

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", True)
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})
        subtasks = [
            SubtaskSegment(generalized_description=f"Kept {i}", purpose="p", start_step=a, end_step=b) for i, (a, b) in enumerate(ranges)
        ]

        with (
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=subtasks),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            results = generate_consistency_guidelines_fast(self._fast_trajectory(6))

        assert mock_completion.call_count == 1
        assert [r.task_description for r in results] == [expected]
        prompt = mock_completion.call_args.kwargs["messages"][-1]["content"]
        assert "reasoning step 0" in prompt and "reasoning step 5" in prompt

    @pytest.mark.parametrize("n_scorable,should_segment", [(4, False), (5, True)])
    def test_accurate_path_floor_boundary(self, n_scorable, should_segment, monkeypatch):
        """Pins the 2 -> 5 floor: reverting it left the whole suite green.

        segmentation_enabled is forced on for the same reason _run_fast does it, and it became
        necessary in the merge that brought the two changes together: the accurate path now
        checks that deployment flag as well, and it defaults off, so leaving it unset made both
        parametrisations pass for the wrong reason — the segmenter going uncalled at n=5 because
        the flag was off, not because the floor was respected.
        """
        from unittest.mock import patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", True)

        messages = [{"role": "user", "content": "go"}]
        messages += [{"role": "assistant", "content": f"step {i}"} for i in range(n_scorable)]
        ir = {
            "task": "go",
            "name": "T",
            "steps": [{"name": "AnyAgent_content", "step_number": i + 1, "sampling": {"num_samples": 2}} for i in range(n_scorable)],
        }
        score_card = {"steps": [{"step_number": i + 1, "step_uncertainty": 0.5} for i in range(n_scorable)]}

        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.transform_trajectory_to_IR", return_value=ir),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.resample_trajectory", return_value=ir),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.analyze_consistency", return_value=(score_card, ir)),
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=[]) as mock_segment,
            patch("altk_evolve.llm.guidelines.consistency_guidelines._generate_guideline_result") as mock_gen,
        ):
            mock_gen.return_value = GuidelineGenerationResult(guidelines=[], task_description="go")
            generate_consistency_guidelines({"trace_id": "t", "messages": messages})

        assert mock_segment.called is should_segment


@pytest.mark.unit
class TestSkipGateWindow:
    """The skip gate must agree with what the prompt can actually render."""

    def _run_gate(self, step_uncertainties, n_messages):
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import _generate_guideline_result

        messages = [{"role": "assistant", "content": f"s{i}"} for i in range(n_messages)]
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})
        with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion:
            _generate_guideline_result(
                options=GuidelineRuntime.from_settings(),
                messages=messages,
                consistency_data={"step_uncertainties": step_uncertainties},
                task_description="t",
                step_range=None,
                constrained_decoding_supported=False,
                debug_suffix="",
            )
        return mock_completion.called

    def test_skips_when_the_only_uncertain_step_is_past_the_rendered_window(self):
        """MAX_RENDERED_STEPS stops the renderer, so uncertainty beyond it can never be
        marked. Generating anyway sends a prompt that explains markers it does not contain."""
        from altk_evolve.llm.guidelines.consistency_guidelines import MAX_RENDERED_STEPS

        assert self._run_gate({MAX_RENDERED_STEPS + 5: 0.5}, n_messages=MAX_RENDERED_STEPS + 10) is False

    def test_generates_when_the_uncertain_step_is_inside_the_window(self):
        from altk_evolve.llm.guidelines.consistency_guidelines import MAX_RENDERED_STEPS

        assert self._run_gate({5: 0.5}, n_messages=MAX_RENDERED_STEPS + 10) is True

    def test_an_in_window_step_keeps_a_mixed_trajectory_alive(self):
        """Mixed in-window and out-of-window uncertainty: the gate must key on the in-window
        step alone, and format_trajectory_data must then actually mark it."""
        from altk_evolve.llm.guidelines.consistency_guidelines import MAX_RENDERED_STEPS, format_trajectory_data

        scores = {5: 0.02, MAX_RENDERED_STEPS + 5: 0.9}
        assert self._run_gate(scores, n_messages=MAX_RENDERED_STEPS + 10) is True

        messages = [{"role": "assistant", "content": f"s{i}"} for i in range(MAX_RENDERED_STEPS + 10)]
        rendered = format_trajectory_data(messages, {"step_uncertainties": scores})
        # Step 5 (in-window, 0.02 — sub-threshold) carries UNCERTAINTY; the out-of-window
        # 0.9 step never renders.
        assert rendered.count("HIGH UNCERTAINTY") + rendered.count("[⚠️ UNCERTAINTY") == 1

    def test_skips_only_on_all_zero_uncertainty(self):
        """Pins the gate's `> 0`: raising it to a threshold left the whole suite green."""
        assert self._run_gate({1: 0.0, 2: 0.0}, n_messages=3) is False
        assert self._run_gate({1: 0.0, 2: 0.05}, n_messages=3) is True


@pytest.mark.unit
class TestRules:
    """Rules reach both consistency prompts and lead each replay prefix."""

    RULES = "Never refund an order twice."

    def _completion(self):
        response = MagicMock()
        response.choices = [response]
        response.message.content = json.dumps({"guidelines": []})
        return response

    @pytest.mark.parametrize("rules", [None, RULES])
    def test_accurate_prompt_renders_rules_only_when_given(self, rules):
        from altk_evolve.llm.guidelines.consistency_guidelines import _generate_guideline_result

        with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=self._completion()) as mock_completion:
            _generate_guideline_result(
                options=GuidelineRuntime.from_settings(),
                messages=[{"role": "assistant", "content": "s0"}],
                consistency_data={"step_uncertainties": {1: 0.5}},
                task_description="t",
                step_range=None,
                constrained_decoding_supported=False,
                debug_suffix="",
                rules=rules,
            )
        prompt = mock_completion.call_args.kwargs["messages"][-1]["content"]
        assert ("# Rules and Constraints\n" in prompt) is bool(rules)
        assert (self.RULES in prompt) is bool(rules)

    @pytest.mark.parametrize("rules", [None, RULES])
    def test_fast_prompt_renders_rules_only_when_given(self, rules, monkeypatch):
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", False)
        trajectory = {"messages": [{"role": "user", "content": "Refund"}, {"role": "assistant", "content": "Done."}], "rules": rules}
        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=self._completion()) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            generate_consistency_guidelines_fast(trajectory)
        prompt = mock_completion.call_args.kwargs["messages"][-1]["content"]
        assert ("# Rules and Constraints\n" in prompt) is bool(rules)
        assert (self.RULES in prompt) is bool(rules)

    def test_rules_lead_each_replay_prefix(self):
        history = [{"role": "user", "content": "Refund"}]
        trajectory = {"messages": [{"role": "assistant", "content": "Done."}], "context_messages": history}

        assert transform_trajectory_to_IR(trajectory)["steps"][0]["messages"] == history
        ir = transform_trajectory_to_IR({**trajectory, "rules": self.RULES})
        assert ir["steps"][0]["messages"] == [{"role": "system", "content": self.RULES}, *history]

    @staticmethod
    def _system_messages(prefix):
        return [m for m in prefix if m.get("role") == "system"]

    def test_rules_merge_into_a_system_prompt_in_context(self):
        system = {"role": "system", "content": "You are a retail agent."}
        history = [system, {"role": "user", "content": "Refund"}]
        trajectory = {"messages": [{"role": "assistant", "content": "Done."}], "context_messages": history, "rules": self.RULES}

        prefix = transform_trajectory_to_IR(trajectory)["steps"][0]["messages"]
        assert prefix == [{"role": "system", "content": f"{self.RULES}\n\nYou are a retail agent."}, history[1]]
        assert history[0] == system  # the caller's message is not mutated

    def test_rules_merge_into_a_system_prompt_in_messages(self):
        messages = [
            {"role": "system", "content": "You are a retail agent."},
            {"role": "user", "content": "Refund"},
            {"role": "assistant", "content": "Looking it up."},
            {"role": "user", "content": "Thanks"},
            {"role": "assistant", "content": "Done."},
        ]
        steps = transform_trajectory_to_IR({"messages": messages, "rules": self.RULES})["steps"]

        assert len(steps) == 2
        for step in steps:
            prefix = step["messages"]
            assert self._system_messages(prefix) == [{"role": "system", "content": f"{self.RULES}\n\nYou are a retail agent."}]
            assert prefix[0]["role"] == "system"

    def test_rules_merge_into_list_content_system_prompt(self):
        system = {"role": "system", "content": [{"type": "text", "text": "You are a retail agent."}]}
        trajectory = {
            "messages": [{"role": "assistant", "content": "Done."}],
            "context_messages": [system, {"role": "user", "content": "Refund"}],
            "rules": self.RULES,
        }

        prefix = transform_trajectory_to_IR(trajectory)["steps"][0]["messages"]
        assert prefix[0] == {"role": "system", "content": [{"type": "text", "text": self.RULES}, *system["content"]]}
        assert len(self._system_messages(prefix)) == 1


@pytest.mark.unit
class TestShippedConfigMatchesModuleDefaults:
    """The shipped YAML and the DEFAULT_* constants are two sources of truth for one number.

    Nothing else stops them drifting: the constant only applies when a key is absent, so a
    YAML edit alone changes every default run while leaving the constant — and every test
    that exercises the fallback path — quietly disagreeing about what the default is.
    """

    def _shipped_config(self):
        import yaml

        from altk_evolve.llm.guidelines import consistency_guidelines

        path = Path(consistency_guidelines.__file__).parent / "consistency_analyzer" / "agent_config.yaml"
        assert path.exists(), f"shipped analyzer config missing at {path}"
        with open(path) as f:
            return yaml.safe_load(f)

    def test_high_uncertainty_threshold_agrees_with_the_constant(self):
        from altk_evolve.llm.guidelines.consistency_guidelines import DEFAULT_HIGH_UNCERTAINTY_THRESHOLD

        assert self._shipped_config()["high_uncertainty_threshold"] == DEFAULT_HIGH_UNCERTAINTY_THRESHOLD

    def test_skip_on_no_uncertainty_agrees_with_the_constant(self):
        from altk_evolve.llm.guidelines.consistency_guidelines import DEFAULT_SKIP_ON_NO_UNCERTAINTY

        assert self._shipped_config()["skip_on_no_uncertainty"] == DEFAULT_SKIP_ON_NO_UNCERTAINTY

    def test_shipped_threshold_passes_the_validator(self):
        """The one config every default run loads must satisfy the bound the PR added."""
        threshold = self._shipped_config()["high_uncertainty_threshold"]
        assert not isinstance(threshold, bool)
        assert isinstance(threshold, (int, float))
        assert 0 < threshold <= 1

    def test_the_retired_key_is_absent_from_the_shipped_config(self):
        assert "low_uncertainty_threshold" not in self._shipped_config()


@pytest.mark.unit
class TestHighUncertaintyThresholdValidation:
    """A threshold outside [0, 1] must fail loudly rather than silently marking nothing HIGH."""

    def _config(self, tmp_path, threshold, extra=""):
        """Write a minimal analyzer config carrying `threshold`, and return its path."""
        body = "name: t\naggregation: mean\nmax_samples: 5\nmax_steps: 15\nagents: []\n"
        if threshold is not _UNSET:
            body += f"high_uncertainty_threshold: {threshold}\n"
        body += extra
        path = tmp_path / "agent_config.yaml"
        path.write_text(body)
        return path

    def _run(self, tmp_path, threshold, extra=""):
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines

        return generate_consistency_guidelines(
            {"messages": [{"role": "user", "content": "hi"}], "trace_id": "t"},
            config_path=self._config(tmp_path, threshold, extra),
        )

    @pytest.mark.parametrize("threshold", ["15", "-0.1", "1.5", "'0.15'", "true", "0", "0.0"])
    def test_rejects_out_of_range_or_non_numeric(self, tmp_path, threshold):
        """0 is rejected at the low end: it marks every fully-consistent step HIGH, which the
        gate's own > 0 semantics treat as not uncertain at all."""
        from altk_evolve.schema.exceptions import EvolveException

        with pytest.raises(EvolveException, match="high_uncertainty_threshold must be a number"):
            self._run(tmp_path, threshold)

    @pytest.mark.parametrize("threshold", ["0.0001", "0.15", "1", _UNSET])
    def test_accepts_in_range_values_and_an_absent_key(self, tmp_path, threshold):
        """Valid thresholds get past validation — the later failure proves it wasn't the threshold."""
        from altk_evolve.schema.exceptions import EvolveException

        # The trajectory has no assistant turns, so generation fails *after* validation.
        with pytest.raises(EvolveException, match="no steps"):
            self._run(tmp_path, threshold)

    def test_warns_on_a_retired_low_uncertainty_threshold_in_yaml(self, tmp_path, caplog):
        """A stale `low_uncertainty_threshold` is silently dropped by `config.get`, so the
        warning is the only signal a deployment carrying one gets. It is load-bearing for the
        migration story rather than a nicety: deleting the block left the whole suite green.

        YAML is the likelier place for the retired key to survive than the env var, and the
        env-var warning's own text points users here.
        """
        from altk_evolve.schema.exceptions import EvolveException

        with caplog.at_level(logging.WARNING):
            # Fails on the empty trajectory, but only after the config has been read.
            with pytest.raises(EvolveException, match="no steps"):
                self._run(tmp_path, "0.15", extra="low_uncertainty_threshold: 0.1\n")

        assert "low_uncertainty_threshold" in caplog.text
        assert "high_uncertainty_threshold" in caplog.text

    def test_no_retired_key_warning_when_the_key_is_absent(self, tmp_path, caplog):
        """The warning must key off the retired name, not fire on every load."""
        from altk_evolve.schema.exceptions import EvolveException

        with caplog.at_level(logging.WARNING):
            with pytest.raises(EvolveException, match="no steps"):
                self._run(tmp_path, "0.15")

        assert "low_uncertainty_threshold" not in caplog.text


@pytest.mark.unit
class TestConsistencyResponseRepair:
    """Both consistency pipelines must route responses through the repairing parser.

    The repairs themselves are covered in test_guidelines.py; these only prove the wiring,
    so a future refactor can't silently drop the rescue from one pipeline.
    """

    _GUIDELINE = {
        "content": "Re-read the tool output before answering",
        "rationale": "Prevents answering from a stale assumption",
        "category": "strategy",
        "trigger": "After any tool call",
    }

    def _bare_array_response(self):
        from unittest.mock import MagicMock

        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps([self._GUIDELINE])
        return response

    def test_accurate_pipeline_recovers_a_bare_array_response(self, caplog):
        import logging

        from unittest.mock import patch

        from altk_evolve.llm.guidelines.consistency_guidelines import _generate_guideline_result

        with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion") as mock_completion, caplog.at_level(logging.INFO):
            mock_completion.return_value = self._bare_array_response()
            result = _generate_guideline_result(
                options=GuidelineRuntime.from_settings(),
                messages=[{"role": "assistant", "content": "step one"}],
                consistency_data={"step_uncertainties": {1: 0.5}},
                task_description="Answer a question",
                step_range=None,
                constrained_decoding_supported=False,
                debug_suffix="",
            )

        assert [g.content for g in result.guidelines] == ["Re-read the tool output before answering"]
        # The label is the only thing distinguishing the two consistency pipelines in logs,
        # which is what the "keep off-contract models visible" rationale depends on.
        assert "Recovered consistency guideline response" in caplog.text
        assert "fast consistency" not in caplog.text

    def test_fast_pipeline_recovers_a_bare_array_response(self, caplog):
        import logging

        from unittest.mock import patch

        from altk_evolve.llm.guidelines.consistency_guidelines import _generate_fast_guideline_result

        with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion") as mock_completion, caplog.at_level(logging.INFO):
            mock_completion.return_value = self._bare_array_response()
            result = _generate_fast_guideline_result(
                options=GuidelineRuntime.from_settings(),
                task_description="Answer a question",
                trajectory_slice="Step 1 - Agent reasoning:\nstep one",
                num_steps=1,
                constrained_decoding_supported=False,
            )

        assert [g.content for g in result.guidelines] == ["Re-read the tool output before answering"]
        assert "Recovered fast consistency guideline response" in caplog.text


class TestGenerateConsistencyGuidelinesFast:
    """The fast consistency pipeline must never resample or score externally."""

    def _mock_completion_response(self, payload: dict):
        """Build a MagicMock litellm completion response whose message content is `payload` as JSON."""
        from unittest.mock import MagicMock

        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = __import__("json").dumps(payload)
        return response

    def test_fast_pipeline_never_resamples_or_analyzes_consistency(self, monkeypatch):
        """The fast pipeline calls the LLM once and never touches resample_trajectory/analyze_consistency."""
        from unittest.mock import patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", False)

        trajectory = {
            "trace_id": "test-fast-1",
            "messages": [
                {"role": "user", "content": "What is 2+2?"},
                {"role": "assistant", "content": "The answer is 4."},
            ],
        }

        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.resample_trajectory") as mock_resample,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.analyze_consistency") as mock_analyze,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion") as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            mock_completion.return_value = self._mock_completion_response(
                {
                    "guidelines": [
                        {
                            "content": "Double-check arithmetic before answering.",
                            "rationale": "Prevents silent calculation errors",
                            "category": "strategy",
                            "trigger": "When answering a math question",
                            "implementation_steps": ["Recompute the result", "Compare against the stated answer"],
                        }
                    ]
                }
            )

            results = generate_consistency_guidelines_fast(trajectory)

            mock_resample.assert_not_called()
            mock_analyze.assert_not_called()
            mock_completion.assert_called_once()
            assert results[0].guidelines[0].content == "Double-check arithmetic before answering."

    def test_fast_pipeline_prompt_asks_llm_to_self_judge_confidence(self, monkeypatch):
        """The rendered prompt asks the LLM to judge step confidence itself, with no
        resampling-derived uncertainty markers (those belong to the accurate pipeline only)."""
        from unittest.mock import patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", False)

        trajectory = {
            "messages": [
                {"role": "user", "content": "What is 2+2?"},
                {"role": "assistant", "content": "The answer is 4."},
            ],
        }

        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion") as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            mock_completion.return_value = self._mock_completion_response({"guidelines": []})

            generate_consistency_guidelines_fast(trajectory)

            _, kwargs = mock_completion.call_args
            prompt = kwargs["messages"][-1]["content"]
            assert "judge" in prompt.lower()
            assert "⚠️" not in prompt
            assert "HIGH UNCERTAINTY" not in prompt


@pytest.mark.unit
class TestCallerSuppliedIR:
    """`trajectory_ir=` lets a caller score the real per-step input.

    `transform_trajectory_to_IR` rebuilds each step's prefix from one message list, which
    is an approximation whenever the system message, bound tools or model differed between
    steps — none of those are expressible in a single list. These tests pin that a supplied
    IR is what gets scored, that `trajectory` still drives the prompt, and that supplying
    one does not bypass the sanitisation the derived path applies.
    """

    def _trajectory(self):
        return {
            "messages": [
                {"role": "user", "content": "do the thing"},
                {"role": "assistant", "content": "step one"},
                {"role": "assistant", "content": "step two"},
            ],
            "trace_id": "t",
            "model": "gpt-4o",
        }

    def _ir(self, messages=None):
        """One scorable step, with a prefix the caller captured itself."""
        return {
            "task": "caller task",
            "name": "caller IR",
            "steps": [
                {
                    "name": "OpenAIAgent_content",
                    "step_number": 1,
                    "raw_response": "step one",
                    "raw_response_type": "content",
                    "messages": messages if messages is not None else [{"role": "user", "content": "captured prefix"}],
                    "llm_params": {"model": "gpt-4o"},
                }
            ],
        }

    def _run(self, monkeypatch, ir, on_resample):
        """Run the accurate path with resampling/scoring stubbed, returning the LLM prompt."""
        import altk_evolve.llm.guidelines.consistency_guidelines as module

        monkeypatch.setattr(module, "resample_trajectory", lambda trajectory, **kwargs: on_resample(trajectory))
        # analyze_consistency returns (score_card, ir), not just a card.
        monkeypatch.setattr(
            module,
            "analyze_consistency",
            lambda trajectory, **kwargs: ({"steps": [{"step_number": 1, "step_uncertainty": 0.4}]}, trajectory),
        )

        response = MagicMock()
        response.choices[0].message.content = json.dumps(
            {"guidelines": [{"content": "c", "category": "strategy", "rationale": "r", "trigger": "t"}]}
        )
        with patch.object(module, "completion", return_value=response) as mock_completion:
            module.generate_consistency_guidelines(self._trajectory(), trajectory_ir=ir)
        _, kwargs = mock_completion.call_args
        return kwargs["messages"][-1]["content"]

    def test_the_supplied_ir_is_scored_instead_of_a_derived_one(self, monkeypatch):
        """The caller's steps reach the resampler; nothing is rebuilt from `trajectory`."""
        seen = {}

        def on_resample(ir):
            seen["steps"] = ir["steps"]
            return ir

        self._run(monkeypatch, self._ir(), on_resample)
        assert len(seen["steps"]) == 1, "the derived IR would have had two scorable steps"
        assert seen["steps"][0]["messages"][0]["content"] == "captured prefix"

    def test_transform_is_not_called_when_an_ir_is_supplied(self, monkeypatch):
        import altk_evolve.llm.guidelines.consistency_guidelines as module

        called = []
        monkeypatch.setattr(module, "transform_trajectory_to_IR", lambda t: called.append(t) or {})
        self._run(monkeypatch, self._ir(), lambda ir: ir)
        assert called == [], "a supplied IR must not be overwritten by a derived one"

    def test_the_prompt_still_renders_the_trajectory_not_the_ir(self, monkeypatch):
        """Scoring uses the supplied steps, but the prompt shows the whole conversation —
        the IR's single step must not silently narrow what the model is shown."""
        prompt = self._run(monkeypatch, self._ir(), lambda ir: ir)
        assert "step two" in prompt, "the prompt comes from `trajectory`, which has both steps"

    def test_supplied_ir_messages_are_sanitised_too(self, monkeypatch):
        """Otherwise this is the one route reaching the provider unfiltered — and a caller
        precise enough to capture real input is exactly the kind whose messages carry
        producer annotations."""
        annotated = [{"role": "user", "content": "captured prefix", "outcome": "success", "feedback": 5}]
        seen = {}

        def on_resample(ir):
            seen["messages"] = ir["steps"][0]["messages"]
            return ir

        self._run(monkeypatch, self._ir(annotated), on_resample)
        assert seen["messages"] == [{"role": "user", "content": "captured prefix"}]

    def test_an_ir_without_a_task_falls_back_rather_than_raising(self, monkeypatch):
        """`task` is transform_trajectory_to_IR's own output, not something a caller owes."""
        ir = self._ir()
        del ir["task"]
        prompt = self._run(monkeypatch, ir, lambda ir: ir)
        assert prompt, "generation must still happen without a task key"

    def test_step_number_is_required_and_validated(self):
        """Missing or invalid step_number must raise EvolveException."""
        import altk_evolve.llm.guidelines.consistency_guidelines as module
        from altk_evolve.schema.exceptions import EvolveException

        trajectory = self._trajectory()

        # Missing step_number
        ir = self._ir()
        del ir["steps"][0]["step_number"]
        with pytest.raises(EvolveException, match="missing required 'step_number'"):
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

        # Out-of-bounds step_number (e.g. 7 when there are 2 assistant messages)
        ir = self._ir()
        ir["steps"][0]["step_number"] = 7
        with pytest.raises(EvolveException, match="is out of bounds"):
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

        # 0 step_number (must be 1-based)
        ir = self._ir()
        ir["steps"][0]["step_number"] = 0
        with pytest.raises(EvolveException, match="is out of bounds"):
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

        # Duplicate step_number
        ir = {
            "steps": [
                {
                    "name": "OpenAIAgent_content",
                    "step_number": 1,
                    "messages": [{"role": "user", "content": "1"}],
                    "llm_params": {"model": "gpt-4o"},
                },
                {
                    "name": "OpenAIAgent_content",
                    "step_number": 1,
                    "messages": [{"role": "user", "content": "2"}],
                    "llm_params": {"model": "gpt-4o"},
                },
            ]
        }
        with pytest.raises(EvolveException, match="Duplicate step_number"):
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

    def test_missing_or_invalid_agent_name_raises(self):
        """Missing or invalid agent name must raise EvolveException."""
        import altk_evolve.llm.guidelines.consistency_guidelines as module
        from altk_evolve.schema.exceptions import EvolveException

        trajectory = self._trajectory()

        ir = self._ir()
        del ir["steps"][0]["name"]
        with pytest.raises(EvolveException, match="missing required 'name'"):
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

        ir = self._ir()
        ir["steps"][0]["name"] = "NonexistentAgent_foo"
        with pytest.raises(EvolveException, match="unrecognized agent name"):
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

    def test_supplied_ir_integration_with_real_scoring(self):
        """High-value integration test: supplied IR passes through real analyze_consistency
        and the marker lands on the corresponding assistant message."""
        import altk_evolve.llm.guidelines.consistency_guidelines as module

        trajectory = {
            "messages": [
                {"role": "user", "content": "turn 0"},
                {"role": "assistant", "content": "first assistant response"},
                {"role": "user", "content": "turn 2"},
                {"role": "assistant", "content": "second assistant response"},
            ],
            "trace_id": "t",
            "model": "gpt-4o",
        }

        # Step 2 corresponds to the second assistant message
        ir = {
            "task": "integration task",
            "steps": [
                {
                    "name": "OpenAIAgent_content",
                    "step_number": 2,
                    "raw_response": "second assistant response",
                    "raw_response_type": "text",
                    "messages": [{"role": "user", "content": "turn 2"}],
                    "llm_params": {"model": "gpt-4o"},
                    "sampling": {
                        "num_samples": 5,
                        "raw_samples": ["diff 1", "diff 2", "diff 3", "diff 4", "diff 5"],
                    },
                }
            ],
        }

        response = MagicMock()
        response.choices[0].message.content = json.dumps(
            {"guidelines": [{"content": "c", "category": "strategy", "rationale": "r", "trigger": "t"}]}
        )
        with patch.object(module, "completion", return_value=response) as mock_completion:
            module.generate_consistency_guidelines(trajectory, trajectory_ir=ir)

        _, kwargs = mock_completion.call_args
        prompt = kwargs["messages"][-1]["content"]
        # Step 2 should carry the uncertainty marker, and step 1 should not
        assert "Step 1 - Agent reasoning:\nfirst assistant response" in prompt
        assert "Step 2 [⚠️ HIGH UNCERTAINTY:" in prompt
        assert "second assistant response" in prompt


@pytest.mark.unit
class TestCallerSuppliedRenderer:
    """`trajectory_renderer=` replaces how the trajectory block reads, not what is scored."""

    def _run(self, monkeypatch, renderer):
        import altk_evolve.llm.guidelines.consistency_guidelines as module

        monkeypatch.setattr(module, "resample_trajectory", lambda trajectory, **kwargs: trajectory)
        monkeypatch.setattr(
            module,
            "analyze_consistency",
            lambda trajectory, **kwargs: ({"steps": [{"step_number": 1, "step_uncertainty": 0.4}]}, trajectory),
        )

        response = MagicMock()
        response.choices[0].message.content = json.dumps(
            {"guidelines": [{"content": "c", "category": "strategy", "rationale": "r", "trigger": "t"}]}
        )
        trajectory = {
            "messages": [
                {"role": "user", "content": "do the thing"},
                {"role": "assistant", "content": "step one"},
            ],
            "trace_id": "t",
        }
        with patch.object(module, "completion", return_value=response) as mock_completion:
            module.generate_consistency_guidelines(trajectory, trajectory_renderer=renderer)
        _, kwargs = mock_completion.call_args
        return kwargs["messages"][-1]["content"]

    def test_the_renderer_output_is_what_the_prompt_embeds(self, monkeypatch):
        prompt = self._run(monkeypatch, lambda *a, **k: "RENDERED BY CALLER")
        assert "RENDERED BY CALLER" in prompt
        # The default renderer's output must be gone, not merely supplemented.
        assert "Agent reasoning" not in prompt

    def test_the_renderer_receives_post_scoring_data(self, monkeypatch):
        """It is invoked after resampling and scoring, which is the whole reason it is a
        callback rather than a string argument — the uncertainties do not exist earlier."""
        seen = {}

        def renderer(messages, consistency_data, step_range=None, config=None):
            seen["consistency_data"] = consistency_data
            seen["step_range"] = step_range
            return "x"

        self._run(monkeypatch, renderer)
        assert seen["consistency_data"]["step_uncertainties"] == {1: 0.4}
        assert seen["step_range"] is None

    def test_the_default_renderer_is_used_when_none_is_given(self, monkeypatch):
        prompt = self._run(monkeypatch, None)
        assert "step one" in prompt

    def test_renderer_returning_none_or_empty_string_does_not_render_none_literal(self, monkeypatch):
        prompt = self._run(monkeypatch, lambda *a, **k: None)
        assert "None" not in prompt
        prompt_empty = self._run(monkeypatch, lambda *a, **k: "")
        assert "Agent reasoning" not in prompt_empty


class _SegmentationFixture:
    """Shared trajectory for the two consistency pipelines' segmentation tests.

    Five assistant turns, each with a marker string that appears nowhere else, and subtask
    segments spanning two and three steps. Multi-step segments are deliberate: with single-step
    segments, `step_range=(start, end)` and `step_range=(start, start)` are indistinguishable,
    and "each segment saw its own steps" and "each segment saw everything" both pass.

    Five is also the minimum: SEGMENTATION_MIN_STEPS gates both consistency pipelines, so a
    shorter trajectory never reaches the segmented branch at all and every assertion about
    what that branch does would hold vacuously.
    """

    MESSAGES = [
        {"role": "user", "content": "Find the retry settings for the acme service and summarize them"},
        {"role": "assistant", "content": "Listed the certificate directory to get my bearings."},
        {"role": "assistant", "content": "Opened the retry policy file that directory pointed to."},
        {"role": "assistant", "content": "Extracted the backoff ceiling it declares."},
        {"role": "assistant", "content": "Reported the effective timeout to the caller."},
        {"role": "assistant", "content": "Double-checked the jitter window before replying."},
    ]
    TASK = "Find the retry settings for the acme service and summarize them"
    SEG1_MARKERS = ("certificate directory", "retry policy file")
    SEG2_MARKERS = ("backoff ceiling", "effective timeout", "jitter window")

    @staticmethod
    def subtasks():
        from altk_evolve.schema.guidelines import SubtaskSegment

        return [
            SubtaskSegment(
                generalized_description="Locate a configuration file on disk",
                purpose="Find the file to read",
                start_step=1,
                end_step=2,
            ),
            SubtaskSegment(
                generalized_description="Read the values a configuration file declares",
                purpose="Report the configured values",
                start_step=3,
                end_step=5,
            ),
        ]


class TestSegmentationFlagAccuratePipeline(_SegmentationFixture):
    """The accurate consistency pipeline must honour EVOLVE_SEGMENTATION_ENABLED.

    The standard path (guidelines.py) and the fast path both checked the flag; this third
    generation path did not, so the flag silently failed to apply to
    `generate_consistency_guidelines` — segmentation ran regardless of the setting.
    """

    def _make_sampled_ir(self):
        def step(n, response):
            return {
                "name": "AnyAgent_content",
                "step_number": n,
                "raw_response": response,
                "raw_response_type": "content",
                "messages": [],
                "llm_params": {"model": None},
                "sampling": {"num_samples": 1, "raw_samples": [response]},
            }

        return {
            "task": self.TASK,
            "name": "Trajectory test",
            "steps": [step(i, m["content"]) for i, m in enumerate(self.MESSAGES[1:], 1)],
        }

    def _run(self, monkeypatch, *, enabled, segmenter_raises=False, subtasks=None):
        """Drive generate_consistency_guidelines with resampling/scoring/LLM all stubbed.

        Returns (mock_segment, mock_gen, results).
        """
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", enabled)

        if segmenter_raises:
            mock_segment = MagicMock(side_effect=RuntimeError("segmenter unavailable"))
        else:
            mock_segment = MagicMock(return_value=self.subtasks() if subtasks is None else subtasks)
        sampled_ir = self._make_sampled_ir()

        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.resample_trajectory") as mock_resample,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.analyze_consistency") as mock_analyze,
            patch("altk_evolve.llm.guidelines.consistency_guidelines._generate_guideline_result") as mock_gen,
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", mock_segment),
        ):
            mock_resample.return_value = sampled_ir
            mock_analyze.return_value = ({"steps": [], "aggregate_trajectory_uncertainty": 0.5}, sampled_ir)
            mock_gen.return_value = MagicMock(guidelines=[])
            results = generate_consistency_guidelines({"trace_id": "test-seg-flag", "messages": self.MESSAGES})

        return mock_segment, mock_gen, results

    def test_disabled_skips_segmentation_on_a_segmentable_trajectory(self, monkeypatch):
        """Flag off: the segmenter is never called even though the trajectory qualifies, and
        generation runs once over the full trajectory with the IR task as its description."""
        mock_segment, mock_gen, results = self._run(monkeypatch, enabled=False)

        mock_segment.assert_not_called()
        assert len(results) == 1
        assert mock_gen.call_count == 1
        _, kwargs = mock_gen.call_args
        assert kwargs.get("step_range") is None
        assert kwargs["task_description"] == self.TASK

    def test_enabled_segments_the_same_trajectory_with_per_subtask_step_ranges(self, monkeypatch):
        """Flag on: the same trajectory now segments, one result per subtask, each scoped to its
        own **multi-step** range and carrying that subtask's generalized description.

        The ranges are (1,2) and (3,5) rather than single steps so the assertion is falsifiable:
        with (1,1)/(2,2) fixtures, a `step_range` built as `(start, start)` would pass too."""
        mock_segment, mock_gen, results = self._run(monkeypatch, enabled=True)

        mock_segment.assert_called_once_with(self.MESSAGES, options=GuidelineRuntime.from_settings())
        assert len(results) == 2
        assert mock_gen.call_count == 2
        assert [c.kwargs["step_range"] for c in mock_gen.call_args_list] == [(1, 2), (3, 5)]
        assert [c.kwargs["task_description"] for c in mock_gen.call_args_list] == [
            "Locate a configuration file on disk",
            "Read the values a configuration file declares",
        ]

    @pytest.mark.parametrize(
        "ranges,expected",
        [
            pytest.param([(1, 2), (1, 2), (3, 5)], [(1, 2), (3, 5)], id="repeated"),
            pytest.param([(1, 2), (1, 5), (3, 5)], [(1, 2), (1, 5), (3, 5)], id="sharing-a-start-or-an-end"),
        ],
    )
    def test_a_repeated_range_is_generated_once(self, monkeypatch, ranges, expected):
        """[1,2], [1,2], [3,5]: two calls, not three, as on the other two paths. Ranges that
        only share a start or an end are different subtasks and are all kept."""
        from altk_evolve.schema.guidelines import SubtaskSegment

        subtasks = [SubtaskSegment(generalized_description=f"Phase {a}-{b}", purpose="p", start_step=a, end_step=b) for a, b in ranges]
        _, mock_gen, results = self._run(monkeypatch, enabled=True, subtasks=subtasks)

        assert len(results) == len(expected)
        assert [c.kwargs["step_range"] for c in mock_gen.call_args_list] == expected
        assert [c.kwargs["task_description"] for c in mock_gen.call_args_list] == [f"Phase {a}-{b}" for a, b in expected]

    def test_one_distinct_range_falls_back_to_one_full_pass(self, monkeypatch):
        """[1,2] twice is one distinct range, fewer than two, so one full-trajectory pass keyed
        by the IR task, as for a single subtask."""
        first, _ = self.subtasks()
        _, mock_gen, results = self._run(monkeypatch, enabled=True, subtasks=[first, first])

        assert len(results) == 1
        assert mock_gen.call_count == 1
        assert mock_gen.call_args.kwargs["step_range"] is None
        assert mock_gen.call_args.kwargs["task_description"] == self.TASK

    def test_enabled_but_segmenter_raises_falls_back_to_full_trajectory(self, monkeypatch):
        """Opting in must not make the accurate pipeline fail closed either: a segmenter error
        degrades to one full-trajectory result rather than propagating. The standard path had
        this covered; this path did not."""
        _, mock_gen, results = self._run(monkeypatch, enabled=True, segmenter_raises=True)

        assert len(results) == 1
        assert mock_gen.call_count == 1
        _, kwargs = mock_gen.call_args
        assert kwargs.get("step_range") is None
        assert kwargs["task_description"] == self.TASK


class TestSegmentationFlagFastPipeline(_SegmentationFixture):
    """The fast consistency pipeline's flag check needs a test that can reach the guarded branch.

    Its two existing tests set the flag `False` as a *precondition* on a single-assistant-turn
    trajectory, so neither can enter the segmented branch — replacing the guard with `if True:`
    left the whole suite green. Same shape as the step-count guard that the accurate path's new
    flag check had made unreachable.
    """

    def _mock_completion_response(self, payload: dict):
        from unittest.mock import MagicMock

        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = __import__("json").dumps(payload)
        return response

    def _run(self, monkeypatch, *, enabled):
        from unittest.mock import MagicMock, patch

        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", enabled)
        mock_segment = MagicMock(return_value=self.subtasks())

        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion") as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", mock_segment),
        ):
            mock_completion.return_value = self._mock_completion_response({"guidelines": []})
            results = generate_consistency_guidelines_fast({"trace_id": "test-fast-seg", "messages": self.MESSAGES})
            prompts = [c.kwargs["messages"][-1]["content"] for c in mock_completion.call_args_list]

        return mock_segment, prompts, results

    def test_disabled_skips_segmentation_on_a_segmentable_trajectory(self, monkeypatch):
        """Flag off: one call that sees every step, and the segmenter is never reached — asserted
        on a trajectory that *would* segment, which is what makes the guard reachable."""
        mock_segment, prompts, results = self._run(monkeypatch, enabled=False)

        mock_segment.assert_not_called()
        assert len(results) == 1
        assert len(prompts) == 1
        assert results[0].task_description == self.TASK
        for m in self.SEG1_MARKERS + self.SEG2_MARKERS:
            assert m in prompts[0]

    def test_enabled_scopes_each_call_to_its_own_subtask_steps(self, monkeypatch):
        """Flag on: the fast pipeline segments too, and each call sees only its own steps."""
        mock_segment, prompts, results = self._run(monkeypatch, enabled=True)

        mock_segment.assert_called_once_with(self.MESSAGES, options=GuidelineRuntime.from_settings())
        assert len(results) == 2
        assert [r.task_description for r in results] == [
            "Locate a configuration file on disk",
            "Read the values a configuration file declares",
        ]

        first, second = prompts
        for m in self.SEG1_MARKERS:
            assert m in first and m not in second
        for m in self.SEG2_MARKERS:
            assert m in second and m not in first


def test_fast_path_skips_a_segment_holding_only_the_elision_marker(monkeypatch):
    """12 steps under max_steps=6, tail_steps=2 put the marker at position 5; a [5,5]
    segment has no step to learn from and must not cost a generation call."""
    from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast
    from altk_evolve.schema.guidelines import SubtaskSegment

    messages = [{"role": "user", "content": "Do the thing"}] + [{"role": "assistant", "content": f"<s{i:02d}>"} for i in range(1, 13)]
    options = GuidelineRuntime(trajectory_max_steps=6, trajectory_tail_steps=2, segmentation_enabled=True)
    segments = [
        SubtaskSegment(generalized_description=f"Phase {a}-{b}", purpose="p", start_step=a, end_step=b) for a, b in [(1, 4), (5, 5), (6, 7)]
    ]
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = json.dumps({"guidelines": []})

    with (
        patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion,
        patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
        patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=segments),
    ):
        results = generate_consistency_guidelines_fast({"trace_id": "t", "messages": messages}, options=options)

    assert [r.task_description for r in results] == ["Phase 1-4", "Phase 6-7"]
    assert mock_completion.call_count == 2


class TestFastPathElisionWithDedupe:
    """The fast path's share of the #350 x #382 interaction: repeated ranges, marker-only
    ranges, the one-pass description and the length gate under elision. 12 steps under
    max_steps=6, tail_steps=2 render real steps 1-4, the marker at position 5, then real
    steps 11-12 at positions 6-7."""

    MESSAGES = [{"role": "user", "content": "Do the thing"}] + [{"role": "assistant", "content": f"<s{i:02d}>"} for i in range(1, 13)]
    OPTIONS = GuidelineRuntime(trajectory_max_steps=6, trajectory_tail_steps=2, segmentation_enabled=True)

    def _run(self, segments, *, options=None):
        """Run the fast pipeline; return (results, generation prompts, segmenter mock)."""
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast
        from altk_evolve.schema.guidelines import SubtaskSegment

        subtasks = [SubtaskSegment(generalized_description=f"Phase {a}-{b}", purpose="p", start_step=a, end_step=b) for a, b in segments]
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})
        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory", return_value=subtasks) as mock_segment,
        ):
            results = generate_consistency_guidelines_fast({"trace_id": "t", "messages": self.MESSAGES}, options=options or self.OPTIONS)
        prompts = [c.kwargs["messages"][-1]["content"] for c in mock_completion.call_args_list]
        return results, prompts, mock_segment

    def test_a_repeated_range_spanning_the_gap_is_generated_once(self):
        results, prompts, _ = self._run([(1, 6), (1, 6), (7, 7)])

        assert [r.task_description for r in results] == ["Phase 1-6", "Phase 7-7"]
        assert len(prompts) == 2
        assert "intermediate step(s) omitted" in prompts[0]

    def test_ranges_differing_only_by_the_marker_are_generated_once(self):
        """[1,4] and [1,5] both cover real steps 1-4; [1,5] only adds the marker at its end."""
        results, prompts, _ = self._run([(1, 4), (1, 5), (6, 7)])

        assert [r.task_description for r in results] == ["Phase 1-4", "Phase 6-7"]
        assert len(prompts) == 2

    def test_a_repeated_marker_only_range_is_dropped(self):
        results, prompts, _ = self._run([(1, 4), (5, 5), (5, 5), (6, 7)])

        assert [r.task_description for r in results] == ["Phase 1-4", "Phase 6-7"]
        assert len(prompts) == 2

    @pytest.mark.parametrize(
        "segments,expected",
        [
            pytest.param([(5, 5), (1, 7)], "Phase 1-7", id="one-usable-range-after-the-marker-filter"),
            pytest.param([(5, 5), (5, 5)], "Do the thing", id="marker-only"),
        ],
    )
    def test_one_pass_description_counts_usable_ranges_after_the_marker_filter(self, segments, expected):
        results, prompts, _ = self._run(segments)

        assert len(prompts) == 1
        assert [r.task_description for r in results] == [expected]

    @pytest.mark.parametrize("max_steps,segmented", [(5, True), (4, False)], ids=["5-real-steps-plus-marker", "4-real-steps-plus-marker"])
    def test_the_length_gate_counts_real_steps_not_the_marker(self, max_steps, segmented):
        """tail_steps=1 renders max_steps real steps in max_steps + 1 positions; the gate
        counts the real steps, as the accurate path's n_scorable_steps does."""
        options = GuidelineRuntime(trajectory_max_steps=max_steps, trajectory_tail_steps=1, segmentation_enabled=True)
        _, prompts, mock_segment = self._run([(1, 2), (3, max_steps + 1)], options=options)

        assert mock_segment.call_count == int(segmented)
        assert len(prompts) == (2 if segmented else 1)


@pytest.mark.unit
class TestPromptExtensionHooks:
    """`extra_analysis_sentence` and `extra_instructions` splice into both pipelines'
    prompts at fixed points; defaults are no-op so the stock output is byte-identical."""

    _SENTINEL_SENTENCE = "SENTINEL ANALYSIS SENTENCE SPLICE."
    _SENTINEL_INSTRUCTIONS = [
        "SENTINEL INSTRUCTION ONE SPLICE.",
        "SENTINEL INSTRUCTION TWO SPLICE.",
    ]

    def _trajectory(self):
        return {
            "trace_id": "ext-hooks",
            "messages": [
                {"role": "user", "content": "do the thing"},
                {"role": "assistant", "content": "step one"},
            ],
        }

    def _run_accurate(self, monkeypatch, *, options):
        import altk_evolve.llm.guidelines.consistency_guidelines as module

        monkeypatch.setattr(module, "resample_trajectory", lambda trajectory, **kwargs: trajectory)
        monkeypatch.setattr(
            module,
            "analyze_consistency",
            lambda trajectory, **kwargs: ({"steps": [{"step_number": 1, "step_uncertainty": 0.4}]}, trajectory),
        )
        response = MagicMock()
        response.choices[0].message.content = json.dumps({"guidelines": []})
        with patch.object(module, "completion", return_value=response) as mock_completion:
            module.generate_consistency_guidelines(self._trajectory(), options=options)
        _, kwargs = mock_completion.call_args
        return kwargs["messages"][-1]["content"]

    def _run_fast(self, monkeypatch, *, options):
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})
        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            generate_consistency_guidelines_fast(self._trajectory(), options=options)
        _, kwargs = mock_completion.call_args
        return kwargs["messages"][-1]["content"]

    @pytest.mark.parametrize("runner", ["_run_accurate", "_run_fast"])
    def test_extra_analysis_sentence_appears_in_analysis_section(self, runner, monkeypatch):
        options = GuidelineRuntime(extra_analysis_sentence=self._SENTINEL_SENTENCE)
        prompt = getattr(self, runner)(monkeypatch, options=options)
        # The sentence lands inside the # Your Analysis block.
        analysis_start = prompt.index("# Your Analysis")
        # Both templates put the sentence immediately after the first analysis sentence,
        # so there's always a next-section marker (# Instructions) further down.
        analysis_end = prompt.index("# Instructions", analysis_start)
        assert self._SENTINEL_SENTENCE in prompt[analysis_start:analysis_end]

    @pytest.mark.parametrize("runner", ["_run_accurate", "_run_fast"])
    def test_extra_instructions_are_numbered_after_stock_items(self, runner, monkeypatch):
        options = GuidelineRuntime(extra_instructions=self._SENTINEL_INSTRUCTIONS)
        prompt = getattr(self, runner)(monkeypatch, options=options)
        # The two extras splice in as items #2 and #3; the stock items that followed shift up.
        assert f"2. {self._SENTINEL_INSTRUCTIONS[0]}" in prompt
        assert f"3. {self._SENTINEL_INSTRUCTIONS[1]}" in prompt
        # Instruction #1 is always the stock lead-in; sentinel strings must not land there.
        assert f"1. {self._SENTINEL_INSTRUCTIONS[0]}" not in prompt
        # Stock items that followed the splice point must be renumbered up — otherwise a
        # revert of `{{ N + (extra_instructions | length) }}` to a hard-coded `N` would
        # leave duplicate items 2 and 3 in the prompt, and this test would still pass.
        # Both templates carry "**Avoid overfitting.**" as the first stock item after the
        # splice point, so with two extras it must land at #4.
        assert "4. **Avoid overfitting.**" in prompt

    @pytest.mark.parametrize("runner", ["_run_accurate", "_run_fast"])
    def test_defaults_produce_no_extension_text(self, runner, monkeypatch):
        prompt = getattr(self, runner)(monkeypatch, options=GuidelineRuntime())
        assert self._SENTINEL_SENTENCE not in prompt
        for sentinel in self._SENTINEL_INSTRUCTIONS:
            assert sentinel not in prompt


@pytest.mark.unit
class TestCallerSuppliedRendererFast:
    """The fast pipeline exposes the same `trajectory_renderer=` seam the accurate path has,
    for callers whose own render differs from parse_openai_agents_trajectory's output."""

    _TRAJECTORY = {
        "trace_id": "fast-renderer",
        "messages": [
            {"role": "user", "content": "do the thing"},
            {"role": "assistant", "content": "reasoning step 0"},
            {"role": "assistant", "content": "reasoning step 1"},
            {"role": "assistant", "content": "reasoning step 2"},
            {"role": "assistant", "content": "reasoning step 3"},
            {"role": "assistant", "content": "reasoning step 4"},
        ],
    }

    def _run(self, monkeypatch, renderer, trajectory=None):
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        # Segmentation ON: a renderer-supplied fast call must still skip segmentation,
        # because segmentation would need per-segment rendering and that is a separate change.
        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", True)

        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": []})

        with (
            patch("altk_evolve.llm.guidelines.segmentation.segment_trajectory") as mock_segment,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            results = generate_consistency_guidelines_fast(trajectory or self._TRAJECTORY, trajectory_renderer=renderer)
        _, kwargs = mock_completion.call_args
        return results, kwargs["messages"][-1]["content"], mock_segment

    def test_the_renderer_output_is_what_the_prompt_embeds(self, monkeypatch):
        results, prompt, _ = self._run(monkeypatch, lambda *a, **k: "RENDERED BY CALLER FAST")
        assert "RENDERED BY CALLER FAST" in prompt
        # The default fast-pipeline renderer's output must be gone, not merely supplemented.
        assert "Agent reasoning" not in prompt
        # One result for the full trajectory, since the renderer path skips segmentation.
        assert len(results) == 1

    def test_the_renderer_is_called_exactly_once(self, monkeypatch):
        calls = []

        def renderer(*args, **kwargs):
            calls.append((args, kwargs))
            return "x"

        self._run(monkeypatch, renderer)
        assert len(calls) == 1

    def test_segmentation_is_skipped_when_a_renderer_is_supplied(self, monkeypatch):
        _, _, mock_segment = self._run(monkeypatch, lambda *a, **k: "RENDERED")
        mock_segment.assert_not_called()

    def test_rules_pass_through_the_renderer_branch(self, monkeypatch):
        """trajectory['rules'] reaches _generate_fast_guideline_result on the
        renderer path too — a message-only renderer would otherwise drop them,
        because the renderer formats messages, not rules."""
        trajectory = {**self._TRAJECTORY, "rules": "Never modify records"}
        _, prompt, _ = self._run(monkeypatch, lambda *a, **k: "RENDERED BODY", trajectory=trajectory)
        # Rules land in their own prompt section, independent of what the renderer produced.
        assert "# Rules and Constraints" in prompt
        assert "Never modify records" in prompt
        # And the renderer's output is still what formats the trajectory itself.
        assert "RENDERED BODY" in prompt

    def test_no_rules_section_without_rules(self, monkeypatch):
        """A trajectory with no rules key must leave the prompt unchanged — the
        default rules=None in _generate_fast_guideline_result handles the absence."""
        _, prompt, _ = self._run(monkeypatch, lambda *a, **k: "RENDERED BODY")
        assert "# Rules and Constraints" not in prompt


@pytest.mark.unit
class TestOutcomeGuidelineCap(_SegmentationFixture):
    """With an outcome, both consistency pipelines cap guidelines as standard generation does:
    at most 3 for a failure and 2 for a success, stated in the prompt and kept on parse.
    Without an outcome nothing is capped. Both prompts carry the quality threshold."""

    @staticmethod
    def _completion(count):
        guideline = {"rationale": "r", "category": "strategy", "trigger": "t", "implementation_steps": []}
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = json.dumps({"guidelines": [{**guideline, "content": f"g{i}"} for i in range(count)]})
        return response

    def _accurate(self, max_guidelines):
        from altk_evolve.llm.guidelines.consistency_guidelines import _generate_guideline_result

        with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=self._completion(5)) as mock_completion:
            result = _generate_guideline_result(
                options=GuidelineRuntime.from_settings(),
                messages=[{"role": "assistant", "content": "s0"}],
                consistency_data={"step_uncertainties": {1: 0.5}},
                task_description="t",
                step_range=None,
                constrained_decoding_supported=False,
                debug_suffix="",
                max_guidelines=max_guidelines,
            )
        return result, mock_completion.call_args.kwargs["messages"][-1]["content"]

    def _fast(self, monkeypatch, outcome=_UNSET):
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", False)
        trajectory = {"messages": [{"role": "user", "content": "Refund"}, {"role": "assistant", "content": "Done."}]}
        if outcome is not _UNSET:
            trajectory["outcome"] = outcome
        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=self._completion(5)) as mock_completion,
            patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
            patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
        ):
            results = generate_consistency_guidelines_fast(trajectory)
        return results, mock_completion.call_args.kwargs["messages"][-1]["content"]

    @pytest.mark.parametrize("cap", [2, 3])
    def test_accurate_caps_and_states_the_limit(self, cap):
        result, prompt = self._accurate(cap)

        assert [g.content for g in result.guidelines] == [f"g{i}" for i in range(cap)]
        assert f"Return at most {cap} guidelines." in prompt

    def test_accurate_without_a_cap_keeps_every_guideline(self):
        result, prompt = self._accurate(None)

        assert len(result.guidelines) == 5
        assert "Return at most" not in prompt

    @pytest.mark.parametrize(("success", "cap"), [(False, 3), (True, 2)])
    def test_fast_caps_by_the_trajectory_outcome(self, monkeypatch, success, cap):
        results, prompt = self._fast(monkeypatch, {"success": success, "failed_checks": [], "detail": None})

        assert [g.content for g in results[0].guidelines] == [f"g{i}" for i in range(cap)]
        assert f"Return at most {cap} guidelines." in prompt

    @pytest.mark.parametrize("outcome", [_UNSET, None])
    def test_fast_without_an_outcome_is_not_capped(self, monkeypatch, outcome):
        results, prompt = self._fast(monkeypatch, outcome)

        assert len(results[0].guidelines) == 5
        assert "Return at most" not in prompt

    @pytest.mark.parametrize(("success", "cap"), [(False, 3), (True, 2), (None, None)])
    def test_accurate_pipeline_passes_the_outcome_cap(self, monkeypatch, success, cap):
        from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines

        monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.segmentation_enabled", False)
        sampled_ir = TestSegmentationFlagAccuratePipeline._make_sampled_ir(self)
        trajectory = {"trace_id": "cap", "messages": self.MESSAGES}
        if success is not None:
            trajectory["outcome"] = {"success": success}
        with (
            patch("altk_evolve.llm.guidelines.consistency_guidelines.resample_trajectory", return_value=sampled_ir),
            patch(
                "altk_evolve.llm.guidelines.consistency_guidelines.analyze_consistency",
                return_value=({"steps": [], "aggregate_trajectory_uncertainty": 0.5}, sampled_ir),
            ),
            patch("altk_evolve.llm.guidelines.consistency_guidelines._generate_guideline_result") as mock_gen,
        ):
            mock_gen.return_value = MagicMock(guidelines=[])
            generate_consistency_guidelines(trajectory)

        assert mock_gen.call_args.kwargs["max_guidelines"] == cap

    def test_both_prompts_carry_the_quality_threshold(self, monkeypatch):
        _, accurate = self._accurate(None)
        _, fast = self._fast(monkeypatch)

        for prompt in (accurate, fast):
            assert "\n# Quality threshold\n" in prompt
            assert "Do not invent a lesson to fill the output." in prompt
            assert "An empty list is a valid and preferred result over low-value guidelines" in prompt
        assert "Always generate at least one guideline" not in fast
        assert "**Generate only what meets the quality threshold below.**" in fast
