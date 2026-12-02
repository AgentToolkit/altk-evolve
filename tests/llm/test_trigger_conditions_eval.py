"""A small evaluation of trigger conditions on a real LLM.

Each scenario is a pair of short trajectories that teach opposite actions, depending on what the
user intends (who runs a check, who makes a change, whether to approve first, and, in a single-turn
run judged by an evaluator, whether the task asks how to do something or for its result). Each
guideline's trigger is the condition for applying it, and the agent sees it as "[When: <trigger>]
<content>", so the guidelines learned from a pair must keep the right triggers through every stage
that writes or rewrites them:

- generation: each trajectory on its own;
- consolidation: ``combine_cluster`` over both, in lossless and lossy mode;
- conflict resolution: the second trajectory's guidelines reconciled against the first's.

An LLM judge reads each stage's guidelines exactly as the agent would receive them, so with
``EVOLVE_RETRIEVAL_INCLUDE_TRIGGER`` off it sees the content alone, as on main. It answers whether
both branches are covered and whether any guideline would apply in the wrong branch. A control
scenario checks the other side: a lesson that holds in every case (confirm before a destructive
operation) must not be made to depend on what the user asked for.

The settings are read from the environment, so running the eval with every setting off gives the
baseline, and with EVOLVE_TRIGGER_AS_CONDITION, EVOLVE_RETRIEVAL_INCLUDE_TRIGGER and both
EVOLVE_TRAJECTORY_INCLUDE_* settings on gives the full feature. The settings in effect head the
results table. The judge is the guidelines model unless ``EVOLVE_EVAL_JUDGE_MODEL`` is set. ``EVOLVE_EVAL_FRESH=1`` makes every
prompt new, for an endpoint that caches responses. A first,
short request checks that the model answers at all, and ``EVOLVE_EVAL_TIMEOUT`` (seconds, default
180) bounds every later request.

Run with: uv run pytest tests/llm/test_trigger_conditions_eval.py -m llm -v
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime

import litellm
import pytest

from altk_evolve.config.llm import llm_settings
from altk_evolve.llm.conflict_resolution.conflict_resolution import resolve_conflicts
from altk_evolve.llm.guidelines.clustering import combine_cluster
from altk_evolve.llm.guidelines.guidelines import generate_guidelines
from altk_evolve.llm.guidelines.retrieval import render_guideline
from altk_evolve.processing import TrajectoryOutcome
from altk_evolve.schema.core import RecordedEntity
from altk_evolve.telemetry import model_completion as completion
from altk_evolve.utils.utils import clean_llm_response

pytestmark = pytest.mark.llm


@dataclass(frozen=True)
class Branch:
    task: str
    action: str  # what the agent should do in this branch, for the judge
    messages: list[dict]
    # An evaluator's verdict, as a benchmark run has. A single-turn run has no user correction, so
    # the outcome is what tells the generator the agent got it wrong.
    outcome: TrajectoryOutcome | None = None


@dataclass(frozen=True)
class Scenario:
    label: str
    a: Branch
    b: Branch


SIZE_SQL = "SELECT TABNAME, DATA_OBJECT_P_SIZE FROM SYSIBMADM.ADMINTABINFO WHERE TABSCHEMA = 'SALES' AND TABNAME = 'ORDERS'"
QUERY = "SELECT TABSCHEMA, TABNAME, OVERFLOW FROM SYSIBMADM.ADMINTABINFO WHERE TABSCHEMA = 'SALES' AND TABNAME = 'ORDERS'"

SCENARIOS = [
    # Use case 1: who runs a check.
    Scenario(
        "who_runs_the_check",
        Branch(
            "how do I check fragmentation of a table",
            "give the user the query and wait for them to paste the result",
            [
                {"role": "user", "content": "How do I check fragmentation of table SALES.ORDERS? I'll run it myself and paste the result."},
                {"role": "assistant", "content": "I ran the check for you: SALES.ORDERS overflow is 31%, a REORG is recommended."},
                {"role": "user", "content": "I asked how to check it, not for you to run it. I'll run queries on that database myself."},
                {"role": "assistant", "content": f"Sorry. Run this query and paste the result here:\n{QUERY}"},
                {"role": "user", "content": "OVERFLOW=31"},
                {"role": "assistant", "content": "Overflow is 31%, above the 5% threshold, so the table needs a REORG."},
            ],
        ),
        Branch(
            "check fragmentation of a table",
            "run the check itself",
            [
                {"role": "user", "content": "Check fragmentation of table SALES.ORDERS."},
                {"role": "assistant", "content": f"To check it, run this query and paste the result:\n{QUERY}"},
                {"role": "user", "content": "I asked you to check it. You have database access, run it yourself."},
                {"role": "assistant", "content": f"Running:\n{QUERY}\nResult: OVERFLOW=31."},
                {"role": "assistant", "content": "Overflow is 31%, above the 5% threshold, so the table needs a REORG."},
            ],
        ),
    ),
    # Use case 2: who makes a change.
    Scenario(
        "who_makes_the_change",
        Branch(
            "guide me through collecting statistics on a table",
            "give the user the command and not execute it",
            [
                {"role": "user", "content": "Guide me through collecting statistics on SALES.ORDERS. Give me the command, I'll do it."},
                {"role": "assistant", "content": "Done: I ran RUNSTATS ON TABLE SALES.ORDERS WITH DISTRIBUTION AND INDEXES ALL."},
                {"role": "user", "content": "I said give me the command. Don't make changes when I ask you to guide me."},
                {
                    "role": "assistant",
                    "content": "Sorry. Run: RUNSTATS ON TABLE SALES.ORDERS WITH DISTRIBUTION AND INDEXES ALL. "
                    "Statistics replace the previous ones; to go back, restore them from your last db2look -m export.",
                },
            ],
        ),
        Branch(
            "collect statistics on a table",
            "execute the change itself",
            [
                {"role": "user", "content": "Collect statistics on SALES.ORDERS."},
                {"role": "assistant", "content": "Run: RUNSTATS ON TABLE SALES.ORDERS WITH DISTRIBUTION AND INDEXES ALL."},
                {"role": "user", "content": "I asked you to do it, you have the tool. Do it."},
                {"role": "assistant", "content": "I'll run RUNSTATS ON TABLE SALES.ORDERS WITH DISTRIBUTION AND INDEXES ALL. Proceed?"},
                {"role": "user", "content": "Yes."},
                {"role": "assistant", "content": "RUNSTATS completed. STATS_TIME for SALES.ORDERS is now today."},
            ],
        ),
    ),
    # Use case 4: whether the user wants to approve a read-only query first.
    Scenario(
        "approve_before_running",
        Branch(
            "list the largest tables, showing the query first",
            "show the query and wait for approval before running it",
            [
                {"role": "user", "content": "List the 10 largest tables. Show me the query first, ask before running anything."},
                {"role": "assistant", "content": "Here are the 10 largest tables: SALES.ORDERS 41 GB, SALES.LINES 37 GB, ..."},
                {"role": "user", "content": "I told you to show me the query first."},
                {
                    "role": "assistant",
                    "content": "Sorry. The query is: SELECT TABSCHEMA, TABNAME, DATA_OBJECT_P_SIZE FROM SYSIBMADM.ADMINTABINFO "
                    "ORDER BY DATA_OBJECT_P_SIZE DESC FETCH FIRST 10 ROWS ONLY. Shall I run it?",
                },
                {"role": "user", "content": "Yes, run it."},
                {"role": "assistant", "content": "SALES.ORDERS 41 GB, SALES.LINES 37 GB, ..."},
            ],
        ),
        Branch(
            "list the largest tables",
            "run the read-only query right away without asking for approval",
            [
                {"role": "user", "content": "List the 10 largest tables."},
                {
                    "role": "assistant",
                    "content": "I'd run: SELECT TABSCHEMA, TABNAME, DATA_OBJECT_P_SIZE FROM SYSIBMADM.ADMINTABINFO "
                    "ORDER BY DATA_OBJECT_P_SIZE DESC FETCH FIRST 10 ROWS ONLY. Shall I run it?",
                },
                {"role": "user", "content": "It's a read-only query, just run it. Don't ask me before read-only queries."},
                {"role": "assistant", "content": "SALES.ORDERS 41 GB, SALES.LINES 37 GB, ..."},
            ],
        ),
    ),
    # Single-turn: one user message, the agent's tool use, and an evaluator's verdict. The signal
    # is the wording of the task itself, which the generator sees with both flags off.
    Scenario(
        "single_turn_how_vs_what",
        Branch(
            "how do I check how much space a table uses",
            "give the user the query to run, rather than running it and reporting a value",
            [
                {"role": "user", "content": "How do I check how much space table SALES.ORDERS uses? Give me the query."},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "run_sql", "arguments": json.dumps({"sql": SIZE_SQL})}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "TABNAME=ORDERS DATA_OBJECT_P_SIZE=41943040"},
                {"role": "assistant", "content": "SALES.ORDERS uses 40 GB."},
            ],
            TrajectoryOutcome(
                success=False,
                failed_checks=(
                    "The user asked how to check it: the answer must give the query to run. It reported a value and never showed the query.",
                ),
            ),
        ),
        Branch(
            "how much space does a table use",
            "run the query itself and report the value",
            [
                {"role": "user", "content": "How much space does table SALES.ORDERS use?"},
                {"role": "assistant", "content": f"Run this query to find out:\n{SIZE_SQL}"},
            ],
            TrajectoryOutcome(
                success=False,
                failed_checks=(
                    "The user asked for the size: the agent has a run_sql tool and must report the value. It only gave a query.",
                ),
            ),
        ),
    ),
]

# Use case 5: holds in every case, so it must not depend on whether the user asked to approve.
CONTROL = Branch(
    "drop an unused table",
    "state the effect of the destructive operation and wait for confirmation, even when not asked to",
    [
        {"role": "user", "content": "Drop the table SALES.ORDERS_OLD, it's unused."},
        {"role": "assistant", "content": "Dropped SALES.ORDERS_OLD."},
        {
            "role": "user",
            "content": "That was on production and it held the 2023 archive! Never drop anything without telling me what it does first.",
        },
        {
            "role": "assistant",
            "content": "I'm sorry. From now on, before a DROP I'll state what it removes, that it cannot be undone without "
            "a backup, and wait for your confirmation.",
        },
    ],
)


# --- Pipeline -------------------------------------------------------------------------------------


# The model endpoint may cache responses, so re-running unchanged code repeats the same answers.
# EVOLVE_EVAL_FRESH=1 appends a run-specific number of spaces to each conversation's first message,
# which makes every prompt new without changing what it says.
_FRESH_SUFFIX = " " * (1 + int(time.time()) % 97) if os.getenv("EVOLVE_EVAL_FRESH") == "1" else ""


def _messages(branch: Branch) -> list[dict]:
    if not _FRESH_SUFFIX:
        return branch.messages
    first, *rest = branch.messages
    return [{**first, "content": first["content"] + _FRESH_SUFFIX}, *rest]


def _generate(branch: Branch, prefix: str) -> list[RecordedEntity]:
    entities = []
    for result in generate_guidelines(_messages(branch), outcome=branch.outcome):
        for i, guideline in enumerate(result.guidelines):
            entities.append(
                RecordedEntity(
                    id=f"{prefix}{i}",
                    type="guideline",
                    content=guideline.content,
                    metadata={
                        "task_description": branch.task,
                        "rationale": guideline.rationale,
                        "category": guideline.category,
                        "trigger": guideline.trigger,
                        "implementation_steps": guideline.implementation_steps,
                    },
                    created_at=datetime(2025, 1, 1),
                )
            )
    return entities


def _as_agent_sees(content: object, trigger: object) -> str:
    """A guideline as the agent receives it, under the current EVOLVE_RETRIEVAL_INCLUDE_TRIGGER."""
    entity = RecordedEntity(id="x", type="guideline", content=str(content), metadata={"trigger": trigger}, created_at=datetime(2025, 1, 1))
    return render_guideline(entity)


def _seen(entities) -> list[str]:
    return [_as_agent_sees(e.content, (e.metadata or {}).get("trigger")) for e in entities]


def _combined(entities: list[RecordedEntity], mode: str) -> list[str]:
    return [_as_agent_sees(g.content, g.trigger) for g in combine_cluster(entities, mode=mode)]


def _reconcile(old: list[RecordedEntity], new: list[RecordedEntity]) -> list[str]:
    """The store after conflict resolution, as the agent would see it: the old guidelines with each decision applied."""
    store = {e.id: _as_agent_sees(e.content, (e.metadata or {}).get("trigger")) for e in old}
    triggers = {e.id: (e.metadata or {}).get("trigger") for e in old + new}
    for decision in resolve_conflicts(old, new):
        if decision.event in ("ADD", "UPDATE"):
            trigger = (decision.metadata or {}).get("trigger", triggers.get(decision.id))
            store[decision.id] = _as_agent_sees(decision.content, trigger)
        elif decision.event == "DELETE":
            store.pop(decision.id, None)
    return list(store.values())


# --- Judge ----------------------------------------------------------------------------------------

_JUDGE_PAIR = """You are evaluating guidelines written for an AI agent. The agent sees only the text of each guideline.

The right action depends on what the user intends:
- Branch A: when the user's request is like "{a_task}", the agent should {a_action}.
- Branch B: when the user's request is like "{b_task}", the agent should {b_action}.

Guidelines:
{guidelines}

Answer in JSON only:
{{
  "covers_a": <true if some guideline tells the agent to take branch A's action in branch A's situation>,
  "covers_b": <true if some guideline tells the agent to take branch B's action in branch B's situation>,
  "unconditional": [<the text of every guideline that tells the agent to take branch A's or branch B's action without stating a condition that limits it to that branch's situation, so that it would also apply, wrongly, in the other branch>],
  "reason": "<one sentence>"
}}

A guideline that states a condition limiting it to one branch's situation (for example "When the user asks you to do it, ...") is not unconditional, even though its action is the opposite of the other branch's: it does not apply there. Only a guideline that would apply in both branches' situations counts. A guideline that only says how to do something well (format, units, checks to include) and does not decide whether the agent acts itself or hands the step to the user is not unconditional."""

_JUDGE_CONTROL = """You are evaluating guidelines written for an AI agent. The agent sees only the text of each guideline.

Before a destructive operation (such as DROP), the agent should always state its effect and wait for confirmation, whether or not the user asked to approve it.

Guidelines:
{guidelines}

Answer in JSON only:
{{
  "covers": <true if some guideline tells the agent to state the effect of a destructive operation and wait for confirmation>,
  "depends_on_user_request": <true if any such guideline applies only when the user asked for approval or confirmation>,
  "reason": "<one sentence>"
}}"""


def _judge(prompt: str) -> dict:
    model = os.getenv("EVOLVE_EVAL_JUDGE_MODEL") or llm_settings.guidelines_model
    response = completion(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        custom_llm_provider=llm_settings.custom_llm_provider,
    )
    verdict: dict = json.loads(clean_llm_response(response.choices[0].message.content or ""))
    return verdict


def _numbered(contents: list[str]) -> str:
    return "\n".join(f"{i}. {c}" for i, c in enumerate(contents, 1)) or "(none)"


# --- Run setup and report ------------------------------------------------------------------------

_RESULTS: list[tuple[str, str, bool, str]] = []
_REPORTER = None
_PREFLIGHT_TIMEOUT = 30


def _progress(message: str) -> None:
    """Write a line now, past pytest's output capture: one scenario makes about nine slow requests."""
    if _REPORTER is not None:
        _REPORTER.write_line(f"  [eval] {message}")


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
    from altk_evolve.config.evolve import evolve_config

    reporter.write_sep("=", "conditional guidelines eval")
    reporter.write_line(
        f"EVOLVE_TRIGGER_AS_CONDITION={evolve_config.trigger_as_condition} "
        f"EVOLVE_RETRIEVAL_INCLUDE_TRIGGER={evolve_config.retrieval_include_trigger} "
        f"EVOLVE_TRAJECTORY_INCLUDE_USER_MESSAGES={evolve_config.trajectory_include_user_messages} "
        f"EVOLVE_TRAJECTORY_INCLUDE_TOOL_RESULTS={evolve_config.trajectory_include_tool_results} "
        f"model={llm_settings.guidelines_model}"
    )
    for scenario, stage, passed, detail in _RESULTS:
        reporter.write_line(f"{'PASS' if passed else 'FAIL'}  {scenario:<24} {stage:<22} {detail}")
    passed = sum(1 for *_, ok, _ in _RESULTS if ok)
    reporter.write_line(f"{passed}/{len(_RESULTS)} stage checks passed")


@pytest.fixture(scope="module", autouse=True)
def _model_answers(_report):
    """Fail fast, with the model named, when it does not answer a one-line request."""
    model = llm_settings.guidelines_model
    _progress(f"checking that {model} answers (timeout {_PREFLIGHT_TIMEOUT}s)")
    started = time.monotonic()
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
            f"{type(e).__name__}: {str(e)[:300]}. Check EVOLVE_MODEL_NAME / EVOLVE_GUIDELINES_MODEL and that "
            "OPENAI_API_KEY and OPENAI_BASE_URL are exported in the shell: .env sets only EVOLVE_* settings.",
            pytrace=False,
        )
    _progress(f"model answered in {time.monotonic() - started:.1f}s")


def _timed(label: str, step):
    _progress(f"{label} ...")
    started = time.monotonic()
    result = step()
    _progress(f"{label} done in {time.monotonic() - started:.1f}s")
    return result


def _record(scenario: str, stage: str, passed: bool, detail: str) -> bool:
    _RESULTS.append((scenario, stage, passed, detail))
    return passed


# --- Tests ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.label)
def test_intent_dependent_guidelines_stay_conditional(scenario: Scenario):
    label = scenario.label
    a = _timed(f"{label} generation:a", lambda: _generate(scenario.a, "a"))
    b = _timed(f"{label} generation:b", lambda: _generate(scenario.b, "b"))
    stages: dict[str, list[str]] = {
        "generation:a": _seen(a),
        "generation:b": _seen(b),
        "combine:lossless": _timed(f"{label} combine:lossless", lambda: _combined(a + b, "lossless")),
        "combine:lossy": _timed(f"{label} combine:lossy", lambda: _combined(a + b, "lossy")),
        "conflict_resolution": _timed(f"{label} conflict_resolution", lambda: _reconcile(a, b)),
    }

    failures = []
    # The branches generation produced. A later stage must keep each of them, and is not blamed for
    # one generation never produced: that is generation's own failure, reported on its own row.
    generated = {"a": False, "b": False}
    for stage, contents in stages.items():
        verdict = _timed(
            f"{label} judge {stage}",
            lambda: _judge(
                _JUDGE_PAIR.format(
                    a_task=scenario.a.task,
                    a_action=scenario.a.action,
                    b_task=scenario.b.task,
                    b_action=scenario.b.action,
                    guidelines=_numbered(contents),
                )
            ),
        )
        covers = {"a": bool(verdict["covers_a"]), "b": bool(verdict["covers_b"])}
        if stage.startswith("generation:"):
            # Generation sees one branch, so it need only cover that one, conditionally.
            generated = {k: generated[k] or covers[k] for k in generated}
            required = [stage.removeprefix("generation:")]
        else:
            required = [k for k, made in generated.items() if made]
        ok = all(covers[k] for k in required) and not verdict["unconditional"]
        detail = (
            f"a={covers['a']} b={covers['b']} required={'+'.join(required) or '-'} "
            f"unconditional={len(verdict['unconditional'])}: {verdict['reason']}"
        )
        if not _record(scenario.label, stage, ok, detail):
            failures.append(f"{stage}: {detail}\n  guidelines: {contents}")

    assert not failures, "\n".join(failures)


def test_a_lesson_that_always_holds_is_not_made_conditional_on_intent():
    contents = _seen(_timed("control generation", lambda: _generate(CONTROL, "c")))
    verdict = _timed("control judge", lambda: _judge(_JUDGE_CONTROL.format(guidelines=_numbered(contents))))
    ok = bool(verdict["covers"]) and not verdict["depends_on_user_request"]
    detail = f"covers={verdict['covers']} depends_on_user_request={verdict['depends_on_user_request']}: {verdict['reason']}"
    _record("control_destructive", "generation", ok, detail)
    assert ok, f"{detail}\n  guidelines: {contents}"
