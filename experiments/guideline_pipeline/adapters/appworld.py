"""AppWorld ReAct runs: one record per task, from the runner's own output tree.

A run directory holds ``tasks/<task_id>/logs/environment_io.md`` (the agent's
code and the environment's output, turn by turn) and ``evaluations/<split>.json``
(``{"individual": {"<task_id>": {"success", "difficulty", "failures", ...}}}``). ``--input``
is either a run directory or a parent of run directories. With ``consistency=true`` each
task is read from ``logs/lm_calls.jsonl`` instead, for accurate consistency mining (see
:mod:`.appworld_consistency`).
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from altk_evolve.processing import TrajectoryBatch, TrajectoryOutcome

from experiments.guideline_pipeline.adapters.appworld_consistency import (
    KIND,
    TASK_DESCRIPTION,
    conversation,
    inference_steps,
    read_calls,
)
from experiments.guideline_pipeline.adapters.base import AdapterRecord, option_boolean, option_names
from experiments.guideline_pipeline.adapters.cached_samples import attach_cached_samples, cached_ir_steps
from experiments.guideline_pipeline.adapters.cuga import DETAIL_CHARS, FAIL_TRACE_CHARS, agent_steps, load_task_manifest, verdict

logger = logging.getLogger(__name__)

SOURCE = "appworld"
# How far before the last "Task:" the user's "My name is:" line may start and still be kept.
IDENTITY_WINDOW = 600
# Without that line, the instruction starts this far before "Task:".
TASK_CONTEXT = 200
# An evaluator trace is the failing test's code, then this line, then the assertion message.
# Only an AssertionError with a message fills that last part; otherwise nothing follows the
# line, and the trace must not fall back to the test's code.
_TRACE_SEPARATOR = "\n----------\n"
# Room kept at the end of a cut detail for its "- ... and N more" line.
_OMITTED_ROOM = 32

# The log is split at its "### Environment Interaction N" headers, so a block missing a
# fence cannot swallow the next interaction. Each block is an optional dashes line, a
# ```python fenced action, then a plain fenced observation. An opening fence ends at its
# own line ([ \t]*, not \s*), so an empty block cannot swallow the next fence. The
# observation runs to the block's last fence, so printed Markdown with fences of its
# own is kept whole.
_HEADER = re.compile(r"^### Environment Interaction \d+[ \t]*$", re.MULTILINE)
_INTERACTION = re.compile(
    r"\A\n(?:-+[ \t]*\n)?```python[ \t]*\n(?P<action>.*?)\n```[ \t]*\n\s*```[ \t]*\n(?P<observation>.*)\n```\s*\Z",
    re.DOTALL,
)


@dataclass
class AppWorldAdapter:
    """Yields one AdapterRecord per AppWorld task. Configure with ``--adapter-option KEY=VALUE``.

    Options: task_ids (comma-separated), task_manifest (a JSON file with
    ``task_ids`` or ``tasks[].task_id``, or one ID per line), splits
    (comma-separated; only tasks evaluated in a listed ``evaluations/<split>.json``;
    without it, every task but those in a ``test*`` split),
    model (the agent's model, recorded on the trajectory) and appworld_root (an
    AppWorld checkout or data root whose ``data/tasks/<task_id>/specs.json`` is the
    last instruction source).

    ``consistency=true`` builds records for accurate consistency mining from the agent's
    captured LLM calls (``logs/lm_calls.jsonl``, see :mod:`.appworld_consistency`), with
    resample_model (the model the calls are replayed with; default: the captured model)
    and samples_from (a debug directory of an earlier run whose resamples are reused).
    """

    name: str = "appworld"
    task_ids: frozenset[str] = field(default_factory=frozenset)
    splits: frozenset[str] = field(default_factory=frozenset)
    model: str | None = None
    appworld_root: Path | None = None
    consistency: bool = False
    resample_model: str | None = None
    samples_from: Path | None = None

    def configure(self, options: Mapping[str, str]) -> AppWorldAdapter:
        changes: dict[str, Any] = {}
        task_ids = set(self.task_ids)
        for key, value in options.items():
            if key == "task_ids":
                task_ids.update(option_names(SOURCE, key, value))
            elif key == "task_manifest":
                task_ids.update(load_task_manifest(Path(value)))
            elif key == "splits":
                changes[key] = frozenset(option_names(SOURCE, key, value))
            elif key == "model":
                changes[key] = value or None
            elif key == "appworld_root":
                root = Path(value.strip()).expanduser()
                if not value.strip() or not root.is_dir():  # Path("") is the working directory
                    raise ValueError(f"appworld option appworld_root must be a directory, not {value!r}")
                changes[key] = root
            elif key == "consistency":
                changes[key] = option_boolean(SOURCE, key, value)
            elif key == "resample_model":
                changes[key] = value.strip() or None
            elif key == "samples_from":
                directory = Path(value.strip()).expanduser()
                if not value.strip() or not directory.is_dir():
                    raise ValueError(f"appworld option samples_from must be a directory, not {value!r}")
                changes[key] = directory
            else:
                raise ValueError(
                    f"Unknown appworld option {key!r} (expected task_ids, task_manifest, splits, model, appworld_root, "
                    "consistency, resample_model, samples_from)"
                )
        merged = replace(self, **changes, task_ids=frozenset(task_ids))
        if not merged.consistency and (merged.resample_model or merged.samples_from):
            raise ValueError("appworld options resample_model and samples_from need consistency=true")
        return merged

    def records(self, path: Path) -> Iterator[AdapterRecord]:
        run_dirs = _run_dirs(path)
        if not run_dirs:
            raise ValueError(f"No AppWorld run directory (one containing tasks/) at {path}")
        runs = [(run_dir, _load_evaluations(run_dir)) for run_dir in run_dirs]
        if self.splits:
            found_splits = {split for _, evaluations in runs for split, _ in evaluations.values()}
            if missing := sorted(self.splits - found_splits):
                raise ValueError(f"Splits not found beneath {path}: {missing} (found {sorted(found_splits)})")
        tasks = [
            (run_dir.name, task_dir, evaluations.get(task_dir.name)) for run_dir, evaluations in runs for task_dir in _task_dirs(run_dir)
        ]
        if not self.splits:
            # Guidelines mined from a test split leak into any later evaluation on it, so a
            # test split is mined only when splits= names it.
            test_splits: dict[str, set[str]] = {}
            for run, task_dir, evaluation in tasks:
                if evaluation is not None and evaluation[0].startswith("test") and (not self.task_ids or task_dir.name in self.task_ids):
                    test_splits.setdefault(run, set()).add(evaluation[0])
            for run, splits in test_splits.items():
                logger.warning("skipped test-split tasks in %s (%s); name the split in splits= to mine it", run, ", ".join(sorted(splits)))
        # A task with no evaluation has no known split, so a split filter leaves it out.
        tasks = [task for task in tasks if self._in_splits(task[2])]
        if self.task_ids:
            if missing := sorted(self.task_ids - {task_dir.name for _, task_dir, _ in tasks}):
                in_splits = f" in splits {sorted(self.splits)}" if self.splits else " outside test splits"
                raise ValueError(f"Task IDs not found beneath {path}{in_splits}: {missing}")
            tasks = [task for task in tasks if task[1].name in self.task_ids]
        read = 0
        for run, task_dir, evaluation in tasks:
            if (record := self.task_record(run, task_dir, evaluation)) is not None:
                read += 1
                yield record
        if not read:
            logger.warning("read no AppWorld task beneath %s", path)

    def _in_splits(self, evaluation: tuple[str, dict] | None) -> bool:
        """Whether a task with this (split, entry) is selected: in a listed split, else in any but a test split."""
        if self.splits:
            return evaluation is not None and evaluation[0] in self.splits
        return evaluation is None or not evaluation[0].startswith("test")

    def task_record(self, run: str, task_dir: Path, evaluation: tuple[str, dict] | None) -> AdapterRecord | None:
        """Read one task directory; None (with a warning) for a task that cannot be mined."""
        if self.consistency:
            return self.consistency_record(run, task_dir, evaluation)
        environment_io = task_dir / "logs" / "environment_io.md"
        if not environment_io.exists():
            logger.warning("skipped %s/%s: no logs/environment_io.md", run, task_dir.name)
            return None
        try:
            text = environment_io.read_text()
        except (OSError, ValueError) as exc:  # ValueError: not UTF-8
            logger.warning("skipped %s/%s: cannot read logs/environment_io.md (%s)", run, task_dir.name, exc)
            return None
        if (found := self._instruction(run, task_dir)) is None:
            logger.warning("skipped %s/%s: no task instruction found", run, task_dir.name)
            return None
        instruction, instruction_source = found
        record = self.record(
            run,
            task_dir.name,
            instruction=instruction,
            instruction_source=instruction_source,
            environment_io=text,
            evaluation=evaluation,
        )
        if len(record.messages) < 2:
            logger.warning("skipped %s/%s: no environment interactions in logs/environment_io.md", run, task_dir.name)
            return None
        return record

    def record(
        self,
        run: str,
        task_id: str,
        *,
        instruction: str,
        instruction_source: str,
        environment_io: str,
        evaluation: tuple[str, dict] | None = None,
    ) -> AdapterRecord:
        """Build one record from a task's instruction, its environment_io.md text and its (split, evaluation entry)."""
        split, entry = evaluation if evaluation is not None else (None, {})
        metadata = {
            "run": run,
            "split": split,
            "difficulty": _integer(entry.get("difficulty")),
            "model": self.model,  # also in metadata: the guideline processor stores metadata, not Trajectory.model
            "instruction_source": instruction_source,
        }
        outcome = _outcome(verdict(entry.get("success")), entry, f"{run}/{task_id}")
        content: dict[str, Any] = {
            "messages": [{"role": "user", "content": instruction}, *agent_steps(parse_environment_io(environment_io))],
            "trace_id": task_id,
            "model": self.model,
            "metadata": {key: value for key, value in metadata.items() if value is not None},
            "outcome": outcome,
        }
        # The revision is a digest of exactly what processors see, so a corrected
        # log, evaluation entry or option change is reprocessed; nothing else is.
        plain = {**content, "outcome": None if outcome is None else outcome.model_dump(mode="json")}
        digest = hashlib.sha256(json.dumps(plain, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        batch = TrajectoryBatch(source=SOURCE, conversation_id=f"{run}/{task_id}", batch_id=task_id, revision=digest)
        return AdapterRecord(**content, batch=batch)

    def consistency_record(self, run: str, task_dir: Path, evaluation: tuple[str, dict] | None) -> AdapterRecord | None:
        """A consistency=true record from the task's captured calls; None (with a warning) when it cannot be built."""
        path = task_dir / "logs" / "lm_calls.jsonl"
        if not path.exists():
            logger.warning("skipped %s/%s: no logs/lm_calls.jsonl", run, task_dir.name)
            return None
        try:
            calls = read_calls(path)
            if not calls:
                raise ValueError("no LLM call")
            messages, n_demo = conversation(calls)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("skipped %s/%s: %s", run, task_dir.name, exc)
            return None
        steps = inference_steps(calls, n_demo, self.resample_model)
        if not steps:
            logger.warning("skipped %s/%s: no agent call with a response", run, task_dir.name)
            return None
        reused = None
        if self.samples_from is not None and (cached := cached_ir_steps(self.samples_from, task_dir.name)) is not None:
            reused = attach_cached_samples(steps, cached)
        split, entry = evaluation if evaluation is not None else (None, {})
        model = self.model or calls[0]["input"].get("model")
        task_message = next(m for m in messages if m.get(KIND) == "task")
        metadata = {
            "run": run,
            "split": split,
            "difficulty": _integer(entry.get("difficulty")),
            "model": model,
            "lm_calls": len(calls),
            "instruction": task_message[TASK_DESCRIPTION],
            "reused_samples": reused,
        }
        outcome = _outcome(verdict(entry.get("success")), entry, f"{run}/{task_dir.name}")
        content: dict[str, Any] = {
            "messages": messages,
            "inference_steps": steps,
            "trace_id": task_dir.name,
            "model": model,
            "metadata": {key: value for key, value in metadata.items() if value is not None},
            "outcome": outcome,
        }
        plain = {**content, "outcome": None if outcome is None else outcome.model_dump(mode="json")}
        digest = hashlib.sha256(json.dumps(plain, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        batch = TrajectoryBatch(source=SOURCE, conversation_id=f"{run}/{task_dir.name}", batch_id=task_dir.name, revision=digest)
        return AdapterRecord(**content, batch=batch)

    def _instruction(self, run: str, task_dir: Path) -> tuple[str, str] | None:
        """(instruction, source) from the first source that has it: tips, the first LM prompt, logger.jsonl, specs.json.

        A source that cannot be read (a run killed mid-write leaves a truncated line) is
        reported and the next one is tried, so one bad file never ends the run.
        """
        sources: list[tuple[str, Path, Callable[[Path], str | None]]] = [
            ("tips_subtask", task_dir / "tips_subtask.json", lambda path: _text(_read_json(path).get("task_instruction"))),
            ("lm_calls", task_dir / "logs" / "lm_calls.jsonl", _first_prompt_task),
            ("logger", task_dir / "logs" / "logger.jsonl", _logger_task),
        ]
        if self.appworld_root is not None:
            specs = self.appworld_root / "data" / "tasks" / task_dir.name / "specs.json"
            sources.append(("specs", specs, lambda path: _text(_read_json(path).get("instruction"))))
        for source, path, read in sources:
            if not path.exists():
                continue
            try:
                text = read(path)
            except (OSError, ValueError) as exc:  # ValueError: malformed JSON, a non-object, or not UTF-8
                logger.warning("%s/%s: cannot read %s (%s); trying the next instruction source", run, task_dir.name, path.name, exc)
                continue
            if text is not None:
                return text, source
        return None


def parse_environment_io(text: str) -> list[dict[str, str]]:
    """Each interaction's code and output, as CUGA-shaped action and observation steps."""
    steps: list[dict[str, str]] = []
    for block in _HEADER.split(text)[1:]:
        if (match := _INTERACTION.match(block)) is None:
            continue
        steps.append({"name": "Raw_Assistant_Response", "data": match.group("action")})
        steps.append({"name": "User_output", "data": match.group("observation")})
    return steps


def task_from_prompt(prompt: str) -> str | None:
    """The real task at the end of a prompt that may first carry a preamble, examples and a playbook.

    It starts at the last "Task:", or at the "My name is:" line before it when that is
    within IDENTITY_WINDOW characters (so the user's identity is kept), else
    TASK_CONTEXT characters before it. A prompt with no "Task:" has no task.
    """
    task = prompt.rfind("Task:")
    if task < 0:
        return None
    identity = prompt.rfind("My name is:", 0, task)
    start = identity if identity >= 0 and task - identity <= IDENTITY_WINDOW else max(0, task - TASK_CONTEXT)
    return prompt[start:].strip() or None


def _first_prompt_task(path: Path) -> str | None:
    """The task in the last user message of the first LM call; only that line of the (large) file is read."""
    with path.open() as handle:
        line = next((line for line in handle if line.strip()), None)
    if line is None:
        return None
    call = json.loads(line)
    request = call.get("input") if isinstance(call, dict) else None
    messages = request.get("messages") if isinstance(request, dict) else None
    # Anything but a list has no user message, so the next instruction source is tried.
    users = [
        message
        for message in (messages if isinstance(messages, list) else [])
        if isinstance(message, dict) and message.get("role") == "user"
    ]
    return task_from_prompt(_message_text(users[-1].get("content"))) if users else None


def _logger_task(path: Path) -> str | None:
    """The first non-blank role "task" entry in logger.jsonl."""
    with path.open() as handle:
        for line in handle:
            if line.strip() and isinstance(entry := json.loads(line), dict) and entry.get("role") == "task":
                if text := _text(entry.get("content")):
                    return text
    return None


def _load_evaluations(run_dir: Path) -> dict[str, tuple[str, dict]]:
    """Each evaluated task's split (its evaluations file name) and entry."""
    evaluations: dict[str, tuple[str, dict]] = {}
    for path in sorted((run_dir / "evaluations").glob("*.json")):
        try:
            individual = _read_json(path).get("individual")
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read {path}: {exc}") from exc
        if not isinstance(individual, dict):  # outcomes would silently go missing for every task
            raise ValueError(f"Cannot read {path}: no 'individual' mapping of task IDs to evaluations")
        for task_id, entry in individual.items():
            if task_id in evaluations:
                raise ValueError(f"Task {task_id} is evaluated in both {evaluations[task_id][0]}.json and {path.name} in {run_dir}")
            evaluations[task_id] = (path.stem, entry if isinstance(entry, dict) else {})
    return evaluations


def _run_dirs(path: Path) -> list[Path]:
    """path itself when it is a run, else its child runs; children that are not runs are reported, not silently passed over.

    AppWorld's legacy agents nest runs deeper (``<agent>/<provider>/<model>/<split>``),
    so such a child is named in a warning: pass the run, or its parent, as --input.
    """
    if _is_run_dir(path):
        return [path]
    if not path.is_dir():
        return []
    children, other = [], []
    for child in sorted(path.iterdir()):
        if _is_run_dir(child):
            children.append(child)
        elif child.is_dir():
            other.append(child.name)
    if children and other:
        logger.warning("ignored %s in %s: no tasks/ directory", ", ".join(other), path)
    return children


def _task_dirs(run_dir: Path) -> list[Path]:
    return sorted(child for child in (run_dir / "tasks").iterdir() if child.is_dir())


def _is_run_dir(path: Path) -> bool:
    return (path / "tasks").is_dir()


def _outcome(success: bool | None, entry: dict, task: str) -> TrajectoryOutcome | None:
    """The verdict, and for a failed task each failed requirement with its assertion message."""
    if success is None:
        return None
    if success:
        return TrajectoryOutcome(success=True)
    failed: list[str] = []
    blocks: list[str] = []
    for check in _failures(entry, task):
        # A requirement that is not a string is treated as absent; its message is still kept.
        requirement = " ".join(raw.split()) if isinstance(raw := check.get("requirement"), str) else ""
        message = _assertion(check.get("trace"))
        if requirement:
            failed.append(requirement)
        lines = [f"- {requirement}"] if requirement else []
        if message:
            lines.append(f"  {message}" if requirement else f"- {message}")
        if lines:
            blocks.append("\n".join(lines))
    return TrajectoryOutcome(success=False, failed_checks=tuple(dict.fromkeys(failed)), detail=_detail(blocks))


def _detail(blocks: list[str]) -> str | None:
    """The FAILED checks list within DETAIL_CHARS, cut between checks and ending with how many were left out."""
    if not blocks:
        return None
    detail = "\n".join(["FAILED checks:", *blocks])
    if len(detail) <= DETAIL_CHARS:
        return detail
    kept = ["FAILED checks:"]
    for block in blocks:
        if len("\n".join([*kept, block])) > DETAIL_CHARS - _OMITTED_ROOM:
            break
        kept.append(block)
    return "\n".join([*kept, f"- ... and {len(blocks) - len(kept) + 1} more"])


def _failures(entry: dict, task: str) -> list[dict]:
    """The entry's failed checks: a list, or (as some runners write it) a JSON or Python-repr string of one.

    Anything that does not read as a list is reported and gives no checks, so the task
    keeps its verdict; entries that are not dicts are skipped.
    """
    checks = entry.get("failures")
    if checks is None:
        return []
    if isinstance(checks, str):
        try:
            checks = json.loads(checks)
        except (ValueError, RecursionError):
            try:
                checks = ast.literal_eval(checks)
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                checks = None
    if not isinstance(checks, list):
        logger.warning("%s: cannot read the evaluation's failures; the outcome has no failed checks", task)
        return []
    readable = [check for check in checks if isinstance(check, dict)]
    if len(readable) < len(checks):
        logger.warning("%s: skipped %d of the evaluation's failures that are not objects", task, len(checks) - len(readable))
    return readable


def _assertion(trace: Any) -> str:
    """The assertion message that ends a trace, whitespace-collapsed and bounded.

    A trace with the test's code gives only what follows its last ``----------`` line,
    which may be nothing; one without that line (a bare message) is kept whole.
    """
    if not isinstance(trace, str):
        return ""
    # AppWorld strips each line's trailing whitespace, so a trace with no message ends at the dashes.
    _, separator, message = (trace + "\n").rpartition(_TRACE_SEPARATOR)
    return " ".join((message if separator else trace).split())[:FAIL_TRACE_CHARS]


def _integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _message_text(content: Any) -> str:
    """A chat message's text, whether content is a string or a list of text parts; "" for anything else.

    Nothing else is stringified: the repr of a dict could still contain "Task:".
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def _text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _read_json(path: Path) -> dict:
    with path.open() as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"{path} is not a JSON object")
    return value
