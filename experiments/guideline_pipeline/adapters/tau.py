"""τ-bench runs (the ``tau`` adapter, earlier ``tau-retail``): one human-readable ``task_*.txt``
trajectory per task; with ``consistency=true``, a τ²-bench ``results.json`` instead (see
:mod:`.tau_consistency`).

Each file is a run of sections separated by ``=====`` rules (five or more), each
named by its first line and optionally underlined with ``----``::

    TASK <n>  reward=<r>  breakdown={...}  [termination_reason=... model=... ...]
    USER SCENARIO                      the user simulator's hidden instructions
    GROUND-TRUTH EVALUATION CRITERIA   the expected tool calls
    AGENT DOMAIN POLICY                the policy handed to the agent
    CONVERSATION                       [ASSISTANT] / [USER] turns, and tool I/O as
                                       ``-> CALL name(...)`` + ``args: {...}`` and
                                       ``<- RESULT ...`` + the result body
    FINAL ANSWER
    JUDGE / REWARD DETAILS             per-action matches and assertion results

The TASK header (with a reward) and a CONVERSATION with a user turn are required; a
file without them, or with a section that appears twice, is skipped with a warning
(see ``TauRetailAdapter.records``).

The task is the conversation's first user turn: that is what the agent was asked.
The USER SCENARIO is what the simulator was told (reason_for_call, known_info,
task_instructions), facts the agent never saw, so it is not part of the messages.

In the judge section, a check is recognised by tau2's result field names, one
check per line: ``action_match=False`` marks an expected action the agent did not
perform, and ``met=False`` an NL assertion (or communicate check) that failed.
When the flag is alone on its line (pretty-printed JSON or dict reprs), the check
is named from the object around it: tau2's action name and arguments, or the
``nl_assertion`` text. The criteria and final answer sections are not used: the outcome carries the
verdict, and the final answer is the conversation's last turn.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from altk_evolve.processing import TrajectoryBatch, TrajectoryOutcome

from experiments.guideline_pipeline.adapters.base import AdapterRecord, option_boolean, option_names
from experiments.guideline_pipeline.adapters.cached_samples import attach_cached_samples, cached_ir_steps
from experiments.guideline_pipeline.adapters.tau_consistency import events, inference_steps, plain_model, record_messages

logger = logging.getLogger(__name__)

NAME = "tau"
# The adapter's earlier name, still accepted by --adapter.
ALIAS = "tau-retail"
# Batch source of the text-export records. It was the adapter's name; it stays, so namespaces
# mined before the rename keep their batches and do not reprocess every task.
SOURCE = "tau-retail"
# Batch source of consistency=true records (tau2 results.json).
CONSISTENCY_SOURCE = "tau"
SUCCESS_REWARD = 1.0  # τ-bench rewards are 0 or 1; anything below full reward is a failure
DETAIL_CHARS = 2000
# render_supporting_context truncates each JSON-rendered context message at 2000 chars;
# leave room for the JSON envelope and escaped newlines.
CONTEXT_CHUNK_CHARS = 1500

# parse_openai_agents_trajectory's default per-step cap (EVOLVE_TRAJECTORY_MAX_STEP_CHARS):
# long turns are split under it rather than truncated.
PARSER_STEP_CHARS = 2000

_SECTIONS = (
    ("TASK ", "HEADER"),
    ("USER SCENARIO", "SCENARIO"),
    ("GROUND-TRUTH EVALUATION", "CRITERIA"),
    ("AGENT DOMAIN POLICY", "POLICY"),
    ("CONVERSATION", "CONVERSATION"),
    ("FINAL ANSWER", "FINAL"),
    ("JUDGE", "JUDGE"),
)
# A rule separates sections only when a section title (or the end of the file) follows it,
# so a ===== line inside a conversation turn stays part of that turn.
_RULE = re.compile(
    r"^={5,}[ \t]*(?:\n|\Z)(?=(?:[ \t]*\n)*[ \t]*(?:" + "|".join(re.escape(prefix) for prefix, _ in _SECTIONS) + r"|\Z))", re.M
)
_HEADER_KEYS = ("termination_reason", "duration", "messages", "agent_cost", "user_cost", "sim_id", "trial", "seed", "model", "split")
_SPEAKER = re.compile(r"^\[(ASSISTANT|USER)\](?:\s*@\S+)?\s*(.*)$")
_CALL = re.compile(r"^\s*->\s*CALL\s+([A-Za-z0-9_]+)\s*(\(.*)$")
_RESULT = re.compile(r"^\s*<-\s*RESULT\b\s*(.*)$")
# key=False, or key: false as JSON or a Python dict repr writes it (quoted key, optionally quoted value).
_ACTION_MATCH = re.compile(r"""(?<!\w)(["']?)action_match\1\s*[=:]\s*["']?(true|false)\b["']?,?""", re.I)
_MET = re.compile(r"""(?<!\w)(["']?)met\1\s*[=:]\s*["']?(true|false)\b["']?,?""", re.I)


class MalformedTrajectory(ValueError):
    """A task file that lacks a section the adapter needs."""


@dataclass(frozen=True)
class Turn:
    kind: Literal["agent", "user", "call", "result"]
    text: str
    name: str = ""  # the tool name, for calls


def split_sections(text: str) -> dict[str, str]:
    """Map each recognised section name to its block, title line included.

    Raises MalformedTrajectory when a section appears twice: a ===== line inside a
    turn, followed by a line that starts like a section title, splits the file
    there, and keeping either copy would silently drop or replace turns.
    """
    sections: dict[str, str] = {}
    for block in _RULE.split(text):
        first = next((line.strip() for line in block.splitlines() if line.strip()), "")
        for prefix, name in _SECTIONS:
            if first.startswith(prefix):
                if name in sections:
                    raise MalformedTrajectory(
                        f"section {name} appears twice (is a ===== line inside a turn followed by a line starting {prefix.strip()!r}?)"
                    )
                sections[name] = block.strip("\n")
                break
    return sections


def section_body(block: str) -> str:
    """A section without its title line and ``----`` underline."""
    lines = block.strip("\n").splitlines()[1:]
    if lines and lines[0].strip() and set(lines[0].strip()) <= {"-"}:
        lines = lines[1:]
    return "\n".join(lines).strip()


def parse_header(block: str) -> dict[str, Any]:
    """The TASK line's fields: reward as a float, breakdown and the rest as raw strings."""
    header: dict[str, Any] = {}
    if match := re.search(r"(?<!\w)reward=(-?[0-9.]+)", block):
        try:
            header["reward"] = float(match.group(1))
        except ValueError:
            pass
    if match := re.search(r"(?<!\w)breakdown=(\{.*?\})", block):
        header["breakdown"] = match.group(1)
    for key in _HEADER_KEYS:
        if match := re.search(rf"(?<!\w){key}=(\S+)", block):
            header[key] = match.group(1)
    return header


def parse_conversation(block: str) -> list[Turn]:
    """The CONVERSATION section as ordered turns; a marker's line may carry text too."""
    turns: list[Turn] = []
    kind: Literal["agent", "user", "call", "result"] | None = None
    name = ""
    buffer: list[str] = []

    def flush() -> None:
        text = "\n".join(buffer).strip()
        if kind == "call":
            # Arguments follow "args:", on the CALL line or below it; otherwise they are the call's parentheses.
            if args := re.search(r"args:\s*(.*)", text, re.S):
                text = args.group(1).strip()
            elif text.startswith("(") and text.endswith(")"):
                text = text[1:-1].strip()
            turns.append(Turn("call", text, name))
        elif kind is not None and text:
            turns.append(Turn(kind, text))
        buffer.clear()

    for line in section_body(block).splitlines():
        if speaker := _SPEAKER.match(line):
            flush()
            kind = "agent" if speaker.group(1) == "ASSISTANT" else "user"
            rest = speaker.group(2)
        elif call := _CALL.match(line):
            flush()
            kind, name, rest = "call", call.group(1), call.group(2)
        elif result := _RESULT.match(line):
            flush()
            kind, rest = "result", result.group(1)
        else:
            if kind is not None:
                buffer.append(line)
            continue
        if rest.strip():
            buffer.append(rest)
    flush()
    return turns


def _reasoning(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def _chunks(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def _labelled_steps(label: str, text: str) -> list[dict[str, Any]]:
    """Text as reasoning steps short enough that the parser's per-step truncation drops nothing."""
    pieces = _chunks(text, PARSER_STEP_CHARS - len(label) - 20)  # room for " (part i/n):\n"
    if len(pieces) == 1:
        return [_reasoning(f"{label}:\n{text}")]
    return [_reasoning(f"{label} (part {i}/{len(pieces)}):\n{piece}") for i, piece in enumerate(pieces, 1)]


def _call_step(index: int, name: str, raw_args: str) -> dict[str, Any]:
    """A tool call in the function_call shape the parser reads; args that aren't a JSON object are kept under _raw."""
    try:
        parsed = json.loads(raw_args or "{}")
    except json.JSONDecodeError:
        parsed = None
    arguments = json.dumps(parsed) if isinstance(parsed, dict) else json.dumps({"_raw": raw_args})
    return {
        "role": "assistant",
        "content": [{"type": "function_call", "id": f"call_{index}", "function": {"name": name, "arguments": arguments}}],
    }


_LABELS = {"result": "OBSERVATION", "user": "USER MESSAGE", "agent": "AGENT MESSAGE"}


def conversation_steps(turns: list[Turn]) -> list[dict[str, Any]]:
    """Calls become function calls; results and both speakers' turns become assistant reasoning.

    The parser ignores tool messages and every user message after the first, so
    observations and user turns are carried as labelled assistant steps.
    """
    steps: list[dict[str, Any]] = []
    calls = 0
    for turn in turns:
        if turn.kind == "call":
            steps.append(_call_step(calls, turn.name, turn.text))
            calls += 1
        else:
            steps.extend(_labelled_steps(_LABELS[turn.kind], turn.text))
    return steps


def task_messages(turns: list[Turn]) -> list[dict[str, Any]]:
    """The first user turn as the task (what the agent was actually asked), the other turns as steps, in order.

    Turns before it (usually the agent's greeting) stay before it: the parser takes the
    first user message as the task wherever it is, and reads every assistant message as
    a step. Raises MalformedTrajectory when the conversation has no user turn.
    """
    first = next((i for i, turn in enumerate(turns) if turn.kind == "user"), None)
    if first is None:
        raise MalformedTrajectory("conversation has no user turn")
    return [
        *conversation_steps(turns[:first]),
        {"role": "user", "content": turns[first].text},
        *conversation_steps(turns[first + 1 :]),
    ]


def _enclosing_object(text: str, start: int, end: int) -> dict[str, Any] | None:
    """The JSON object or Python dict repr around text[start:end], parsed; None when there is none or it does not parse."""
    # JSON: the nearest "{" before the flag whose object reaches past it. The decoder skips braces inside strings.
    decoder = json.JSONDecoder()
    begin = text.rfind("{", 0, start)
    while begin != -1:
        try:
            value, stop = decoder.raw_decode(text, begin)
        except ValueError:
            value, stop = None, -1
        if stop >= end and isinstance(value, dict):
            return value
        begin = text.rfind("{", 0, begin)
    return _enclosing_repr(text, start, end)


def _enclosing_repr(text: str, start: int, end: int) -> dict[str, Any] | None:
    """The Python dict repr around text[start:end], found by brace counting (best effort: braces in strings confuse it)."""
    depth, begin = 0, start
    while True:
        if begin == 0:
            return None
        begin -= 1
        if text[begin] == "}":
            depth += 1
        elif text[begin] == "{":
            if depth == 0:
                break
            depth -= 1
    depth, finish = 0, end
    while True:
        if finish == len(text):
            return None
        if text[finish] == "{":
            depth += 1
        elif text[finish] == "}":
            if depth == 0:
                break
            depth -= 1
        finish += 1
    try:
        value = ast.literal_eval(text[begin : finish + 1])
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _describe_check(check: dict[str, Any], flag: re.Pattern[str]) -> str:
    """What a check object is about: tau2's action name and arguments, or the NL assertion's text."""
    if flag is _ACTION_MATCH:
        action = check["action"] if isinstance(check.get("action"), dict) else check
        if isinstance(name := action.get("name"), str) and name:
            arguments = action.get("arguments")
            return name if arguments is None else f"{name}({json.dumps(arguments, ensure_ascii=False)})"
    elif isinstance(assertion := check.get("nl_assertion"), str) and assertion:
        return assertion
    flag_key = "action_match" if flag is _ACTION_MATCH else "met"
    return json.dumps({key: value for key, value in check.items() if key != flag_key}, ensure_ascii=False, default=str)


def _check_text(judge: str, offset: int, line: str, flag: re.Pattern[str]) -> str:
    """The check a flag line reports; when the line holds only the flag (pretty-printed JSON), its enclosing object's."""
    text = " ".join(flag.sub("", line).split()).strip(" ,;-")
    if not text.strip("{}[] ") and (match := flag.search(line)):
        if (check := _enclosing_object(judge, offset + match.start(), offset + match.end())) is not None:
            return _describe_check(check, flag)[:300]
    return text[:300] or line.strip()


def judge_outcome(reward: float, judge: str) -> TrajectoryOutcome:
    """success from the reward; failed checks and the start of the report from the judge section."""
    failed: list[str] = []
    offset = 0
    for raw in judge.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        if (match := _ACTION_MATCH.search(line)) and match.group(2).lower() == "false":
            failed.append(f"expected action not matched: {_check_text(judge, offset, line, _ACTION_MATCH)}")
        elif (match := _MET.search(line)) and match.group(2).lower() == "false":
            failed.append(f"assertion not met: {_check_text(judge, offset, line, _MET)}")
        offset += len(raw)
    return TrajectoryOutcome(success=reward >= SUCCESS_REWARD, failed_checks=tuple(failed), detail=judge[:DETAIL_CHARS] or None)


def _system_context(label: str, text: str) -> list[dict[str, Any]]:
    """Text as system context, chunked: never the task instruction, never counted as new material."""
    pieces = _chunks(text, CONTEXT_CHUNK_CHARS)
    if len(pieces) == 1:
        return [{"role": "system", "content": f"{label}:\n{text}"}]
    return [{"role": "system", "content": f"{label} (part {i}/{len(pieces)}):\n{piece}"} for i, piece in enumerate(pieces, 1)]


def _task_number(path: Path) -> tuple[int, str]:
    match = re.search(r"(\d+)$", path.stem)
    return (int(match.group(1)) if match else -1, path.name)


def _task_files(path: Path) -> list[Path]:
    """path itself when it is a file, else its task_*.txt files in task-number order; a FileNotFoundError when there are none."""
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise FileNotFoundError(f"no such file or directory: {path}")
    files = sorted(path.glob("task_*.txt"), key=_task_number)
    if not files:
        nested = sorted(child.name for child in path.iterdir() if child.is_dir() and any(child.glob("task_*.txt")))
        hint = f"; found some in {', '.join(nested)}, so pass that directory as --input" if nested else ""
        raise FileNotFoundError(f"no task_*.txt files in {path}{hint}")
    return files


def _header_split(file: Path) -> str | None:
    """The split the task's header records, if any; None for a file without a header. Raises MalformedTrajectory."""
    header = split_sections(file.read_bytes().decode("utf-8", errors="replace")).get("HEADER")
    return parse_header(header).get("split") if header else None


def _task_key(task_id: str) -> str:
    """A task ID as split files and file names are matched on: a number without leading zeros, else the ID itself."""
    task_id = task_id.strip()
    return str(int(task_id)) if task_id.isdecimal() else task_id


def _file_task_key(file: Path) -> str:
    number, _ = _task_number(file)
    return str(number) if number >= 0 else file.stem


def load_split_file(path: Path) -> dict[str, frozenset[str]]:
    """tau2's ``split_tasks.json``: each split's name and task IDs. A ValueError naming the file if it is not one."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Cannot read {SOURCE} split file {path}: {exc}") from exc
    if not (
        isinstance(payload, dict)
        and payload
        and all(
            isinstance(ids, list) and all(isinstance(task_id, (str, int)) and not isinstance(task_id, bool) for task_id in ids)
            for ids in payload.values()
        )
    ):
        raise ValueError(
            f"{SOURCE} split file {path} must be a JSON object mapping each split to a list of task IDs, like tau2's split_tasks.json"
        )
    return {name: frozenset(_task_key(str(task_id)) for task_id in ids) for name, ids in payload.items()}


@dataclass
class TauAdapter:
    """Reads a directory of ``task_*.txt`` files, or one such file, into one record per task.

    Options (``--adapter-option KEY=VALUE``): include_policy (boolean; add the
    agent domain policy as the record's rules), include_scenario (boolean; add the
    user simulator's scenario as context_messages), splits (comma-separated; only tasks in these splits) and
    split_file (tau2's ``split_tasks.json``). With split_file, a task is in a split
    when the file lists its number (``task_12.txt`` is task ``12``); without it,
    when its header records that ``split=``. Without explicit splits, either
    source marking a task ``test*`` excludes it (case-insensitive); tasks without
    train/test membership are retained with a summary warning.

    ``consistency=true`` reads a τ²-bench run's ``results.json`` instead, made with the ReAct
    agent's call capture, into records for accurate consistency mining (see
    :mod:`.tau_consistency`); it takes split_file and splits as above, plus tasks
    (comma-separated task IDs), trial (which trial of each task; default 0), resample_model
    and samples_from.
    """

    name: str = NAME
    include_policy: bool = False
    include_scenario: bool = False
    splits: frozenset[str] = field(default_factory=frozenset)
    split_file: Path | None = None
    consistency: bool = False
    tasks: frozenset[str] = field(default_factory=frozenset)
    trial: int = 0
    resample_model: str | None = None
    samples_from: Path | None = None
    # Explicit split_file selection; None uses header selection or the default test exclusion.
    split_task_keys: frozenset[str] | None = field(default=None, init=False)

    default_test_keys: frozenset[str] = field(default_factory=frozenset, init=False)
    known_split_keys: frozenset[str] = field(default_factory=frozenset, init=False)

    def configure(self, options: Mapping[str, str]) -> TauAdapter:
        changes: dict[str, Any] = {}
        for key, value in options.items():
            if key in ("include_policy", "include_scenario", "consistency"):
                changes[key] = option_boolean(NAME, key, value)
            elif key in ("splits", "tasks"):
                changes[key] = frozenset(option_names(NAME, key, value))
            elif key == "split_file":
                changes[key] = Path(value)
            elif key == "trial":
                try:
                    changes[key] = int(value)
                except ValueError:
                    raise ValueError(f"{NAME} option trial must be an integer, not {value!r}") from None
            elif key == "resample_model":
                changes[key] = value.strip() or None
            elif key == "samples_from":
                directory = Path(value.strip()).expanduser()
                if not value.strip() or not directory.is_dir():
                    raise ValueError(f"{NAME} option samples_from must be a directory, not {value!r}")
                changes[key] = directory
            else:
                raise ValueError(
                    f"Unknown {NAME} option {key!r} (expected include_policy, include_scenario, splits, split_file, "
                    "consistency, tasks, trial, resample_model, samples_from)"
                )
        merged = replace(self, **changes)
        if merged.consistency:
            if merged.include_policy or merged.include_scenario:
                # The policy is already the captured system prompt; the scenario is the user
                # simulator's brief, which the agent never saw.
                raise ValueError(f"{NAME} options include_policy and include_scenario do not apply with consistency=true")
            if merged.splits and merged.split_file is None:
                raise ValueError(f"{NAME} option splits needs split_file with consistency=true (results.json records no split)")
        elif merged.tasks or merged.trial or merged.resample_model or merged.samples_from:
            raise ValueError(f"{NAME} options tasks, trial, resample_model and samples_from need consistency=true")
        return merged

    def __post_init__(self) -> None:
        if self.split_file is None:
            return
        table = load_split_file(self.split_file)
        if missing := sorted(self.splits - table.keys()):
            raise ValueError(f"Splits not found in {SOURCE} split file {self.split_file}: {missing} (found {sorted(table)})")
        self.split_task_keys = frozenset().union(*(table[split] for split in self.splits)) if self.splits else None
        self.default_test_keys = frozenset().union(*(keys for name, keys in table.items() if name.lower().startswith("test")))
        self.known_split_keys = frozenset().union(
            *(keys for name, keys in table.items() if name.lower() == "train" or name.lower().startswith("test"))
        )

    def records(self, path: Path) -> Iterator[AdapterRecord]:
        """Yield one record per task file after selecting files by split.

        With ``consistency=true``, one record per selected simulation of a τ² results.json
        (see :meth:`consistency_records`).

        Default and explicit header selection read headers before yielding records.
        The default summary counts unknown tasks only after successful parsing.

        A malformed file is logged and skipped, so one bad task doesn't end the run
        (an exception here would stop mine's iteration); a missing or empty input
        raises, because then nothing can be read at all, and so does a header split
        filter naming a split no task records. Reading no task at all logs a warning.
        """
        if self.consistency:
            yield from self.consistency_records(path)
            return
        files = _task_files(path)
        skipped = unknown = 0
        unknown_files: set[Path] = set()
        if self.split_task_keys is not None:
            files = [file for file in files if _file_task_key(file) in self.split_task_keys]
        elif self.splits:
            files = self._by_header_split(path, files)
        else:
            kept = []
            for file in files:
                try:
                    header_split = _header_split(file)
                except MalformedTrajectory as exc:
                    logger.warning("skipping %s: %s", file, exc)
                    continue
                key = _file_task_key(file)
                is_test = key in self.default_test_keys or bool(header_split and header_split.lower().startswith("test"))
                known = key in self.known_split_keys or bool(header_split and header_split.lower() == "train")
                if is_test:
                    skipped += 1
                else:
                    kept.append(file)
                    if not known:
                        unknown_files.add(file)
            files = kept
        read = 0
        for file in files:
            try:
                record = self.record(file)
            except MalformedTrajectory as exc:
                logger.warning("skipping %s: %s", file, exc)
                continue
            read += 1
            unknown += file in unknown_files
            yield record
        if skipped:
            logger.warning(
                "skipped test-split tasks in %s: %s; kept %s tasks with unknown split; "
                "use splits= to opt in to test splits; use split_file= to classify base or unknown tasks",
                path,
                skipped,
                unknown,
            )
        elif unknown:
            logger.warning(
                "kept %s tasks with unknown split in %s; use split_file= to classify base or unknown tasks",
                unknown,
                path,
            )
        if not read:
            logger.warning("read no %s task in %s", SOURCE, path)

    def consistency_records(self, path: Path) -> Iterator[AdapterRecord]:
        """One record per selected simulation of a τ² run (a run directory or its results.json).

        A task is selected when its trial is ``trial``, it is in ``tasks`` (if set), and it is in
        the split file's ``splits``; without ``splits``, a task in a ``test*`` split is skipped.
        A simulation that cannot be read (an agent message without a capture) is skipped with a
        warning; reading none raises, pointing to the recording requirements.
        """
        results = path / "results.json" if path.is_dir() else path
        if not results.is_file():
            raise ValueError(f"No τ²-bench results.json at {path} (consistency=true reads a tau2 run)")
        simulations = json.loads(results.read_text(encoding="utf-8"))["simulations"]
        tasks = {_task_key(task) for task in self.tasks}
        chosen = []
        for simulation in simulations:
            key = _task_key(str(simulation.get("task_id")))
            if simulation.get("trial", 0) != self.trial or (tasks and key not in tasks):
                continue
            if self.split_task_keys is not None and key not in self.split_task_keys:
                continue
            if self.split_task_keys is None and key in self.default_test_keys:
                continue
            chosen.append(simulation)
        if not chosen:
            logger.warning("%s: no simulation selected from %s", NAME, results)
            return
        read = 0
        for simulation in sorted(chosen, key=lambda s: _task_order(str(s["task_id"]))):
            try:
                record = self._consistency_record(simulation, results.parent.name)
            except (ValueError, KeyError, TypeError) as exc:
                logger.warning("%s: skipping task %s: %s", NAME, simulation["task_id"], exc)
                continue
            read += 1
            yield record
        if not read:
            raise ValueError(
                f"read no τ² simulation from {results} for consistency mining: the agent's messages need a "
                "react_capture (see 'tau2 consistency mining' in the guideline pipeline README, 'Recording requirements')"
            )

    def _consistency_record(self, simulation: dict, run: str) -> AdapterRecord:
        task_id = str(simulation["task_id"])
        evs = events(simulation)
        agent_model = next(e["model"] for e in evs if e["kind"] == "act")
        steps = inference_steps(evs, self.resample_model or plain_model(agent_model) or "")
        reused = None
        if self.samples_from is not None and (cached := cached_ir_steps(self.samples_from, task_id)) is not None:
            reused = attach_cached_samples(steps, cached)
        reward = (simulation.get("reward_info") or {}).get("reward")
        metadata: dict[str, Any] = {"run": run, "trial": self.trial, "reward": reward}
        if reused is not None:
            metadata["reused_samples"] = reused
        content: dict[str, Any] = {
            "messages": record_messages(evs),
            "inference_steps": steps,
            "trace_id": task_id,
            "model": agent_model,
            "metadata": metadata,
        }
        outcome = TrajectoryOutcome(success=reward is not None and float(reward) >= SUCCESS_REWARD)
        plain = {**content, "outcome": outcome.model_dump(mode="json")}
        revision = hashlib.sha256(json.dumps(plain, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        batch = TrajectoryBatch(
            source=CONSISTENCY_SOURCE, conversation_id=f"{run}/{task_id}", batch_id=f"trial{self.trial}", revision=revision
        )
        return AdapterRecord(**content, outcome=outcome, batch=batch)

    def _by_header_split(self, path: Path, files: list[Path]) -> list[Path]:
        """The files whose header records one of self.splits; a ValueError when a listed split is recorded nowhere."""
        splits: dict[Path, str | None] = {}
        for file in files:
            try:
                splits[file] = _header_split(file)
            except MalformedTrajectory as exc:
                logger.warning("skipping %s: %s", file, exc)
        found = {split for split in splits.values() if split is not None}
        if missing := sorted(self.splits - found):
            raise ValueError(f"Splits not found in {path}: {missing} (found {sorted(found)})")
        for file, split in splits.items():
            if split is None:
                logger.warning(
                    "skipping %s: its header records no split, so splits=%s cannot select it", file, ",".join(sorted(self.splits))
                )
        return [file for file, split in splits.items() if split in self.splits]

    def record(self, file: Path) -> AdapterRecord:
        """Build the record for one task file; raises MalformedTrajectory if a required section is missing."""
        sections = split_sections(file.read_bytes().decode("utf-8", errors="replace"))
        missing = [name for name in ("HEADER", "CONVERSATION") if name not in sections]
        if missing:
            raise MalformedTrajectory(f"missing section(s): {', '.join(missing)}")
        header = parse_header(sections["HEADER"])
        if "reward" not in header:
            raise MalformedTrajectory("TASK header has no reward")
        turns = parse_conversation(sections["CONVERSATION"])
        if not turns:
            raise MalformedTrajectory("conversation has no turns")
        context: list[dict[str, Any]] = []
        rules = (section_body(sections.get("POLICY", "")) or None) if self.include_policy else None
        if self.include_scenario and (scenario := section_body(sections.get("SCENARIO", ""))):
            context.extend(_system_context("USER SCENARIO (the user simulator's brief; the agent did not see it)", scenario))

        task_id = file.stem
        # Splits can reuse task numbers (tau-bench's train and test sets both start at 0), so a recorded
        # split is part of the task's identity: the trace_id (each guideline's source_task_id, which
        # lineage and export key on) and the conversation.
        source_task = f"{header['split']}/{task_id}" if "split" in header else task_id
        outcome = judge_outcome(header["reward"], section_body(sections.get("JUDGE", "")))
        content: dict[str, Any] = {
            "messages": task_messages(turns),
            "context_messages": context,
            "trace_id": source_task,
            "model": header.get("model"),
            "metadata": {key: value for key, value in header.items() if key != "model"},
        }
        if rules:
            # Only when set, so records without a policy keep their existing revision.
            content["rules"] = rules
        # The revision digests exactly what processors see, so an edited task or an option that
        # changes the content is reprocessed, and nothing else is.
        plain = {**content, "outcome": outcome.model_dump(mode="json")}
        revision = hashlib.sha256(json.dumps(plain, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        batch = TrajectoryBatch(source=SOURCE, conversation_id=source_task, batch_id=task_id, revision=revision)
        return AdapterRecord(**content, outcome=outcome, batch=batch)


def _task_order(task_id: str) -> tuple[int, str]:
    return (int(task_id), "") if task_id.isdigit() else (1 << 30, task_id)


# The adapter's earlier name, kept so existing imports keep working.
TauRetailAdapter = TauAdapter
