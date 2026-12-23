"""react_aw: one token per top-level argument, so jaccard compares the calls' argument sets."""

import pytest

from altk_evolve.llm.guidelines.consistency_analyzer.consistency_metric import get_consistency_by_metric
from altk_evolve.llm.guidelines.consistency_analyzer.sample_preprocessing import parse_react_aw_response


def _params(code: str) -> str:
    return str(parse_react_aw_response(f"Thought.\n\n```python\n{code}\n```")["API_params"])


@pytest.mark.unit
def test_arguments_are_space_separated_tokens_without_inner_whitespace():
    assert _params('x = apis.spotify.search_artists(genre="classical", min_follower_count=22,\n    page_index=0)') == (
        'genre="classical" min_follower_count=22 page_index=0'
    )


@pytest.mark.unit
def test_commas_inside_brackets_and_strings_do_not_split():
    assert _params('apis.a.b(ids=[1, 2, 3], note="x, y", f=g(1, 2))') == 'ids=[1,2,3] note="x,y" f=g(1,2)'


@pytest.mark.unit
def test_no_arguments_and_no_api_call():
    assert _params("apis.supervisor.complete_task()") == ""
    assert parse_react_aw_response("```python\nprint(1)\n```") == {"API_name": "", "API_params": ""}


@pytest.mark.unit
def test_jaccard_gives_partial_credit_for_shared_arguments():
    a = _params('apis.s.f(genre="classical", page_index=0, page_limit=20)')
    b = _params('apis.s.f(genre="classical", page_index=page_index, page_limit=20)')
    consistency, _ = get_consistency_by_metric([a, b], "jaccard")
    assert consistency == pytest.approx(2 / 4)  # 2 shared of 4 distinct arguments
