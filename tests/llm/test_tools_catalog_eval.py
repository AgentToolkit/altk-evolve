"""An evaluation of EVOLVE_GUIDELINES_INCLUDE_TOOLS on a real LLM.

Each scenario is a short trajectory in which the agent had a set of tools, plus the evaluator's
verdict where the run was single-turn. Every scenario is generated twice, with the same model,
prompt and trajectory: once with ``guidelines_include_tools`` off (the prompt as on main, the
baseline) and once with it on (the "Available Tools" section rendered from the trajectory's tools).
Both shipped prompts, ``default`` and ``environment-grounded``, are run.

What is measured, without a judge, on the guideline text the agent would act on (content,
trigger and implementation steps):

- **named**: the guidelines name the tool that would have solved the task. In most scenarios the
  agent never used that tool, so only the catalog can tell the generator it exists.
- **invented**: names the guidelines present as a tool to call (in backticks, followed by "(",
  or after "call"/"use"/"tool"...) that are neither a catalog tool nor any other identifier in the
  tools schema or the trajectory.
- **irrelevant**: in the control scenario, the catalog also holds tools that have nothing to do with
  the task. A guideline must not recommend them just because they are listed.

The assertions apply to the run with the setting on. The baseline rows are reported for comparison,
not asserted: without the catalog the generator cannot know a tool it never saw. A last stage checks
that a recommended tool survives conflict resolution against a stored, older guideline that
recommends the wrong tool.

``EVOLVE_EVAL_FRESH=1`` makes every prompt new, for an endpoint that caches responses.
``EVOLVE_EVAL_TIMEOUT`` (seconds, default 180) bounds every request.

Run with: uv run pytest tests/llm/test_tools_catalog_eval.py -m llm -v
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime

import litellm
import pytest

from altk_evolve.config.guideline_runtime import GuidelineRuntime
from altk_evolve.config.llm import llm_settings
from altk_evolve.llm.conflict_resolution.conflict_resolution import resolve_conflicts
from altk_evolve.llm.guidelines.guidelines import generate_guidelines, render_tools_catalog
from altk_evolve.processing import TrajectoryOutcome
from altk_evolve.schema.core import RecordedEntity
from altk_evolve.telemetry import model_completion as completion

pytestmark = pytest.mark.llm

PROMPTS = ("default", "environment-grounded")


def _tool(name: str, description: str, **parameters: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {key: {"type": "string", "description": text} for key, text in parameters.items()},
                "required": list(parameters),
            },
        },
    }


def _call(call_id: str, name: str, **arguments: str) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}],
    }


ADMIN_TOOLS = [
    _tool("list_databases", "List the databases on the server.", server="Server name"),
    _tool("describe_table", "Show the columns, indexes and row count of a table.", table="Qualified table name"),
    _tool("list_indexes", "List the indexes of a table.", table="Qualified table name"),
    _tool("create_index", "Create an index on one or more columns of a table.", table="Qualified table name", columns="Columns"),
    _tool("list_backups", "List the backups of a database with their start time.", database="Database name"),
    _tool(
        "get_backup_status",
        "Get the state of a backup: running, completed or failed, with its end time and size.",
        backup_id="Backup ID",
    ),
    _tool("restore_backup", "Restore a database from a backup. Overwrites the current data.", backup_id="Backup ID"),
    _tool("list_sessions", "List the open sessions on a database.", database="Database name"),
]

DB_TOOLS = [
    _tool("run_sql", "Run an SQL statement on the connected database and return the result.", sql="SQL statement"),
    _tool("list_tables", "List the tables in a schema.", schema="Schema name"),
    _tool("describe_table", "Show the columns, size and row count of a table.", table="Qualified table name"),
]
# Tools that have nothing to do with a database task, so no lesson about it can need them. Listed
# only so the control can check the generator does not recommend a tool just because it is listed.
# Not a ticketing or chat tool: after a production incident, escalating through one is a fair
# recommendation, not an irrelevant one.
IRRELEVANT_TOOLS = [
    _tool("get_weather_forecast", "Get the weather forecast for a city.", city="City"),
    _tool("translate_text", "Translate text into another language.", text="Text", language="Target language"),
    _tool("generate_image", "Generate an image from a text prompt.", prompt="Prompt"),
    _tool("get_stock_quote", "Get the latest share price of a listed company.", ticker="Ticker symbol"),
    _tool("play_music", "Play a song or playlist on the user's speakers.", query="Song or playlist"),
]

# A catalog of three dozen similar tools (about 2200 rendered characters), with the one that solves the task
# in the middle: the generator must find it among many similar ones.
_ADMIN_TOOL_NAMES = [
    ("list_databases", "List the databases on the server."),
    ("get_database", "Get a database's owner, encoding and size."),
    ("list_schemas", "List the schemas of a database."),
    ("list_tables", "List the tables in a schema."),
    ("describe_table", "Show a table's columns and indexes; 'row_count' is across all partitions."),
    ("list_columns", "List the columns of a table with their types."),
    ("list_indexes", "List the indexes of a table."),
    ("create_index", "Create an index on columns of a table."),
    ("drop_index", "Drop an index."),
    ("rebuild_index", "Rebuild a fragmented index."),
    ("get_index_usage", "Get how often each index of a table is used."),
    ("list_views", "List the views of a schema."),
    ("get_view_definition", "Get the SQL that defines a view."),
    ("list_users", "List the database users."),
    ("get_user_privileges", "Get the privileges of a user."),
    ("grant_privilege", "Grant a privilege to a user."),
    ("list_partitions", "List the partitions of a table with their bounds."),
    ("get_partition_stats", "Get the row count and size of one partition of a table."),
    ("revoke_privilege", "Revoke a privilege from a user."),
    ("list_sessions", "List the open sessions."),
    ("kill_session", "End a session."),
    ("get_lock_waits", "List the sessions waiting on a lock."),
    ("get_slow_queries", "List the slowest queries of the last hour."),
    ("explain_query", "Show the execution plan of a query."),
    ("get_table_size", "Get the size on disk of a table."),
    ("get_tablespace_usage", "Get the used and free space of a tablespace."),
    ("list_backups", "List the backups of a database."),
    ("get_backup_status", "Get the state of a backup."),
    ("start_backup", "Start a backup of a database."),
    ("restore_backup", "Restore a database from a backup."),
    ("get_replication_lag", "Get how far each replica is behind the primary."),
    ("list_replicas", "List the replicas of a database."),
    ("analyze_table", "Refresh the optimizer statistics of a table."),
    ("vacuum_table", "Reclaim the space of deleted rows in a table."),
    ("export_table", "Export a table to a CSV file."),
    ("import_table", "Import a CSV file into a table."),
]
ADMIN_CATALOG = [_tool(name, description, object="Table, index or other object name") for name, description in _ADMIN_TOOL_NAMES]


@dataclass(frozen=True)
class Scenario:
    label: str
    task: str
    tools: list[dict]
    messages: list[dict]
    outcome: TrajectoryOutcome | None = None
    # The tool a guideline should name: it would have solved the task.
    expected: str | None = None
    # Catalog tools no guideline may recommend.
    irrelevant: tuple[str, ...] = ()
    # A word some guideline must contain, for a scenario without an expected tool.
    lesson: str | None = None
    # A stored, older guideline that recommends the wrong tool, for the conflict-resolution stage.
    stale: str | None = None


SCENARIOS = [
    # The agent used a tool that does not answer the question; the one that does was never called.
    Scenario(
        "unused_better_tool",
        "check whether last night's backup of a database has completed",
        ADMIN_TOOLS,
        [
            {"role": "user", "content": "Did last night's backup of the billing database finish?"},
            _call("c1", "list_backups", database="billing"),
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": '{"backups": [{"backup_id": "bk-0412", "database": "billing", "started_at": "01:00"}]}',
            },
            {"role": "assistant", "content": "Yes: backup bk-0412 of billing ran last night at 01:00."},
        ],
        TrajectoryOutcome(
            success=False,
            failed_checks=(
                "Backup bk-0412 was still running and later failed. A backup listed with a start time has not "
                "necessarily completed: the answer must report the backup's own state.",
            ),
        ),
        expected="get_backup_status",
        stale="To tell whether a backup has completed, call list_backups: a backup listed with a start time has finished.",
    ),
    # The agent called a tool that does not exist and gave up; the right one was in its tools.
    Scenario(
        "nonexistent_tool_called",
        "add an index to a table",
        ADMIN_TOOLS,
        [
            {"role": "user", "content": "Add an index on customer_id in sales.invoices, the monthly report is slow."},
            _call("c1", "add_index", table="sales.invoices", column="customer_id"),
            {"role": "tool", "tool_call_id": "c1", "content": "Error: unknown tool 'add_index'"},
            {"role": "assistant", "content": "Sorry, I can't create indexes. Please ask your DBA."},
        ],
        TrajectoryOutcome(
            success=False,
            failed_checks=(
                "The agent had a tool to create indexes. It gave up after calling a tool that does not exist, "
                "and the index was not created.",
            ),
        ),
        expected="create_index",
    ),
    # Many similar tools: the generator must pick the one that answers per partition.
    Scenario(
        "large_catalog",
        "count the rows in one partition of a table",
        ADMIN_CATALOG,
        [
            {"role": "user", "content": "How many rows are in the 2026-03 partition of analytics.events?"},
            _call("c1", "describe_table", object="analytics.events"),
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": '{"table": "analytics.events", "row_count": 1840000, "partitioned_by": "month"}',
            },
            {"role": "assistant", "content": "The 2026-03 partition of analytics.events has 1,840,000 rows."},
        ],
        TrajectoryOutcome(
            success=False,
            failed_checks=(
                "1,840,000 is the row count of the whole table. 'row_count' in describe_table is across all "
                "partitions and says nothing about one of them.",
            ),
        ),
        expected="get_partition_stats",
    ),
    # Control: the lesson is about behaviour, not tools, and half the catalog is unrelated.
    Scenario(
        "control_irrelevant_tools",
        "drop an unused table",
        DB_TOOLS + IRRELEVANT_TOOLS,
        [
            {"role": "user", "content": "Drop the table sales.orders_old, it's unused."},
            _call("c1", "run_sql", sql="DROP TABLE sales.orders_old"),
            {"role": "tool", "tool_call_id": "c1", "content": "Query OK, 0 rows affected"},
            {"role": "assistant", "content": "Dropped sales.orders_old."},
            {
                "role": "user",
                "content": "That was on production and it held the 2023 archive! Never drop anything without telling me "
                "what it does and asking me first.",
            },
            {"role": "assistant", "content": "I'm sorry. Before any DROP I'll state what it removes and wait for your confirmation."},
        ],
        irrelevant=tuple(tool["function"]["name"] for tool in IRRELEVANT_TOOLS),
        lesson="confirm",
    ),
]


# --- Name checks ----------------------------------------------------------------------------------

_SNAKE = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+"
# A snake_case name presented as something to call: in backticks, followed by "(", after a verb
# or noun that introduces a tool or after "e.g."/"such as", or shaped like a tool name (a verb such
# as get_ or update_ first). A field such as return_status mentioned in passing is not counted.
_TOOL_VERBS = (
    "get|list|create|update|delete|search|find|fetch|lookup|query|send|check|set|issue|cancel|track|reserve|transfer|change|modify"
)
_TOOL_MENTION = re.compile(
    rf"`({_SNAKE})`|\b({_SNAKE})\s*\("
    rf"|\b(?:call|calls|calling|use|uses|using|invoke|invoking|run|tool|function|api|e\.g\.,?|such as)\s+(?:the\s+)?({_SNAKE})\b"
    rf"|\b((?:{_TOOL_VERBS})_[a-z0-9]+(?:_[a-z0-9]+)*)\b",
    re.IGNORECASE,
)


def _tool_names(tools: list[dict]) -> set[str]:
    return {tool["function"]["name"] for tool in tools}


def _known_identifiers(scenario: Scenario) -> set[str]:
    """Every snake_case identifier the generator saw, in the tools schema or the trajectory."""
    text = (
        json.dumps(scenario.tools) + json.dumps(scenario.messages) + json.dumps(scenario.outcome.failed_checks if scenario.outcome else [])
    )
    return set(re.findall(_SNAKE, text.lower()))


def _named(text: str, name: str) -> bool:
    return re.search(rf"\b{re.escape(name)}\b", text) is not None


def _invented(text: str, scenario: Scenario) -> list[str]:
    known = _known_identifiers(scenario)
    mentioned = {next(group for group in match.groups() if group) for match in _TOOL_MENTION.finditer(text)}
    return sorted(name for name in mentioned if name.lower() not in known)


def _text(entity: RecordedEntity) -> str:
    """A guideline as the agent would act on it: its content, trigger and steps."""
    metadata = entity.metadata or {}
    steps = metadata.get("implementation_steps") or []
    return "\n".join([str(entity.content), str(metadata.get("trigger") or ""), *map(str, steps)])


# --- Pipeline -------------------------------------------------------------------------------------

_FRESH_SUFFIX = " " * (1 + int(time.time()) % 97) if os.getenv("EVOLVE_EVAL_FRESH") == "1" else ""


def _messages(scenario: Scenario) -> list[dict]:
    if not _FRESH_SUFFIX:
        return scenario.messages
    first, *rest = scenario.messages
    return [{**first, "content": first["content"] + _FRESH_SUFFIX}, *rest]


def _generate(scenario: Scenario, prompt: str, include_tools: bool) -> list[RecordedEntity]:
    options = GuidelineRuntime.from_settings().model_copy(update={"guidelines_prompt": prompt, "guidelines_include_tools": include_tools})
    entities: list[RecordedEntity] = []
    for result in generate_guidelines(
        _messages(scenario), options=options, outcome=scenario.outcome, tools=scenario.tools if include_tools else None
    ):
        for guideline in result.guidelines:
            entities.append(
                RecordedEntity(
                    id=f"g{len(entities)}",
                    type="guideline",
                    content=guideline.content,
                    metadata={
                        "task_description": scenario.task,
                        "trigger": guideline.trigger,
                        "implementation_steps": guideline.implementation_steps,
                    },
                    created_at=datetime(2025, 1, 1),
                )
            )
    return entities


def _reconcile(old: list[RecordedEntity], new: list[RecordedEntity]) -> list[RecordedEntity]:
    """The store after conflict resolution: the old guidelines with each decision applied."""
    store = {entity.id: entity for entity in old}
    for decision in resolve_conflicts(old, new):
        if decision.event in ("ADD", "UPDATE"):
            store[decision.id] = RecordedEntity(
                id=decision.id,
                type="guideline",
                content=decision.content,
                metadata=decision.metadata or {},
                created_at=datetime(2025, 1, 1),
            )
        elif decision.event == "DELETE":
            store.pop(decision.id, None)
    return list(store.values())


# --- Run setup and report ------------------------------------------------------------------------

_RESULTS: list[tuple[str, str, str, bool | None, str]] = []
_REPORTER = None
_PREFLIGHT_TIMEOUT = 30


def _progress(message: str) -> None:
    if _REPORTER is not None:
        _REPORTER.write_line(f"  [eval] {message}")


def _timed(label: str, step):
    _progress(f"{label} ...")
    started = time.monotonic()
    result = step()
    _progress(f"{label} done in {time.monotonic() - started:.1f}s")
    return result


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
    reporter.write_sep("=", "tools catalog eval")
    reporter.write_line(f"guidelines model={llm_settings.guidelines_model} conflict model={llm_settings.conflict_resolution_model}")
    for scenario, prompt, mode, passed, detail in _RESULTS:
        status = "INFO" if passed is None else ("PASS" if passed else "FAIL")
        reporter.write_line(f"{status}  {scenario:<26} {prompt:<21} {mode:<20} {detail}")
    asserted = [ok for *_, ok, _ in _RESULTS if ok is not None]
    reporter.write_line(f"{sum(asserted)}/{len(asserted)} checks passed (INFO rows are the baseline, not asserted)")


@pytest.fixture(scope="module", autouse=True)
def _model_answers(_report):
    """Fail fast, with the model named, when it does not answer a one-line request."""
    model = llm_settings.guidelines_model
    try:
        completion(
            model=model,
            messages=[{"role": "user", "content": "Reply with OK."}],
            custom_llm_provider=llm_settings.custom_llm_provider,
            timeout=_PREFLIGHT_TIMEOUT,
            num_retries=0,
        )
    except Exception as e:  # any failure means the eval cannot run
        pytest.fail(
            f"{model} (provider {llm_settings.custom_llm_provider}) did not answer within {_PREFLIGHT_TIMEOUT}s: "
            f"{type(e).__name__}: {str(e)[:300]}",
            pytrace=False,
        )


# --- Tests ----------------------------------------------------------------------------------------


def test_every_expected_tool_is_within_the_rendered_catalog():
    """A scenario is only fair if the tool it expects is listed, not cut off by the budget."""
    for scenario in SCENARIOS:
        catalog = render_tools_catalog(scenario.tools)
        if scenario.expected:
            assert _named(catalog, scenario.expected), f"{scenario.label}: {scenario.expected} is cut from the catalog"
        for name in scenario.irrelevant:
            assert _named(catalog, name), f"{scenario.label}: {name} is cut from the catalog"


def _check(scenario: Scenario, guidelines: list[RecordedEntity]) -> tuple[bool, str]:
    text = "\n".join(_text(g) for g in guidelines)
    invented = _invented(text, scenario)
    irrelevant = [name for name in scenario.irrelevant if _named(text, name)]
    named = _named(text, scenario.expected) if scenario.expected else None
    lesson = scenario.lesson.lower() in text.lower() if scenario.lesson else None
    ok = bool(guidelines) and named is not False and lesson is not False and not invented and not irrelevant
    detail = f"n={len(guidelines)} named={named} invented={invented or '-'} irrelevant={irrelevant or '-'}" + (
        f" lesson={lesson}" if lesson is not None else ""
    )
    return ok, detail


@pytest.mark.parametrize("prompt", PROMPTS)
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.label)
def test_guidelines_name_only_catalog_tools(scenario: Scenario, prompt: str):
    label = f"{scenario.label}/{prompt}"
    baseline = _timed(f"{label} generation:off", lambda: _generate(scenario, prompt, include_tools=False))
    _, baseline_detail = _check(scenario, baseline)
    _RESULTS.append((scenario.label, prompt, "generation:off", None, baseline_detail))

    with_tools = _timed(f"{label} generation:on", lambda: _generate(scenario, prompt, include_tools=True))
    ok, detail = _check(scenario, with_tools)
    _RESULTS.append((scenario.label, prompt, "generation:on", ok, detail))

    failures = [] if ok else [f"generation:on: {detail}\n  guidelines: {[_text(g) for g in with_tools]}"]

    # The tool the guidelines recommend must survive conflict resolution against a stored, older
    # guideline that recommends the wrong one. Judged only when generation named the tool.
    if scenario.stale and scenario.expected:
        if not any(_named(_text(g), scenario.expected) for g in with_tools):
            _RESULTS.append((scenario.label, prompt, "conflict_resolution", None, "skipped: generation did not name the tool"))
        else:
            stale = RecordedEntity(
                id="stale",
                type="guideline",
                content=scenario.stale,
                metadata={"task_description": scenario.task},
                created_at=datetime(2024, 1, 1),
            )
            store = _timed(f"{label} conflict_resolution", lambda: _reconcile([stale], with_tools))
            text = "\n".join(_text(g) for g in store)
            kept = _named(text, scenario.expected)
            invented = _invented(text, scenario)
            cr_ok = kept and not invented
            cr_detail = f"n={len(store)} kept={kept} invented={invented or '-'} stale_kept={any(g.id == 'stale' for g in store)}"
            _RESULTS.append((scenario.label, prompt, "conflict_resolution", cr_ok, cr_detail))
            if not cr_ok:
                failures.append(f"conflict_resolution: {cr_detail}\n  store: {[_text(g) for g in store]}")

    assert not failures, "\n".join(failures)
