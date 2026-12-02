"""A guideline's trigger as the condition for applying it.

- EVOLVE_TRIGGER_AS_CONDITION: the prompts that write or rewrite guidelines get the rules in
  altk_evolve.llm.guidelines.trigger_rule, and conflict resolution sees each guideline's trigger.
- EVOLVE_RETRIEVAL_INCLUDE_TRIGGER: the agent gets each guideline as "[When: <trigger>] <content>".

test_trigger_conditions_baseline.py checks that with both off every prompt and output is unchanged.
"""

import json
import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from altk_evolve.config.guideline_prompts import SHIPPED_PROMPTS_DIR, available_guidelines_prompts
from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.llm.conflict_resolution.conflict_resolution import get_update_entities_messages, resolve_conflicts
from altk_evolve.llm.guidelines.clustering import combine_cluster
from altk_evolve.llm.guidelines.retrieval import GuidelineSelection, format_selection, render_guideline
from altk_evolve.llm.guidelines.trigger_rule import TRIGGER_MERGE_RULE, TRIGGER_RULE
from altk_evolve.schema.conflict_resolution import SimpleEntity
from altk_evolve.schema.core import RecordedEntity

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("default_trajectory_window")]

ASK_FIRST = "the user asks to see the query before it runs"
RUN_IT = "the user asks for the result and does not ask to approve first"


def _config():
    # Looked up at call time: other tests reload altk_evolve.config.evolve, replacing its config object.
    import altk_evolve.config.evolve

    return altk_evolve.config.evolve.evolve_config


def _response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)), finish_reason="stop")])


def _guideline(entity_id: str, content: str, trigger: str | None) -> RecordedEntity:
    metadata = {"task_description": "list tables", "rationale": "r", "category": "strategy"}
    if trigger is not None:
        metadata["trigger"] = trigger
    return RecordedEntity(id=entity_id, content=content, type="guideline", metadata=metadata, created_at=datetime(2025, 1, 1))


@pytest.fixture
def trigger_as_condition(monkeypatch):
    from altk_evolve.llm.guidelines import clustering

    monkeypatch.setattr(_config(), "trigger_as_condition", True)
    monkeypatch.setattr(clustering.evolve_config, "trigger_as_condition", True)


# --- The rules themselves -------------------------------------------------------------------------


def test_the_generation_rule_states_each_requirement():
    rule = TRIGGER_RULE
    assert '"[When: <trigger>] <content>"' in rule
    assert 'The trigger is the condition itself, without a leading "When"' in rule
    assert "a signal the agent can observe" in rule
    assert "based on what the user asks for, not on the kind of operation or data" in rule
    assert "start it with a verb and repeat no condition" in rule
    assert "Write one guideline per case" in rule
    assert "its trigger excludes the others" in rule
    assert "the agent does the step itself" in rule
    assert "A one-off request is never a general rule" in rule


def test_the_merge_rule_states_each_requirement():
    rule = TRIGGER_MERGE_RULE
    assert "Merge only guidelines whose triggers mean the same thing" in rule
    assert "Keep guidelines with different triggers separate, even when their content is similar or opposite" in rule
    assert "Never broaden it" in rule


def test_the_rules_are_short_and_generic():
    from litellm import token_counter

    for rule in (TRIGGER_RULE, TRIGGER_MERGE_RULE):
        assert token_counter(model="gpt-4o", text=rule) <= 200
        assert not re.search(r"Db2|SQL|RUNSTATS|REORG|SYSIBM|table", rule, re.IGNORECASE)


def test_the_rules_are_shipped_but_not_selectable_as_prompts():
    # pyproject ships **/*.jinja2; the generation directory holds only selectable prompts.
    from altk_evolve.llm.guidelines import trigger_rule

    for name in ("trigger_rule.jinja2", "trigger_merge_rule.jinja2"):
        path = trigger_rule._PROMPTS_DIR / name
        assert path.is_file()
        assert path.parent != SHIPPED_PROMPTS_DIR
    assert not set(available_guidelines_prompts()) & {"trigger_rule", "trigger_merge_rule"}


# --- Generation -----------------------------------------------------------------------------------


def _standard_prompt(monkeypatch, options: GuidelineRuntime) -> str:
    import altk_evolve.llm.guidelines.guidelines as guidelines

    sent: list[str] = []

    def completion(*, messages, **kwargs):
        sent.append(messages[0]["content"])
        return _response({"guidelines": []})

    monkeypatch.setattr(guidelines, "completion", completion)
    monkeypatch.setattr(guidelines, "dispatch_llm_pre_call", lambda messages, **kwargs: messages)
    guidelines._generate_guidelines_for_segment("List tables", "1. ran a query", 1, True, options=options)
    return sent[0]


@pytest.mark.parametrize("prompt", ["default", "environment-grounded"])
def test_every_shipped_generation_prompt_carries_the_rule(monkeypatch, prompt):
    sent = _standard_prompt(monkeypatch, GuidelineRuntime(guidelines_prompt=prompt, trigger_as_condition=True))
    assert sent.count(TRIGGER_RULE) == 1
    # Placed among the instructions, before the quality threshold that filters them.
    assert sent.index(TRIGGER_RULE) < sent.index("# Quality threshold")


def test_a_deployment_prompt_may_use_the_rule_or_leave_it_out(monkeypatch, tmp_path):
    (tmp_path / "plain.jinja2").write_text("{#- Plain. -#}\nPlain, for {{task_instruction}}")
    (tmp_path / "ruled.jinja2").write_text("{#- Ruled. -#}\nRuled, for {{task_instruction}}\n{{ trigger_rule }}")
    monkeypatch.setattr(_config(), "guidelines_prompts_dir", tmp_path)

    plain = _standard_prompt(monkeypatch, GuidelineRuntime(guidelines_prompt="plain", trigger_as_condition=True))
    ruled = _standard_prompt(monkeypatch, GuidelineRuntime(guidelines_prompt="ruled", trigger_as_condition=True))

    assert plain == "Plain, for List tables"
    assert TRIGGER_RULE in ruled


def test_the_accurate_consistency_prompt_carries_the_rule(trigger_as_condition):
    from altk_evolve.llm.guidelines.consistency_guidelines import _generate_guideline_result

    with patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=_response({"guidelines": []})) as mock:
        _generate_guideline_result(
            options=GuidelineRuntime.from_settings(),
            messages=[{"role": "assistant", "content": "s0"}],
            consistency_data={"step_uncertainties": {1: 0.5}},
            task_description="t",
            step_range=None,
            constrained_decoding_supported=False,
            debug_suffix="",
        )
    prompt = mock.call_args.kwargs["messages"][-1]["content"]
    assert prompt.count(TRIGGER_RULE) == 1
    assert prompt.index(TRIGGER_RULE) < prompt.index("**Output Format (JSON):**")


def test_the_fast_consistency_prompt_carries_the_rule(monkeypatch, trigger_as_condition):
    from altk_evolve.llm.guidelines.consistency_guidelines import generate_consistency_guidelines_fast

    monkeypatch.setattr(_config(), "segmentation_enabled", False)
    trajectory = {"messages": [{"role": "user", "content": "List tables"}, {"role": "assistant", "content": "Done."}]}
    with (
        patch("altk_evolve.llm.guidelines.consistency_guidelines.completion", return_value=_response({"guidelines": []})) as mock,
        patch("altk_evolve.llm.guidelines.consistency_guidelines.supports_response_schema", return_value=True),
        patch("altk_evolve.llm.guidelines.consistency_guidelines.get_supported_openai_params", return_value=["response_format"]),
    ):
        generate_consistency_guidelines_fast(trajectory)
    prompt = mock.call_args.kwargs["messages"][-1]["content"]
    assert prompt.count(TRIGGER_RULE) == 1


# --- Consolidation --------------------------------------------------------------------------------


def _combined(guidelines: list[dict]) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = json.dumps({"guidelines": guidelines})
    return response


def _cg(content: str, trigger: str, source_indices: list[int]) -> dict:
    return {"content": content, "rationale": "r", "category": "strategy", "trigger": trigger, "source_indices": source_indices}


@pytest.mark.parametrize("mode", ["lossless", "lossy"])
@patch("altk_evolve.llm.guidelines.clustering.completion")
@patch("altk_evolve.llm.guidelines.clustering.supports_response_schema", return_value=False)
@patch("altk_evolve.llm.guidelines.clustering.get_supported_openai_params", return_value=[])
def test_the_combine_prompt_shows_triggers_and_carries_the_merge_rule(_params, _schema, mock_completion, mode, trigger_as_condition):
    mock_completion.return_value = _combined([_cg("Show the query and wait.", ASK_FIRST, [0]), _cg("Run the query.", RUN_IT, [1])])

    combine_cluster([_guideline("1", "Show the query and wait.", ASK_FIRST), _guideline("2", "Run the query.", RUN_IT)], mode=mode)

    prompt = mock_completion.call_args.kwargs["messages"][0]["content"]
    assert prompt.count(TRIGGER_MERGE_RULE) == 1
    assert f"- **Trigger:** {ASK_FIRST}" in prompt and f"- **Trigger:** {RUN_IT}" in prompt
    if mode == "lossy":
        assert "Merging liberally never merges guidelines whose triggers differ in meaning" in prompt


@patch("altk_evolve.llm.guidelines.clustering.completion")
@patch("altk_evolve.llm.guidelines.clustering.supports_response_schema", return_value=False)
@patch("altk_evolve.llm.guidelines.clustering.get_supported_openai_params", return_value=[])
def test_guidelines_with_different_triggers_stay_separate_with_their_triggers(_params, _schema, mock_completion, trigger_as_condition):
    mock_completion.return_value = _combined([_cg("Show the query and wait.", ASK_FIRST, [0]), _cg("Run the query.", RUN_IT, [1])])

    combined = combine_cluster([_guideline("1", "Show the query and wait.", ASK_FIRST), _guideline("2", "Run the query.", RUN_IT)])

    assert [(g.trigger, g.content) for g in combined] == [(ASK_FIRST, "Show the query and wait."), (RUN_IT, "Run the query.")]


# --- Conflict resolution --------------------------------------------------------------------------


def test_conflict_resolution_of_guidelines_shows_each_trigger_and_carries_the_merge_rule(trigger_as_condition):
    old = SimpleEntity.from_recorded_entities([_guideline("1", "Show the query and wait.", ASK_FIRST)], include_trigger=True)
    new = SimpleEntity.from_recorded_entities([_guideline("2", "Run the query.", RUN_IT)], include_trigger=True)

    prompt = get_update_entities_messages(old, new)

    assert f'"trigger": "{ASK_FIRST}"' in prompt and f'"trigger": "{RUN_IT}"' in prompt
    assert prompt.count(TRIGGER_MERGE_RULE) == 1
    assert "Guidelines whose triggers differ in meaning do not conflict" in prompt
    # Placed before the output contract, which must stay the prompt's last instruction.
    assert prompt.index(TRIGGER_MERGE_RULE) < prompt.index("You must return your response")


def test_conflict_resolution_of_other_entities_has_no_trigger_or_rule(trigger_as_condition):
    fact = RecordedEntity(id="1", type="fact", content="User is an engineer", metadata={"trigger": "x"}, created_at=datetime(2025, 1, 1))
    prompt = get_update_entities_messages(SimpleEntity.from_recorded_entities([fact], include_trigger=True), [])

    assert '"trigger"' not in prompt
    assert "Conflicts between guidelines" not in prompt


def _llm(entities: list[dict]) -> Mock:
    response = Mock()
    response.choices = [Mock()]
    response.choices[0].message.content = json.dumps({"entities": entities})
    return response


@patch("altk_evolve.llm.conflict_resolution.conflict_resolution.completion")
def test_resolve_conflicts_sends_triggers_to_the_model(mock_completion, trigger_as_condition):
    mock_completion.return_value = _llm(
        [
            {"id": "1", "type": "guideline", "content": "Show the query and wait.", "event": "NONE", "incoming_ids": []},
            {"id": "2", "type": "guideline", "content": "Run the query.", "event": "ADD", "incoming_ids": ["2"]},
        ]
    )
    resolve_conflicts([_guideline("1", "Show the query and wait.", ASK_FIRST)], [_guideline("2", "Run the query.", RUN_IT)])

    prompt = mock_completion.call_args.kwargs["messages"][0]["content"]
    assert f'"trigger": "{ASK_FIRST}"' in prompt and f'"trigger": "{RUN_IT}"' in prompt


@patch("altk_evolve.llm.conflict_resolution.conflict_resolution.completion")
def test_an_update_keeps_the_stored_trigger(mock_completion, trigger_as_condition):
    # The rule only lets a guideline be updated by one whose trigger means the same thing, so the
    # stored trigger still describes the merged content; the incoming wording must not replace it.
    merged = "Show the query and wait for approval before running it."
    mock_completion.return_value = _llm(
        [{"id": "1", "type": "guideline", "content": merged, "event": "UPDATE", "old_entity": "Show the query.", "incoming_ids": ["2"]}]
    )
    stored = _guideline("1", "Show the query.", ASK_FIRST)
    incoming = _guideline("2", merged, "the user wants to review queries first")

    [update] = resolve_conflicts([stored], [incoming])

    assert update.event == "UPDATE"
    assert update.metadata["trigger"] == ASK_FIRST


# --- What the agent receives ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "trigger, expected",
    [
        (ASK_FIRST, f"[When: {ASK_FIRST}] Show the query and wait."),
        # Passed verbatim: no prefix stripped, no letter case changed, any language.
        ("When asked for the largest tables.", "[When: When asked for the largest tables.] Show the query and wait."),
        ("Milvus returns an empty result", "[When: Milvus returns an empty result] Show the query and wait."),
        ("użytkownik prosi o pokazanie zapytania", "[When: użytkownik prosi o pokazanie zapytania] Show the query and wait."),
        ("  padded  ", "[When: padded] Show the query and wait."),
        ("  ", "Show the query and wait."),
        (None, "Show the query and wait."),
    ],
)
def test_a_guideline_is_rendered_with_its_trigger_verbatim(trigger, expected):
    assert render_guideline(_guideline("1", "Show the query and wait.", trigger), include_trigger=True) == expected


def test_other_entity_types_are_rendered_as_their_content():
    fact = RecordedEntity(id="1", type="fact", content="User is an engineer", metadata={"trigger": "x"}, created_at=datetime(2025, 1, 1))
    assert render_guideline(fact, include_trigger=True) == "User is an engineer"


def test_the_retrieval_setting_decides_whether_triggers_are_rendered(monkeypatch):
    selection = GuidelineSelection(
        core=[_guideline("1", "Show the query and wait.", ASK_FIRST)], retrieved=[_guideline("2", "Run the query.", RUN_IT)]
    )

    monkeypatch.setattr(_config(), "retrieval_include_trigger", True)
    on = format_selection(selection)
    monkeypatch.setattr(_config(), "retrieval_include_trigger", False)
    off = format_selection(selection)

    assert f"- [When: {ASK_FIRST}] Show the query and wait." in on and f"- [When: {RUN_IT}] Run the query." in on
    assert "- Show the query and wait." in off and "- Run the query." in off and "When" not in off


def test_the_mcp_tools_render_triggers_when_the_setting_is_on(monkeypatch):
    import altk_evolve.frontend.mcp.mcp_server as mcp_server

    client = MagicMock()
    client.search_entities.return_value = [_guideline("1", "Show the query and wait.", ASK_FIRST)]
    monkeypatch.setattr(mcp_server, "get_client", lambda: client)
    monkeypatch.setattr(mcp_server, "_resolve_namespace", lambda namespace_id: "ns")
    monkeypatch.setattr(_config(), "retrieval_include_trigger", True)

    text = mcp_server.get_entities_logic("list tables")

    assert f"1. [When: {ASK_FIRST}] Show the query and wait." in text
