"""The consistency prompts' output rules and the shipped default metric for tool-call arguments."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from altk_evolve.llm.guidelines import consistency_guidelines
from altk_evolve.llm.guidelines.consistency_guidelines import _CONSISTENCY_GUIDELINES_FAST_TEMPLATE, _CONSISTENCY_GUIDELINES_TEMPLATE

pytestmark = pytest.mark.unit

TEMPLATES = {"accurate": _CONSISTENCY_GUIDELINES_TEMPLATE, "fast": _CONSISTENCY_GUIDELINES_FAST_TEMPLATE}
SHIPPED_CONFIG = Path(consistency_guidelines.__file__).parent / "consistency_analyzer" / "agent_config.yaml"


def _render(name: str, constrained: bool) -> str:
    return TEMPLATES[name].render(
        task_instruction="t",
        task_description="t",
        trajectory_summary="s",
        trajectory_slice="s",
        constrained_decoding_supported=constrained,
        extra_instructions=[],
    )


@pytest.mark.parametrize("constrained", [True, False])
@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_both_prompts_allow_no_guideline_and_require_evidence(name: str, constrained: bool):
    prompt = _render(name, constrained)
    assert "emit none otherwise" in prompt
    assert "anchor each guideline in evidence the trajectory actually shows" in prompt
    # The fast prompt used to demand output; neither prompt may again.
    assert "Always generate at least one guideline" not in prompt
    assert "Generate guidelines now" not in prompt


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_the_unconstrained_output_format_says_an_empty_list_is_valid(name: str):
    # Constrained decoding supplies the schema itself, so only the unconstrained render
    # spells out the output format and its closing line.
    assert "an empty guidelines list is valid" in _render(name, constrained=False)
    assert "an empty guidelines list is valid" not in _render(name, constrained=True)


def _shipped_argument_metric() -> str:
    agents = yaml.safe_load(SHIPPED_CONFIG.read_text())["agents"]
    fields = next(agent["fields"] for agent in agents if agent.get("response_type") == "tool_calls")
    return str(next(field["metric"] for field in fields if field["name"] == "function_arguments"))


def test_shipped_config_scores_tool_call_arguments_semantically():
    assert _shipped_argument_metric() == "sbert_small"


def test_shipped_config_sends_tool_call_arguments_to_the_embedding_metric(monkeypatch: pytest.MonkeyPatch):
    """End to end through step scoring with the shipped config: the arguments field reaches
    the sentence-embedding metric (here a stand-in, so no model loads), while the function
    name is still scored with jaccard."""
    from altk_evolve.llm.guidelines.consistency_analyzer import consistency_metric
    from altk_evolve.llm.guidelines.consistency_analyzer.sample_preprocessing import extract_parsed_responses_from_trajectory
    from altk_evolve.llm.guidelines.consistency_analyzer.single_step_consistency import compute_step_consistency

    seen: list[list[str]] = []

    class Embedding:
        def get_consistency_and_distance(self, samples):
            seen.append(list(samples))
            return 0.9, 0.1

    real = consistency_metric.get_metric_instance
    monkeypatch.setattr(consistency_metric, "get_metric_instance", lambda metric: Embedding() if metric == "sbert_small" else real(metric))

    config = yaml.safe_load(SHIPPED_CONFIG.read_text())
    agent = next(a["name"] for a in config["agents"] if a.get("response_type") == "tool_calls")
    calls = [
        [{"function": {"name": "transfer_to_human", "arguments": f'{{"summary": "{text}"}}'}}]
        for text in ("wants a refund", "asks for a refund", "requests a refund")
    ]
    trajectory = {"steps": [{"name": agent, "sampling": {"num_samples": 3, "raw_samples": calls}}]}
    config = {**config, "max_samples": 3}

    trajectory = extract_parsed_responses_from_trajectory(trajectory, config)
    compute_step_consistency(trajectory, config)
    assert any(any("refund" in sample for sample in samples) for samples in seen), "the arguments were not scored by the embedding metric"
    assert not any(any(sample == "transfer_to_human" for sample in samples) for samples in seen), "the function name must stay on jaccard"
