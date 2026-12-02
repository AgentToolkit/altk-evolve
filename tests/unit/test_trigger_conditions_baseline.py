"""With EVOLVE_TRIGGER_AS_CONDITION off (the default) every prompt renders exactly as before.

tests/data/baseline_prompts holds each prompt as it was on main before conditional guidelines. With
the setting off, the current templates must render byte for byte like those copies, so an "off" run
is the baseline that "on" is compared against.
"""

import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from jinja2 import Environment, Template, meta

from altk_evolve.config.evolve import EvolveConfig
from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.llm.conflict_resolution.conflict_resolution import get_update_entities_messages
from altk_evolve.llm.guidelines.trigger_rule import TRIGGER_MERGE_RULE, TRIGGER_RULE
from altk_evolve.schema.conflict_resolution import SimpleEntity

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("default_trajectory_window")]

BASELINE = Path(__file__).parents[1] / "data" / "baseline_prompts"
PROMPTS = Path(__file__).parents[2] / "altk_evolve" / "llm" / "guidelines" / "prompts"
CONFLICT_PROMPT = Path(__file__).parents[2] / "altk_evolve" / "llm" / "conflict_resolution" / "prompts" / "conflict_resolution.jinja2"


def _config():
    import altk_evolve.config.evolve

    return altk_evolve.config.evolve.evolve_config


# --- The setting ----------------------------------------------------------------------------------


def test_the_setting_is_off_by_default(monkeypatch):
    monkeypatch.delenv("EVOLVE_TRIGGER_AS_CONDITION", raising=False)
    assert EvolveConfig(_env_file=None).trigger_as_condition is False
    assert GuidelineRuntime().trigger_as_condition is False


def test_the_setting_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("EVOLVE_TRIGGER_AS_CONDITION", "true")
    assert EvolveConfig(_env_file=None).trigger_as_condition is True


def test_a_profile_stored_before_the_setting_resolves_with_it_off(monkeypatch):
    from altk_evolve.processing import ProcessingManager, ProcessorRegistry
    from altk_evolve.processing.builtin import GuidelineProcessor

    registry = ProcessorRegistry()
    registry.register(GuidelineProcessor)
    manager = ProcessingManager(registry=registry)
    legacy = manager.validate({"processors": [{"id": "g", "plugin": "evolve.guidelines", "config": {}}]}).manifest()
    del legacy["processors"][0]["config"]["trigger_as_condition"]
    manager.repository.put("legacy_conditional", legacy, expected_revision=0)

    monkeypatch.setattr(_config(), "trigger_as_condition", True)
    config = manager.resolve("legacy_conditional", revision=1).manifest()["processors"][0]["config"]
    assert config["trigger_as_condition"] is False


# --- Each template, rendered with the setting off, equals main's, on every path ------------------
#
# Exhaustive, not sampled. What a template renders depends only on which way each {% if %} goes,
# how many times each {% for %} runs, and the values it inserts. So every variable gets every
# value that can change a branch (missing, empty and set; an outcome that is absent, a success or
# a failure; an empty and a two-item list; each merge style), and the test renders every
# combination of them. Set values are unique markers, so a difference of one space or newline
# anywhere would fail.

TEMPLATES = {
    "default.jinja2": PROMPTS / "generation" / "default.jinja2",
    "environment-grounded.jinja2": PROMPTS / "generation" / "environment-grounded.jinja2",
    "generate_consistency_guidelines.jinja2": PROMPTS / "generate_consistency_guidelines.jinja2",
    "generate_consistency_guidelines_fast.jinja2": PROMPTS / "generate_consistency_guidelines_fast.jinja2",
    "combine_guidelines.jinja2": PROMPTS / "combine_guidelines.jinja2",
    "conflict_resolution.jinja2": CONFLICT_PROMPT,
}
# The variables that carry the rule. Off, the code passes each as an empty string.
CONDITIONAL_VARIABLES = {"trigger_rule", "trigger_merge_rule", "trigger_merge_rule"}


def _branch_values(name: str) -> list:
    """Every value of ``name`` that can send a template down a different path."""
    if name == "outcome":
        return [None, SimpleNamespace(success=True), SimpleNamespace(success=False)]
    if name == "merge_style":
        return ["aggressive", "conservative", "<merge_style>"]
    if name == "clustering_key":
        return ["guideline_text", "task_description"]
    if name in ("failed_checks", "extra_instructions", "task_descriptions"):
        return [[], [f"<{name}-1>", f"<{name}-2>"]]
    if name == "guidelines":

        def guideline(i, steps):
            return {
                "content": f"<c{i}>",
                "rationale": f"<r{i}>",
                "category": f"<k{i}>",
                "trigger": f"<t{i}>",
                "implementation_steps": steps,
            }

        return [[], [guideline(1, []), guideline(2, ["<s1>", "<s2>"])]]
    if name in ("omitted_checks", "num_steps", "target_count"):
        return [0, 7]
    if name in ("constrained_decoding_supported", "segmented"):
        return [False, True]
    if name == "old_entities":
        return ["", "[]", "<old_entities>"]
    return [None, "", f"<{name}>"]


@pytest.mark.parametrize("name", list(TEMPLATES))
def test_every_path_of_each_template_renders_as_on_main(name):
    env = Environment()
    current_source = TEMPLATES[name].read_text(encoding="utf-8")
    baseline_source = (BASELINE / name).read_text(encoding="utf-8")
    variables = sorted(
        (meta.find_undeclared_variables(env.parse(current_source)) | meta.find_undeclared_variables(env.parse(baseline_source)))
        - CONDITIONAL_VARIABLES
    )
    current, baseline = Template(current_source), Template(baseline_source)
    off = {variable: "" for variable in CONDITIONAL_VARIABLES}

    renders = 0
    for combination in itertools.product(*(_branch_values(variable) for variable in variables)):
        values = dict(zip(variables, combination))
        assert current.render(**values, **off) == baseline.render(**values), values
        renders += 1
    assert renders >= 27


def test_every_template_variable_is_covered_by_a_branch_value():
    # A new variable falls back to [None, "", marker]; that is enough for a string, but a list, an
    # object or a number used in a template needs its own entry in _branch_values.
    env = Environment()
    known = {
        "outcome",
        "merge_style",
        "clustering_key",
        "failed_checks",
        "extra_instructions",
        "task_descriptions",
        "guidelines",
        "omitted_checks",
        "num_steps",
        "target_count",
        "constrained_decoding_supported",
        "segmented",
        "old_entities",
    }
    strings = {
        "task_instruction",
        "trajectory_summary",
        "supporting_context",
        "rules_section",
        "detail",
        "extra_analysis_sentence",
        "custom_update_entities_prompt",
        "new_entities",
    }
    for path in TEMPLATES.values():
        variables = meta.find_undeclared_variables(env.parse(path.read_text(encoding="utf-8"))) - CONDITIONAL_VARIABLES
        assert variables <= known | strings, (path.name, sorted(variables - known - strings))


def test_the_conflict_resolution_prompt_renders_as_on_main():
    old = [SimpleEntity(id="1", type="guideline", content="Old content")]
    new = [SimpleEntity(id="2", type="guideline", content="New content")]
    values = {
        "custom_update_entities_prompt": "Custom instructions",
        # The entities exactly as main serialised them: id, type and content, nothing else.
        "old_entities": json.dumps([{"id": "1", "type": "guideline", "content": "Old content"}], indent=4),
        "new_entities": json.dumps([{"id": "2", "type": "guideline", "content": "New content"}], indent=4),
    }
    before = Template((BASELINE / "conflict_resolution.jinja2").read_text(encoding="utf-8")).render(**values)
    assert get_update_entities_messages(old, new, "Custom instructions") == before


# --- The code paths pass no rule with the setting off ----------------------------------------------


def test_off_the_generators_send_no_rule(monkeypatch):
    import altk_evolve.llm.guidelines.guidelines as guidelines

    sent: list[str] = []

    def completion(*, messages, **kwargs):
        sent.append(messages[-1]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"guidelines": []}'), finish_reason="stop")])

    monkeypatch.setattr(guidelines, "completion", completion)
    monkeypatch.setattr(guidelines, "dispatch_llm_pre_call", lambda messages, **kwargs: messages)
    for prompt in ("default", "environment-grounded"):
        guidelines._generate_guidelines_for_segment("t", "1. step", 1, True, options=GuidelineRuntime(guidelines_prompt=prompt))

    from altk_evolve.llm.guidelines.consistency_guidelines import _generate_guideline_result

    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"guidelines": []}'), finish_reason="stop")])
    with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=response) as mock:
        _generate_guideline_result(
            options=GuidelineRuntime(),
            messages=[{"role": "assistant", "content": "s0"}],
            consistency_data={"step_uncertainties": {1: 0.5}},
            task_description="t",
            step_range=None,
            constrained_decoding_supported=False,
            debug_suffix="",
        )
    sent.append(mock.call_args.kwargs["messages"][-1]["content"])

    assert len(sent) == 3
    for prompt in sent:
        assert TRIGGER_RULE not in prompt
        assert "# Conditional guidelines" not in prompt


def test_off_conflict_resolution_of_guidelines_has_no_rule():
    prompt = get_update_entities_messages([], [SimpleEntity(id="2", type="guideline", content="x")])
    assert TRIGGER_MERGE_RULE not in prompt
    assert "Conflicts between guidelines" not in prompt


# --- With the settings off, the agent and conflict resolution get what main sent --------------------


def _stored_guideline(entity_id: str, content: str):
    from datetime import datetime

    from altk_evolve.schema.core import RecordedEntity

    metadata = {"trigger": "the user asks to see the query first", "rationale": "r", "category": "strategy"}
    return RecordedEntity(id=entity_id, type="guideline", content=content, metadata=metadata, created_at=datetime(2025, 1, 1))


def test_off_the_agent_gets_each_guideline_as_its_content_alone():
    from altk_evolve.llm.guidelines.retrieval import GuidelineSelection, format_selection

    selection = GuidelineSelection(core=[_stored_guideline("1", "Core rule.")], retrieved=[_stored_guideline("2", "Retrieved rule.")])
    # The format main renders, line for line.
    assert format_selection(selection) == "\n".join(
        [
            "Guidelines learned from past task attempts (follow these carefully; they address the most common mistakes):",
            "",
            "- Core rule.",
            "",
            "Additional task-specific guidelines retrieved from similar past tasks:",
            "- Retrieved rule.",
        ]
    )


def test_off_the_mcp_tools_list_each_guideline_as_its_content_alone(monkeypatch):
    from unittest.mock import MagicMock

    import altk_evolve.frontend.mcp.mcp_server as mcp_server

    client = MagicMock()
    client.search_entities.return_value = [_stored_guideline("1", "Show the query and wait.")]
    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    monkeypatch.setattr(mcp_server, "_resolve_namespace", lambda namespace_id: "ns")

    assert mcp_server.get_entities_logic("list tables") == "# Guidelines for: list tables\n\n1. Show the query and wait."


def test_off_conflict_resolution_sends_no_trigger(monkeypatch):
    from unittest.mock import Mock

    import altk_evolve.llm.conflict_resolution.conflict_resolution as cr

    response = Mock()
    response.choices = [Mock()]
    response.choices[0].message.content = json.dumps(
        {"entities": [{"id": "1", "type": "guideline", "content": "x", "event": "NONE", "incoming_ids": []}]}
    )
    sent: list[str] = []

    def completion(**kwargs):
        sent.append(kwargs["messages"][0]["content"])
        return response

    monkeypatch.setattr(cr, "completion", completion)
    cr.resolve_conflicts([_stored_guideline("1", "Old rule.")], [_stored_guideline("2", "New rule.")])

    assert '"trigger"' not in sent[0]
    assert "Conflicts between guidelines" not in sent[0]
