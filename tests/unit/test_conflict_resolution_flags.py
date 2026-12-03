"""Conflict-resolution switches, each off by default:

EVOLVE_CONFLICT_RESOLUTION_MAX_TOKENS, _COMPACT_RESPONSE and _SKIP_LLM_FOR_LONE_ADD.
"""

import json
from datetime import datetime
from unittest.mock import Mock, patch

import pytest

from altk_evolve.config.llm import LLMSettings
from altk_evolve.llm.conflict_resolution.conflict_resolution import (
    _GROQ_GPT_OSS_CONFLICT_MAX_TOKENS,
    _conflict_resolution_completion_options,
    get_update_entities_messages,
    resolve_conflicts,
)
from altk_evolve.schema.core import RecordedEntity
from altk_evolve.schema.exceptions import EvolveException

pytestmark = pytest.mark.unit

COMPLETION = "altk_evolve.llm.conflict_resolution.conflict_resolution.completion"


def _settings(**overrides) -> LLMSettings:
    values = {"conflict_resolution_model": "gpt-4o", "custom_llm_provider": "openai", **overrides}
    return LLMSettings(_env_file=None, **values)  # type: ignore[call-arg]


def _reply(entities: list[dict]):
    response = Mock()
    choice = Mock()
    choice.message.content = json.dumps({"entities": entities})
    choice.finish_reason = "stop"
    response.choices = [choice]
    return response


@pytest.fixture
def stored():
    return [RecordedEntity(id="old", type="guideline", content="Roll back a deadlocked transaction first", created_at=datetime.now())]


@pytest.fixture
def incoming():
    return [RecordedEntity(id="new", type="guideline", content="Retry a deadlock at most 3× per transaction", created_at=datetime.now())]


def test_settings_are_off_by_default(monkeypatch):
    for name in ("MAX_TOKENS", "COMPACT_RESPONSE", "SKIP_LLM_FOR_LONE_ADD"):
        monkeypatch.delenv(f"EVOLVE_CONFLICT_RESOLUTION_{name}", raising=False)
    settings = LLMSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.conflict_resolution_max_tokens == 0
    assert settings.conflict_resolution_compact_response is False
    assert settings.conflict_resolution_skip_llm_for_lone_add is False


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("EVOLVE_CONFLICT_RESOLUTION_MAX_TOKENS", "16000")
    monkeypatch.setenv("EVOLVE_CONFLICT_RESOLUTION_COMPACT_RESPONSE", "true")
    settings = LLMSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.conflict_resolution_max_tokens == 16000
    assert settings.conflict_resolution_compact_response is True


def test_a_negative_budget_is_rejected():
    with pytest.raises(ValueError):
        _settings(conflict_resolution_max_tokens=-1)


# --- max_tokens -------------------------------------------------------------------------------


class TestMaxTokens:
    def test_zero_sends_no_budget(self, monkeypatch):
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        assert "max_tokens" not in _conflict_resolution_completion_options(_settings())

    def test_a_set_budget_is_sent(self, monkeypatch):
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        assert _conflict_resolution_completion_options(_settings(conflict_resolution_max_tokens=16000))["max_tokens"] == 16000

    def test_groq_gpt_oss_keeps_its_budget_when_unset(self):
        settings = _settings(conflict_resolution_model="groq/openai/gpt-oss-120b", custom_llm_provider="groq")
        assert _conflict_resolution_completion_options(settings)["max_tokens"] == _GROQ_GPT_OSS_CONFLICT_MAX_TOKENS

    def test_a_set_budget_replaces_the_groq_one(self):
        settings = _settings(
            conflict_resolution_model="groq/openai/gpt-oss-120b", custom_llm_provider="groq", conflict_resolution_max_tokens=20000
        )
        options = _conflict_resolution_completion_options(settings)
        assert options["max_tokens"] == 20000
        assert options["reasoning_effort"] == "low"

    @patch(COMPLETION)
    def test_the_budget_reaches_the_completion_call(self, mock_completion, stored, incoming, monkeypatch):
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        mock_completion.return_value = _reply([{"id": "new", "type": "guideline", "content": "x", "event": "ADD"}])

        resolve_conflicts(stored, incoming, settings=_settings(conflict_resolution_max_tokens=12345))

        assert mock_completion.call_args.kwargs["max_tokens"] == 12345


# --- nothing to resolve -----------------------------------------------------------------------


class TestSkipLoneAdd:
    @patch(COMPLETION)
    def test_on_adds_it_without_a_request(self, mock_completion, incoming):
        incoming[0].metadata = {"task_description": "deadlocks"}

        (update,) = resolve_conflicts([], incoming, settings=_settings(conflict_resolution_skip_llm_for_lone_add=True))

        mock_completion.assert_not_called()
        assert (update.id, update.event, update.content) == ("new", "ADD", "Retry a deadlock at most 3× per transaction")
        assert update.metadata == {"task_description": "deadlocks"}

    @patch(COMPLETION)
    def test_off_still_asks_the_model(self, mock_completion, incoming):
        mock_completion.return_value = _reply([{"id": "new", "type": "guideline", "content": "x", "event": "ADD"}])

        resolve_conflicts([], incoming, settings=_settings())

        mock_completion.assert_called_once()

    @patch(COMPLETION)
    def test_on_with_a_custom_prompt_still_asks_the_model(self, mock_completion, incoming):
        mock_completion.return_value = _reply([{"id": "new", "type": "guideline", "content": "x", "event": "NONE"}])

        resolve_conflicts([], incoming, "Discard everything.", settings=_settings(conflict_resolution_skip_llm_for_lone_add=True))

        mock_completion.assert_called_once()

    @patch(COMPLETION)
    def test_on_with_two_incoming_still_asks_the_model(self, mock_completion, incoming):
        second = RecordedEntity(id="new2", type="guideline", content="Log every deadlock", created_at=datetime.now())
        mock_completion.return_value = _reply(
            [{"id": "new", "type": "guideline", "content": "merged", "event": "ADD", "incoming_ids": ["new", "new2"]}]
        )

        resolve_conflicts([], [*incoming, second], settings=_settings(conflict_resolution_skip_llm_for_lone_add=True))

        mock_completion.assert_called_once()


# --- compact_response -------------------------------------------------------------------------


class TestCompactResponse:
    def test_the_prompt_asks_for_no_old_entity_and_content_only_for_add_and_update(self):
        compact = get_update_entities_messages([], [], compact_response=True)
        full = get_update_entities_messages([], [])

        structure = compact[compact.index("You must return your response") :]
        assert '"old_entity"' not in structure
        assert '# Only if the event is "ADD" or "UPDATE"' in structure
        assert '"old_entity" : "<Old entity content>"' in full

    @patch(COMPLETION)
    def test_the_request_asks_for_a_short_reply(self, mock_completion, stored, incoming):
        mock_completion.return_value = _reply([{"id": "new", "type": "guideline", "content": "x", "event": "ADD"}])

        resolve_conflicts(stored, incoming, settings=_settings(conflict_resolution_compact_response=True))
        compact = mock_completion.call_args.kwargs["messages"][0]["content"]
        resolve_conflicts(stored, incoming, settings=_settings())
        full = mock_completion.call_args.kwargs["messages"][0]["content"]

        assert "never include old_entity" in compact
        assert "never include old_entity" not in full

    @patch(COMPLETION)
    def test_none_and_delete_without_content_take_their_target_content(self, mock_completion, stored, incoming):
        stored = [*stored, RecordedEntity(id="gone", type="guideline", content="Obsolete advice", created_at=datetime.now())]
        mock_completion.return_value = _reply(
            [
                {"id": "old", "type": "guideline", "event": "NONE", "incoming_ids": []},
                {"id": "gone", "type": "guideline", "event": "DELETE", "incoming_ids": ["new"]},
                {"id": "new", "type": "guideline", "event": "NONE"},
            ]
        )

        updates = resolve_conflicts(stored, incoming, settings=_settings(conflict_resolution_compact_response=True))

        assert [(u.id, u.event, u.content) for u in updates] == [
            ("old", "NONE", "Roll back a deadlocked transaction first"),
            ("gone", "DELETE", "Obsolete advice"),
            ("new", "NONE", "Retry a deadlock at most 3× per transaction"),
        ]
        assert mock_completion.call_count == 1

    @pytest.mark.parametrize("event", ["ADD", "UPDATE"])
    @patch(COMPLETION)
    def test_add_and_update_still_need_content(self, mock_completion, event, stored, incoming):
        target = "new" if event == "ADD" else "old"
        mock_completion.return_value = _reply([{"id": target, "type": "guideline", "event": event, "incoming_ids": ["new"]}])

        with pytest.raises(EvolveException):
            resolve_conflicts(stored, incoming, settings=_settings(conflict_resolution_compact_response=True))
        assert mock_completion.call_count == 3

    @patch(COMPLETION)
    def test_off_a_none_without_content_is_rejected_as_before(self, mock_completion, stored, incoming):
        mock_completion.return_value = _reply([{"id": "old", "type": "guideline", "event": "NONE"}])

        with pytest.raises(EvolveException):
            resolve_conflicts(stored, incoming, settings=_settings())
        assert mock_completion.call_count == 3

    @patch(COMPLETION)
    def test_an_unknown_target_is_still_rejected(self, mock_completion, stored, incoming):
        mock_completion.return_value = _reply([{"id": "nowhere", "type": "guideline", "event": "NONE"}])

        with pytest.raises(EvolveException):
            resolve_conflicts(stored, incoming, settings=_settings(conflict_resolution_compact_response=True))
