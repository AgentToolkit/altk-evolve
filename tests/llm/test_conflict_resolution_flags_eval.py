"""The conflict-resolution settings of this release, on a real LLM.

Each setting is off by default. The unit tests (tests/unit/test_conflict_resolution_flags.py and
the end of tests/unit/test_reconciliation.py) check the code paths with a mocked reply; these check
what a real model does with them:

- ``EVOLVE_CONFLICT_RESOLUTION_COMPACT_RESPONSE``: the scenarios of
  test_long_conflict_resolution.py that expect NONE or DELETE, run with the setting off and on. On,
  every NONE and DELETE must carry its target's content (filled in, since the model leaves it out).
  Over all scenarios, the compact replies must get the expected events about as often as the full
  ones (at most ``_COMPACT_EXTRA_MISSES`` more scenarios wrong), and use fewer output tokens. A
  single scenario's events are not asserted: some are ambiguous enough that a model answers them
  differently from run to run, with the setting off as well.
- ``EVOLVE_CONFLICT_RESOLUTION_MAX_TOKENS``: a tiny budget must be reported as a cut-off reply
  (finish_reason=length), which shows the budget reaches the provider; a generous one, with the
  compact reply, must cover a large batch.
- ``EVOLVE_CONFLICT_RESOLUTION_KEEP_SOURCE_TASKS``: a guideline learned on one task, merged with a
  duplicate learned on another, through the filesystem backend. On, it keeps both tasks, and
  retrieval by source task still finds it for the first one.

The rows with a setting off are reported as the baseline and not asserted, except where off must
behave as before. ``EVOLVE_EVAL_TIMEOUT`` (seconds, default 180) bounds every request.

Run with: uv run pytest tests/llm/test_conflict_resolution_flags_eval.py -m llm -v
"""

from __future__ import annotations

import importlib.util
import os
from datetime import datetime
from pathlib import Path

import litellm
import pytest

import altk_evolve.llm.conflict_resolution.conflict_resolution as conflict_resolution
from altk_evolve.config.llm import llm_settings
from altk_evolve.llm.conflict_resolution.conflict_resolution import resolve_conflicts
from altk_evolve.schema.core import Entity, RecordedEntity
from altk_evolve.schema.exceptions import EvolveException

pytestmark = pytest.mark.llm


def _load_long_scenarios() -> list[dict]:
    path = Path(__file__).with_name("test_long_conflict_resolution.py")
    spec = importlib.util.spec_from_file_location("_long_conflict_resolution_scenarios", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scenarios: list[dict] = module.CONFLICT_SCENARIOS
    return scenarios


def _expected_events(expected: str | list[str]) -> list[str]:
    return expected if isinstance(expected, list) else [expected]


# The scenarios where the compact reply differs: some decision may be NONE or DELETE.
COMPACT_SCENARIOS = [
    scenario
    for scenario in _load_long_scenarios()
    if any(event in ("NONE", "DELETE") for expected in scenario["expect"].values() for event in _expected_events(expected))
]


def _entity(entity_id: str, content, entity_type: str = "guideline", **metadata) -> RecordedEntity:
    return RecordedEntity(id=entity_id, type=entity_type, content=content, metadata=metadata, created_at=datetime(2025, 1, 1))


def _settings(**update):
    return llm_settings.model_copy(update=update)


# --- Usage capture and report --------------------------------------------------------------------

_RESULTS: list[tuple[str, str, bool | None, str]] = []
_TOKENS: dict[str, int] = {"off": 0, "on": 0}
# The scenarios whose decisions did not match the expected events, per mode.
_MISSES: dict[str, list[str]] = {"off": [], "on": []}
_RUN: list[str] = []
# How many more scenarios the compact replies may get wrong than the full ones, in one run.
_COMPACT_EXTRA_MISSES = max(1, len(COMPACT_SCENARIOS) // 10)
_REPORTER = None


@pytest.fixture
def usage(monkeypatch):
    """The completion tokens and finish reason of every conflict-resolution request in the test."""
    calls: list[tuple[int | None, str]] = []
    original = conflict_resolution.completion

    def recording(*args, **kwargs):
        response = original(*args, **kwargs)
        tokens = getattr(getattr(response, "usage", None), "completion_tokens", None)
        calls.append((tokens if type(tokens) is int else None, str(getattr(response.choices[0], "finish_reason", ""))))
        return response

    monkeypatch.setattr(conflict_resolution, "completion", recording)
    return calls


def _record(label: str, mode: str, passed: bool | None, detail: str) -> bool | None:
    _RESULTS.append((label, mode, passed, detail))
    return passed


@pytest.fixture(scope="module", autouse=True)
def _report(request):
    global _REPORTER
    _REPORTER = request.config.pluginmanager.get_plugin("terminalreporter")
    previous_timeout = litellm.request_timeout
    litellm.request_timeout = float(os.getenv("EVOLVE_EVAL_TIMEOUT", "180"))
    try:
        yield
    finally:
        litellm.request_timeout = previous_timeout
    reporter = _REPORTER
    if reporter is None or not _RESULTS:
        return
    reporter.write_sep("=", "conflict resolution settings eval")
    reporter.write_line(f"conflict resolution model={llm_settings.conflict_resolution_model}")
    for label, mode, passed, detail in _RESULTS:
        status = "INFO" if passed is None else ("PASS" if passed else "FAIL")
        reporter.write_line(f"{status}  {label:<44} {mode:<26} {detail}")
    reporter.write_line(f"compact response, completion tokens: off={_TOKENS['off']} on={_TOKENS['on']}")


# --- EVOLVE_CONFLICT_RESOLUTION_COMPACT_RESPONSE ------------------------------------------------


def _check_decisions(scenario: dict, decisions) -> list[str]:
    by_id = {decision.id: decision for decision in decisions}
    problems = []
    for entity_id, expected in scenario["expect"].items():
        events = _expected_events(expected)
        if entity_id not in by_id:
            problems.append(f"{entity_id}: missing")
        elif by_id[entity_id].event not in events:
            problems.append(f"{entity_id}: {by_id[entity_id].event} not in {events}")
    return problems


@pytest.mark.parametrize("scenario", COMPACT_SCENARIOS, ids=lambda s: s["label"])
def test_a_compact_reply_keeps_the_decisions(scenario, usage):
    label = scenario["label"]
    old, new = scenario["old"], scenario["new"]

    baseline = resolve_conflicts(old, new, settings=_settings(conflict_resolution_compact_response=False))
    baseline_tokens = sum(tokens or 0 for tokens, _ in usage)
    usage.clear()
    _TOKENS["off"] += baseline_tokens
    baseline_problems = _check_decisions(scenario, baseline)
    _RUN.append(label)
    if baseline_problems:
        _MISSES["off"].append(label)
    _record(label, "compact:off", None, f"tokens={baseline_tokens} {'; '.join(baseline_problems) or 'decisions as expected'}")

    compact = resolve_conflicts(old, new, settings=_settings(conflict_resolution_compact_response=True))
    compact_tokens = sum(tokens or 0 for tokens, _ in usage)
    _TOKENS["on"] += compact_tokens
    event_problems = _check_decisions(scenario, compact)
    if event_problems:
        _MISSES["on"].append(label)
    _record(label, "compact:on", None, f"tokens={compact_tokens} {'; '.join(event_problems) or 'decisions as expected'}")

    # A NONE or DELETE keeps or removes its target as it is, so its content is the target's.
    problems = []
    old_by_id = {entity.id: entity for entity in old}
    new_by_id = {entity.id: entity for entity in new}
    for decision in compact:
        if decision.event == "DELETE":
            target = old_by_id.get(decision.id)
        elif decision.event == "NONE":
            target = new_by_id.get(decision.id) or old_by_id.get(decision.id)
        else:
            continue
        if target is not None and decision.content != target.content:
            problems.append(f"{decision.id}: {decision.event} content {decision.content!r} is not its target's")

    ok = not problems
    _record(label, "compact:on content", ok, "; ".join(problems) or "every NONE and DELETE has its target's content")
    assert ok, "\n".join(problems)


def test_compact_replies_get_the_events_about_as_often():
    """Runs after the scenarios above, over their results."""
    if not _RUN:
        pytest.skip("run the compact scenarios first")
    off, on = len(_MISSES["off"]), len(_MISSES["on"])
    ok = on <= off + _COMPACT_EXTRA_MISSES
    detail = f"wrong scenarios of {len(_RUN)}: off={off} {_MISSES['off'] or ''} on={on} {_MISSES['on'] or ''}"
    _record("compact_total_events", "compact:on vs off", ok, detail)
    assert ok, f"{detail}; allowed at most {_COMPACT_EXTRA_MISSES} more with the compact reply"


def test_compact_replies_use_fewer_output_tokens():
    """Runs after the scenarios above, over their totals."""
    if not _TOKENS["off"] or not _TOKENS["on"]:
        pytest.skip("no token usage was reported: run the compact scenarios first, on a provider that reports usage")
    ok = _TOKENS["on"] < _TOKENS["off"]
    _record("compact_total_tokens", "compact:on vs off", ok, f"off={_TOKENS['off']} on={_TOKENS['on']}")
    assert ok, f"the compact replies used {_TOKENS['on']} completion tokens, the full ones {_TOKENS['off']}"


# --- EVOLVE_CONFLICT_RESOLUTION_MAX_TOKENS ------------------------------------------------------

BATCH_OLD = [
    _entity("m1", "Use parameterized queries instead of concatenating SQL strings"),
    _entity("m2", "Check the execution plan before adding an index"),
    _entity("m3", "Run schema migrations inside a transaction"),
]
BATCH_NEW = [
    _entity(f"n{i}", content)
    for i, content in enumerate(
        [
            "Use parameterized queries instead of concatenating SQL strings",
            "Check the execution plan with EXPLAIN before adding an index, and again after",
            "Run CREATE INDEX CONCURRENTLY outside a transaction, not inside a migration transaction",
            "Add a LIMIT to exploratory queries on large tables",
            "Take a backup before any DROP or TRUNCATE on production",
            "Store event times as TIMESTAMP WITH TIME ZONE",
            "Name foreign key columns after the table they reference",
            "Avoid SELECT * in application queries",
            "Delete large numbers of rows in batches of 10,000",
            "Store money as DECIMAL, never as FLOAT",
            "Index every foreign key column",
            "Set a statement timeout for reporting queries",
            "Check replication lag before reading from a replica",
            "Create new databases with UTF-8 encoding",
            "Grant a service account only the privileges it needs",
            "Write a down migration for every up migration",
            "Move rows older than two years to a history table",
            "Run ANALYZE after a bulk load",
            "Never store passwords in plain-text columns",
            "Reuse connections through a connection pool",
        ],
        start=1,
    )
]


def test_a_tiny_budget_is_reported_as_a_cut_off_reply(usage):
    with pytest.raises(EvolveException) as raised:
        resolve_conflicts(BATCH_OLD, BATCH_NEW, settings=_settings(conflict_resolution_max_tokens=32))
    cause = str(raised.value.__cause__)
    finish_reasons = [reason for _, reason in usage]
    ok = "finish_reason=length" in cause
    _record("max_tokens:32", "on", ok, f"finish_reasons={finish_reasons} cause={cause[:120]!r}")
    assert ok, f"the budget did not reach the provider, or the cut-off was not named: {cause}"


def test_a_generous_budget_and_a_compact_reply_cover_a_large_batch(usage):
    settings = _settings(conflict_resolution_max_tokens=16000, conflict_resolution_compact_response=True)
    decisions = resolve_conflicts(BATCH_OLD, BATCH_NEW, settings=settings)
    covered = {decision.id for decision in decisions} | {identifier for decision in decisions for identifier in decision.incoming_ids}
    missing = sorted({entity.id for entity in BATCH_NEW} - covered, key=lambda identifier: int(identifier[1:]))
    tokens = sum(t or 0 for t, _ in usage)
    reasons = [reason for _, reason in usage]
    ok = not missing and "length" not in reasons
    _record("max_tokens:16000+compact", "on", ok, f"tokens={tokens} finish_reasons={reasons} missing={missing or '-'}")
    assert ok, f"incoming entities without a decision: {missing}; finish reasons {reasons}"


# --- EVOLVE_CONFLICT_RESOLUTION_KEEP_SOURCE_TASKS -----------------------------------------------

TASK_A = "Drop the unused table sales.orders_2023 on production"
TASK_B = "Truncate the audit_log table on production"
# The filesystem backend offers a stored entity as a candidate only when the incoming content is
# part of it, so the incoming guideline repeats the stored one's first sentence: a duplicate, which
# conflict resolution merges (UPDATE) or reaffirms (NONE).
INCOMING_GUIDELINE = "Before a DROP or TRUNCATE on production, take a backup of the table and check that the backup completed."
STORED_GUIDELINE = INCOMING_GUIDELINE + " Ask the user to confirm before running the statement, even when they are in a hurry."
DISTRACTOR = Entity(
    type="guideline",
    content="Report column sizes in megabytes with one decimal place.",
    metadata={"task_description": "Drop the unused column legacy_id from sales.orders_2023 on production"},
)


@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
def test_a_merged_guideline_keeps_both_tasks_and_is_still_retrieved_for_the_first(enabled, tmp_path, monkeypatch):
    from altk_evolve.backend.filesystem import FilesystemEntityBackend
    from altk_evolve.config.filesystem import FilesystemSettings
    from altk_evolve.llm.guidelines.retrieval import select_guidelines

    monkeypatch.setattr("altk_evolve.config.evolve.evolve_config.conflict_resolution_keep_source_tasks", enabled)
    backend = FilesystemEntityBackend(FilesystemSettings(data_dir=str(tmp_path)))
    backend.create_namespace("n")
    first = Entity(type="guideline", content=STORED_GUIDELINE, metadata={"task_description": TASK_A})
    backend.update_entities("n", [first, DISTRACTOR], False)

    changes = backend.update_entities("n", [Entity(type="guideline", content=INCOMING_GUIDELINE, metadata={"task_description": TASK_B})])
    events = sorted(change.event for change in changes)
    stored = backend.scan_entities("n")
    guidelines = [entity for entity in stored if entity.content != DISTRACTOR.content]
    merged = guidelines[0] if len(guidelines) == 1 else None
    if merged is None:
        message = (
            f"the model did not merge the duplicate guidelines (events {events}, {len(stored)} stored), so the setting is not exercised"
        )
        _record("keep_source_tasks", "on" if enabled else "off", False if enabled else None, message)
        if enabled:
            pytest.fail(message)
        return

    source_tasks = merged.metadata.get("source_tasks")
    selection = select_guidelines(stored, TASK_A.replace("orders_2023", "orders_2022"), top_k=1, core_support=99)
    retrieved_first = bool(selection.retrieved) and selection.retrieved[0].id == merged.id
    detail = (
        f"events={events} task_description={merged.metadata.get('task_description')!r} "
        f"source_tasks={source_tasks} retrieved_for_task_a={retrieved_first}"
    )
    if not enabled:
        # Off, the metadata is written as before: no source_tasks.
        ok = source_tasks is None
        _record("keep_source_tasks", "off", ok, detail)
        assert ok, detail
        return
    ok = isinstance(source_tasks, list) and TASK_A in source_tasks and TASK_B in source_tasks and retrieved_first
    _record("keep_source_tasks", "on", ok, detail)
    assert ok, detail
