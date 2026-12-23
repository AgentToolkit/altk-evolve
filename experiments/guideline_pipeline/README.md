# Guideline pipeline

Turns benchmark trajectories into guidelines with this checkout of Evolve. A
dataset **adapter** reads one dataset format and yields records; a **stage**
consumes them. `mine` writes guidelines into a namespace (`import-lessons`
writes already-distilled lessons, without an LLM); `consolidate`,
`export` and `lineage` read that namespace back and turn it into the static
files a benchmark harness loads.

## Running `mine`

`mine` sends every record through `EvolveClient.process_trajectory` with a
published processing profile, so generated guidelines carry profile provenance,
memory hooks run, and each record is checkpointed.

```bash
# 1. Publish a processing profile once (see docs/design/processing-profiles.md).
uv run evolve processing-profiles apply guidelines-consistency --file profile.json --expected-revision 0

# 2. Check that the adapter can read the input, without touching storage.
uv run python -m experiments.guideline_pipeline mine --adapter <name> --input <path> \
    --namespace <ns> --processing-profile guidelines-consistency --dry-run

# 3. Mine.
uv run python -m experiments.guideline_pipeline mine --adapter <name> --input <path> \
    --namespace <ns> --processing-profile guidelines-consistency [--revision N] [--limit N]
```

- The backend comes from the usual `EVOLVE_*` settings (`.env`). It must support
  atomic writes — **filesystem** (the default) or **postgres**. Milvus is rejected
  up front, because Evolve only checkpoints batches on backends that commit
  outputs and checkpoints together.
- The profile is resolved once per run; without `--revision` that is the latest
  revision at start-up. The summary line reports which revision ran.
- Re-running is idempotent. Records whose batch already committed are counted
  as `skipped (checkpointed)`; only new or failed records, and records with a
  new batch revision, are processed. To deliberately regenerate everything, change the adapter's batch
  scope or use a new namespace — changing the profile does not replay.
- A record that fails (for example a transient LLM error) is printed to stderr
  and the run continues. The exit code is 1 if anything failed, 2 for a usage
  error (unknown adapter or profile, unsupported backend).
- `--limit N` stops after N records read from the adapter, including skipped ones.
- `--adapter-option KEY=VALUE` (repeatable) configures the adapter for this run.
  Each adapter documents its keys; an unknown key or a bad value is a usage error,
  as is passing options to an adapter that takes none.
- On macOS, `make_client()` first calls `runtime.stabilize_runtime()` to keep
  the embedding model off MPS. This is a temporary workaround.

## Importing lessons

`import-lessons` writes lessons that were already distilled elsewhere into a
namespace, one guideline per lesson, **without any LLM call**. It exists so the
consolidation-parity check can start from a known raw set: import a model's
lessons, run `consolidate`, and check the total stored support (the `stored` number
in the `export playbook` summary) is unchanged (for the DeepSeek v3.2 AppWorld
lessons, 290 in and 290 out). The `support sum` itself counts distinct source
tasks, so it drops when lessons from the same task are merged.

```bash
# Validate the files and print the counts, without touching storage.
uv run python -m experiments.guideline_pipeline import-lessons \
    --input <dir>/guidelines_per_task_deepseek_v32 --namespace <ns> --dry-run

# Import, then check the total support survives consolidation.
uv run python -m experiments.guideline_pipeline import-lessons \
    --input <dir>/guidelines_per_task_deepseek_v32 --namespace <ns> [--source LABEL]
uv run python -m experiments.guideline_pipeline export playbook --namespace <ns> --out <dir>/raw.json   # (stored 290)
uv run python -m experiments.guideline_pipeline consolidate --namespace <ns>
uv run python -m experiments.guideline_pipeline export playbook --namespace <ns> --out <dir>/merged.json  # stored must still be 290
```

`--input` is a directory of per-task `*.json` files (subdirectories are not read,
and the suffix is matched case-sensitively, so `*.JSON` files are not read either):

```json
{"task_id": "0d8a4ee_1", "partition": "dev", "success": false, "difficulty": 2,
 "instruction_preview": "My name is: ... Task: Send the following phone message ...",
 "lessons": [{"theme": "...", "polarity": "failure_fix", "evidence": "<free text>", "lesson": "Before acting on ..."}]}
```

It reads them the way `consolidate_lossless.py::_load_lessons` does: files in
sorted name order, a lesson whose text is blank after stripping is skipped,
each other lesson has support 1, and **evidence comes from the file's
`success`** (`success` or `failure`), not from the lesson's own `polarity` or
`evidence` text. Each guideline then carries the metadata a mined one has, so
`consolidate`, `export` and `lineage` treat both alike:

| Lesson file | Guideline metadata |
|---|---|
| `lesson` (stripped) | content |
| `task_id` | `source_task_id`, and `sources[].task_id` (`provenance_incomplete` false) |
| `instruction_preview` | `task_description`, read as the AppWorld adapter reads a task (see below) |
| `success` | `evidence` |
| `partition`, `difficulty` | `partition`, `difficulty` |
| lesson `theme`, `polarity`, `evidence` | `lesson_theme`, `lesson_polarity`, `lesson_evidence` |
| file name, index in `lessons` | `source_file`, `lesson_index` (counting blank lessons) |
| `--source` (default: the `--input` directory's name) | `lesson_source` |
| — | `support` 1, `category` `strategy` (the library's default), `generation_method` `imported`, empty `rationale`, `trigger`, `implementation_steps` |

The previews are the first 200 characters of the instruction, so a long task
description is truncated, as it is in the source files. The AppWorld adapter's
reading starts at a `My name is:` line within 600 characters before the last
`Task:`, else 200 characters before it. A 200-character preview is therefore
always kept whole, preamble included (every DeepSeek v3.2 preview starts with
`My name is:`); a preview without `Task:` is used whole too.

**Validation.** Every file is checked before anything is written: it must hold
an object with a non-empty string `task_id`, `partition` and
`instruction_preview`, a boolean `success`, an integer or absent `difficulty`,
and a `lessons` list of objects whose `lesson` is a string (blank allowed) and
whose `theme`, `polarity` and `evidence` are strings when present. A task id in
two files is also an error, and so is a file that can't be read (a broken
symlink, say). Every problem is listed and the run exits 2 without writing; an
`--input` directory that can't be listed exits 1. A file whose write fails (a memory hook rejecting it, say) is reported
on stderr, the rest are imported, and the run exits 1; re-running retries it.

**Re-running is idempotent.** Writes go through the backend's prepare/commit
seam with conflict resolution off, so memory hooks run and nothing is compared
with what is stored. Each file's guidelines are committed atomically together
with a namespace checkpoint keyed on the file's `task_id`, the same mechanism
`mine` uses, so a re-run counts the file as `already imported` and writes
nothing for it, even after `consolidate` has merged its guidelines into others.
Renaming a file or its directory doesn't change its key, so a renamed copy is
not imported twice. A file with a new `task_id` is imported on its own. A file
whose content changed since its task was imported is an error (exit 2) rather
than a second copy of its lessons; any change to the JSON counts, even a field
that isn't imported, though whitespace doesn't. Import it into a new namespace,
or pass `--source`: an explicit `--source` also scopes the checkpoint, so the
same tasks under another `--source` are a separate import. Like
`mine`, this needs a backend with atomic writes (filesystem or PostgreSQL).

The summary line reports files read, lessons imported, lessons skipped as
empty, lessons already imported, lessons dropped by memory hooks (a
`MEMORY_PRE_WRITE` plugin that removes entities; the file is still marked
imported), files failed, and the support total written by this run. A dry run
reads no checkpoints, so it reports the lessons and support it read, not what a
real run would write into a namespace that already holds some of them.

## Consolidating, exporting and lineage

These stages read a namespace through `EvolveClient.get_all_entities`, the public
read path, so read hooks apply. Every output path comes from `--out`; nothing is
written into the repository by default. Files are written atomically (a temp
file in the same directory, then a rename), so a failed run leaves the previous
file intact. Each run prints one summary line; the exit code is 1 when reading
`--input` or writing `--out` fails, and 2 for a usage error (unknown namespace,
invalid thresholds, unrecognized evidence).

```bash
# Merge similar guidelines in place, with Evolve's consolidation (makes LLM calls).
uv run python -m experiments.guideline_pipeline consolidate --namespace <ns> [--mode lossless] [--threshold 0.8] \
    [--cluster-key task_description|guideline_text] [--max-cluster-size N] [--max-rounds N]

# Playbook: {"entries": [{"r": rule, "n": support, "e": evidence}]}
uv run python -m experiments.guideline_pipeline export playbook --namespace <ns> --out <dir>/playbook.json [--min-support N]

# Retrieval index: {"core": [rule], "singletons": [{"rule", "source_task", "source_instruction"}]}
uv run python -m experiments.guideline_pipeline export retrieval-index --namespace <ns> --out <dir>/index.json \
    [--core-support N] [--min-support N] [--adapter <name> --input <path> [--adapter-option KEY=VALUE ...]]

# Lineage: each guideline's metadata.sources and source task ids
uv run python -m experiments.guideline_pipeline lineage --namespace <ns> --out <dir>/lineage.json \
    [--adapter <name> --input <path> [--adapter-option KEY=VALUE ...]]
```

**Support and thresholds.** `n` is the guideline's support with Evolve's own
reading: the number of distinct source tasks among its supporting `sources`, so
rewordings merged from one task count once. A guideline whose provenance is
partial (sources that record no task, or `provenance_incomplete`) falls back to
its stored `support`, but never below its known task count; missing or unusable
values count as 1. `--min-support` and
`--core-support` mean what `EVOLVE_MIN_SUPPORT` and `EVOLVE_CORE_SUPPORT` mean
for retrieval (a guideline is kept at `support >= min`, and is core at
`support >= core`), and default to those settings (1 and 3). `min-support` must
not exceed `core-support`. How much to inject depends on the model, so there is
no recommended value beyond those defaults.

**Order.** Playbook entries, core rules and singletons are sorted by support
descending, then by rule text (case-insensitive), then evidence and id, so the
same namespace always exports the same file. The ordering lives in one function
in `guidelines.py`.

**Evidence.** `e` comes from `EVIDENCE_CODES` in `stages/export.py`: `success`
is `s`, `failure` is `f`, and `both` and unknown (no outcome) are both `b`. Any
other value is an error. Whether a harness reads `b` as "seen in both
successes and failures" rather than "unknown" still needs to be confirmed
before anything orders or filters on `e`.

**Source instructions.** A singleton needs the instruction of the task it came
from, and the store does not keep one per source: `metadata.sources` records
the source task id (the adapter record's `trace_id`), conversation, user,
agent and status, but no text. With `--adapter` and `--input` (the dataset the
namespace was mined from, plus any `--adapter-option` it was mined with), each
source task's instruction is the first user message of that record, and a
singleton backed by several tasks also lists them all under `source_tasks`. Without them, the guideline's own `task_description` is used,
but only for a guideline with exactly one source task. Singletons that still
can't be resolved are skipped, counted by reason in the summary, and listed on
stderr, never dropped silently. Superseded sources are ignored.

**Lineage** lists, per guideline, its stored `sources` verbatim (each gaining
an `instruction` when `--input` has it), the supporting task ids, and whether
the sources were `recorded`, `derived` from a legacy `source_task_id`, or
`missing`. A guideline written by `consolidate` carries the union of whatever
sources the guidelines merged into it had. It shows up as `recorded` with their
task ids only when at least one of them had source provenance; otherwise it
has no `sources` and shows up as `missing`.

## CUGA

The `cuga` adapter reads CUGA benchmark runs (AppWorld tasks). Two run layouts
are supported.

### Legacy run directory

```text
<input>/
  <run>/                      # e.g. test_normal_dev; becomes metadata.run and metadata.partition
                              # (partition is dev for cuga_all_dev_<model>, else the run name)
    metadata.json             # optional: {"task_ids": [...], "experiment_name": ...}
    results.json              # optional: {"<task_id>": {"eval": <JSON string or object>, ...}}
    <task_id>.json            # {"intent", "score", "dataset_name", "steps": [{"name", "data", "prompts"?}]}
    appworld_sdk_*.json       # ignored
```

### Evaluation bundle

```text
<input>/
  <bundle>/                               # becomes metadata.run; conversation_id is <bundle>/<task_id>
    metadata.json                         # {"bundle_version": "2", "run": {"eval_key": ...},
                                          #  "runtime_config": {"env_vars": {"MODEL_NAME": ...}}}
    trajectories/
      <task_id>.json                      # same per-task shape as the legacy layout
      <task_id>.calls.json                # ignored (matched by the exact ".calls.json" suffix)
      <task_id>.agent_messages.json       # ignored (matched by the exact ".agent_messages.json" suffix)
    results/
      appworld_sdk_*_final_report.json    # {"results": [{"task_name", "success", ...}, ...]}
```

A bundle is recognised by its `bundle_version`. The partition comes from
`metadata.json`'s `run.eval_key`, and the record's model defaults from
`runtime_config.env_vars.MODEL_NAME` when the `model` option is not set. The SDK
final report is one additional verdict source: a task's `success` is read from
the first available of the SDK report, the legacy `results.json` entry, the
task's own `EvaluationResult` step, and `score >= 1`. If a bundle's env records
`DYNACONF_CONTEXT_SUMMARIZATION__ENABLED=true` a warning is logged, since
`agent_view` resampling prefixes may then differ from what the agent was asked.

### Discovery, in both layouts

A directory is a run when it holds at least one task file with an intent;
`results.json`, `metadata.json`, `appworld_sdk_*.json` and subdirectories (logs,
traces, a bundle's own `trajectories/` or `results/`) neither make a directory a
run nor stop it being one. Otherwise `--input` is the parent of the runs directly
inside it. Anything left unread gets a warning: child runs beneath a directory
that is itself a run, a parent's own JSON files, and a child directory with JSON
but no readable task. A path where neither it nor a child directory holds a task
is an error; a selection that reads no task logs a warning. Reading a run whose
`metadata.json` is malformed, or whose `task_ids` is not a list, is an error.

When `metadata.json` lists `task_ids`, those are the tasks; otherwise every
`<name>.json` in the task directory other than `results` / `metadata` /
`appworld_sdk_*` and not ending in `.calls.json` or `.agent_messages.json`
is one, so a legacy task id that itself contains a dot stays readable. A task
whose `intent` is missing, blank or not a string is skipped with a warning.

### Message conversion

Each task yields one record. The `conversion` option (`steps` by default,
`agent_view` as the alternative) selects how `messages` is built. `conversion`
is mode-agnostic: both shapes drive any `guidelines_mode` the processing profile
chooses; what changes is how the main agent's trajectory is reconstructed from
the multi-agent recording.

- **`conversion=steps`** flattens CUGA's recording directly: each
  `Raw_Assistant_Response` becomes an `execute_ipython` function call and each
  `User_output` / `Observation` / `Tool_output` becomes an `OBSERVATION:`
  assistant message (the extractor ignores `role: "tool"`). Steps are cut to
  2000 characters; the library's trajectory window
  (`trajectory_max_steps` / `trajectory_tail_steps`) decides what is rendered
  from a long run.
- **`conversion=agent_view`** reconstructs a single-agent trajectory: only
  the main code-writing agent's calls are assistant turns, and everything the
  agent received (environment output and the reflection model's STATUS/NEXT
  summary) stays in user turns, exactly where the agent read it. Helper agents
  (`find_tools`, reflection, pre-execute verifier, final-answer classifier)
  appear only inside those user turns. The messages come from the main agent's
  last call's recovered input plus its own output, so the resulting shape is
  `system, user, (assistant, user)*, assistant`. Runs over 50 agent calls are
  skipped with a warning. See the vendored
  [cuga_agent_view.py](adapters/cuga_agent_view.py) for the recovery heuristic
  and two deliberate differences from the external source (the `## User Context`
  strip on the task message, and the output-source fix for the classifier
  `auto_continue:true` edge case).

Both modes produce the same `outcome` and `metadata`. The revision digest covers
`messages` and `context_messages`, so switching modes reprocesses each task.

**Prompt rendering, today.** The generation prompts (standard,
consistency-fast and consistency-accurate) all render through
`parse_openai_agents_trajectory` or `format_trajectory_data`, which read
assistant messages only. In `conversion=steps` observations have been written as
assistant turns, so they are rendered; in `conversion=agent_view` observations
sit in user turns and are not rendered until the parser/renderer learns to
include them. For richer failure grounding today, use `steps`; use `agent_view`
when correct role attribution matters more (any later renderer or scorer that
reads messages, including consistency-accurate IR prefixes).

### What each record carries

- **messages**: as described above.
- **context_messages**: in `steps` mode, optionally the agent's system prompt
  (`include_system_prompt`) and reflection summaries (`include_summaries`). In
  `agent_view` always empty — the system prompt is `messages[0]` and the
  reflection summaries live inside the user turns.
- **rules**: optional text of rules, policies, or constraints the agent had to
  follow (tau's `include_policy`). The prompt renders it in its own Rules and
  Constraints section, and every guideline must be consistent with it.
- **outcome**: `success` from the first readable source (the SDK report, the
  legacy `results.json` entry, the task's `EvaluationResult` step, then
  `score >= 1`; a verdict counts only as a bool, the integer `0`/`1` or the
  string `"true"`/`"false"`), the failed ground-truth requirements as
  `failed_checks`, and the first 2000 characters of the evaluation report as
  `detail`. A task with no evaluation and no score has no outcome.
- **batch**: source `cuga`, conversation `<run>/<task_id>`, batch `<task_id>`,
  and a revision digest.

### Options (`--adapter-option KEY=VALUE`)

| Key | Effect |
| --- | --- |
| `conversion=steps\|agent_view` | How `messages` is built. Default `steps`. `agent_view` cannot be combined with `include_system_prompt` or `include_summaries`. |
| `include_system_prompt=true` | **(`steps` only)** Add the agent's system prompt (the first `system` message in any step's `prompts`) as a `system` context message. |
| `include_summaries=true` | **(`steps` only)** Add each reflective `Summary` block from `User_return` steps as an assistant context message. |
| `task_ids=a_1,b_2` | Only these tasks. A listed ID that is not found ends the run with an error, and so does a value that lists no IDs. |
| `task_manifest=<file>` | Only the tasks in a JSON file (`task_ids` or `tasks[].task_id`) or a text file with one ID per line (`#` comments). Combines with `task_ids`. |
| `partitions=dev,test` | Only runs whose `metadata.partition` is listed. A listed partition that is not found ends the run with an error, and so does a value that lists none. |
| `model=<name>` | The agent's model, recorded on the trajectory and in metadata. Overrides a bundle's `MODEL_NAME` default. |

A directory of runs is mined into one namespace whatever its partitions, so
mining train and dev together puts dev-derived guidelines into a namespace you
may later evaluate on dev. Pass `partitions=` to mine one split.

### Profile

A sample profile, [profiles/cuga.json](profiles/cuga.json), runs the built-in
`evolve.guidelines` processor in `standard` mode with segmentation off. Its
trajectory window is 50 steps with the last 43 kept for the ending
(`trajectory_max_steps`, `trajectory_tail_steps`; see
[the trajectory limits](../../docs/guides/configuration.md#trajectory-limits)). Its
model and provider are omitted, so they are captured from the `EVOLVE_*` / LLM
settings when the profile is published. The same profile fits both conversions;
separation between runs comes from `--namespace`, not the profile.

```bash
uv run evolve processing-profiles apply cuga-guidelines \
    --file experiments/guideline_pipeline/profiles/cuga.json --expected-revision 0

# steps mode (today's behaviour)
uv run python -m experiments.guideline_pipeline mine --adapter cuga --input path/to/cuga_runs \
    --namespace cuga --processing-profile cuga-guidelines \
    --adapter-option include_summaries=true --adapter-option model=gpt-4.1 --dry-run

# agent_view, under a separate namespace to compare side by side
uv run python -m experiments.guideline_pipeline mine --adapter cuga --input path/to/cuga_bundles \
    --namespace cuga_av --processing-profile cuga-guidelines \
    --adapter-option conversion=agent_view --dry-run
```

Drop `--dry-run` to mine. The built-in processor sets each guideline's `evidence`
from the outcome, and its standard generator grounds extraction in the outcome's
`failed_checks` and `detail`.

## AppWorld

The `appworld` adapter reads the output tree of AppWorld's own ReAct runner as
it is. `--input` is one run directory or a directory of them:

```text
<input>/
  <run>/                          # becomes metadata.run; any directory with a tasks/ child is a run
    evaluations/<split>.json      # optional: {"individual": {"<task_id>": {"success", "difficulty", "failures", ...}}}
    tasks/<task_id>/
      tips_subtask.json           # optional: {"task_instruction", ...}
      logs/environment_io.md      # required: the agent's code and the environment's output
      logs/lm_calls.jsonl         # optional: one LM call per line, {"input": {"messages": [...]}}
      logs/logger.jsonl           # optional: {"role", "content", ...} per line
```

When `--input` is a directory of runs, any child directory without `tasks/` is
named in an `ignored ...` warning. AppWorld's legacy agents nest their runs as
`<agent>/<provider>/<model>/<split>/`, so pass the directory that directly holds
them. A selection that reads no task logs a warning.

Each task becomes one record:

- **Instruction** (the user message), from the first source that has it, recorded
  in `metadata.instruction_source`:
  1. `tips_subtask` — `task_instruction` in `tips_subtask.json`.
  2. `lm_calls` — the last user message of the first LM call. Its few-shot examples
     and any injected playbook come first, so the adapter takes the text from the
     last `Task:`, starting at the `My name is:` line before it when that is within
     600 characters (keeping the user's identity), else 200 characters before
     `Task:`. A prompt with no `Task:` has no instruction.
  3. `logger` — the first `role: "task"` entry in `logger.jsonl`.
  4. `specs` — `instruction` in `<appworld_root>/data/tasks/<task_id>/specs.json`,
     only when the `appworld_root` option is set.
- **messages**: after the instruction, each `### Environment Interaction N` block in
  `environment_io.md` gives its code as an `execute_ipython` function call and its
  output as an `OBSERVATION:` assistant message, rendered and cut to 2000 characters
  exactly as the CUGA adapter does. Long runs are passed on whole, as there.
- **outcome**: `success` from the task's entry in `evaluations/<split>.json`. As for
  CUGA, a verdict counts only as a bool, the integer `0`/`1` or the string
  `"true"`/`"false"` in any case. Any other value, or a task missing from the
  evaluations, gives no outcome. A failed task's `failed_checks` are the
  `requirement`s of its `failures` (a list, or a JSON or Python-repr string of
  one), whitespace-collapsed and de-duplicated. Its `detail` lists each failed
  requirement with its trace's assertion message (the text after the last
  `----------` line, or the whole trace when it has no such line, first 600
  characters; a trace with nothing after that line, as for a non-assertion error,
  gives no message rather than the test's code). The
  detail is capped at 2000 characters, cut between checks with a closing
  `- ... and N more`. `failures` that cannot be read are reported and leave the
  verdict alone, and entries that are not objects are skipped with a warning. A
  successful task has no failed checks and no `detail`: AppWorld's `passes` carry
  no trace, so there is nothing beyond the requirement text to report.
- **metadata**: `run`, `split` (the evaluations file name, when the task is
  evaluated), `difficulty`, `model` and `instruction_source`.
- **batch**: source `appworld`, conversation `<run>/<task_id>`, batch `<task_id>`,
  and a revision that digests the record's content, as for CUGA. A task listed in
  two evaluations files of one run is an error.

A task with no readable `environment_io.md`, no interactions in it, or no
recoverable instruction is skipped with a `skipped <run>/<task_id>: ...` warning on
stderr, so the rest of the run is still mined; it is never mined with an empty
instruction. An instruction source that cannot be read (malformed JSON, such as the
truncated last line a killed run leaves, or a non-object) gets a
`<run>/<task_id>: cannot read <file>` warning and the next source is tried. An
evaluations file that is malformed or has no `individual` mapping ends the run with
an error that names it, since every outcome in it would otherwise be lost.

Options (`--adapter-option KEY=VALUE`):

| Key | Effect |
| --- | --- |
| `task_ids=a_1,b_2` | Only these tasks. A listed ID with no task directory ends the run with an error, and so does a value that lists no IDs. |
| `task_manifest=<file>` | Only the tasks in a JSON file (`task_ids` or `tasks[].task_id`) or a text file with one ID per line (`#` comments). Combines with `task_ids`. |
| `splits=train,dev` | Only tasks evaluated in a listed split (an `evaluations/<split>.json` name, such as `test_normal`). A task with no evaluation has no known split, so it is left out. A listed split that is not found ends the run with an error, and so does a value that lists none. |
| `model=<name>` | The agent's model, recorded on the trajectory and in metadata. |
| `appworld_root=<dir>` | An AppWorld root whose `data/tasks/<task_id>/specs.json` is the last instruction source. The run tree does not contain it. It must be an existing directory; an empty value is an error. Pass it to `export retrieval-index` and `lineage` as well, or tasks whose instruction came from it are not found in `--input`. |
| `consistency=true` | Records for accurate consistency mining, built from the agent's captured LLM calls (`logs/lm_calls.jsonl`) instead of `environment_io.md`. See [AppWorld consistency mining](#appworld-consistency-mining). |
| `resample_model=<name>` | **(`consistency=true` only)** The model each call is replayed with. Default: the captured call's model. |
| `samples_from=<dir>` | **(`consistency=true` only)** Reuse the resamples of an earlier run: its debug directory (`EVOLVE_DEBUG_DIR`, holding `trajectory_ir.<task_id>_cns.json`) or a directory of per-task debug directories. A step whose recorded response matches a cached one takes its samples and is not resampled again; for prompt- or renderer-only changes, re-mining then costs only the generation calls. |

Without `splits=`, every task under `tasks/` is mined except those evaluated in a
`test*` split, because guidelines mined from a test split leak into any later
evaluation on it. A run with skipped test-split tasks gets a `skipped test-split
tasks ...` warning, and a `task_ids=` entry that is a test-split task is an error.
To mine a test split anyway, name it: `splits=test_normal`. A task with no
evaluation has no known split, so it is still read.

[profiles/appworld.json](profiles/appworld.json) is the same sample profile as
CUGA's: `evolve.guidelines` in `standard` mode, segmentation off, the same
50-step window with a 43-step tail, model and provider captured when published.

```bash
uv run evolve processing-profiles apply appworld-guidelines \
    --file experiments/guideline_pipeline/profiles/appworld.json --expected-revision 0

uv run python -m experiments.guideline_pipeline mine --adapter appworld --input path/to/appworld_runs \
    --namespace appworld --processing-profile appworld-guidelines \
    --adapter-option model=gpt-4.1 --dry-run
```

### AppWorld consistency mining

With `consistency=true` each task is read from `logs/lm_calls.jsonl`, which AppWorld's ReAct
runner writes for every LLM call (the call's input messages and its output), so nothing extra
has to be recorded. Each record's `inference_steps` are the agent's calls, replayed with
exactly their captured input; every reply (a thought plus one code block) is an
`AnyAgent_content` step. The agent's prompt is a setup message, a worked few-shot example of
another task written as an earlier conversation, the key instructions and the task. The
example's turns are kept in `messages` as context marked `evolve_context` (the agent saw them)
but are not steps, so they are never resampled or scored. The task description is the
instruction alone (`evolve_task_description`: the text after the task message's `Task:`),
without the prompt's lead-in and the user's identity, which every task shares. A task whose
calls do not accumulate (each input the previous one plus a reply and its observation) is
skipped with a warning. See [appworld_consistency.py](adapters/appworld_consistency.py).

The `appworld` renderer, which the profile names, shows the generator the setup, the
few-shot example (labelled as another task's earlier conversation, not scored), the key
instructions, the task, then each of the agent's calls as `Step k: AGENT RESPONSE` with its
uncertainty marker, followed by its observation.

[profiles/appworld_consistency.json](profiles/appworld_consistency.json) runs the accurate
method with that renderer: 5 samples for every call (`max_steps` 1000), each reply parsed with
`react_aw` (the first `apis.<app>.<api>(…)` call: its API name and its arguments, one token per
top-level argument) and scored with `jaccard` on the API name (weight 0.6) and on the set of
arguments (0.4), and HIGH markers from uncertainty 0.25. Model and provider are captured when
the profile is published.

**Where processing runs.** The `appworld` renderer is registered when
`experiments.guideline_pipeline.adapters.appworld_consistency` is imported, which
`mine --adapter appworld` does. A process that runs this profile without the adapter (the API's
`POST /trajectories`, `evolve processing run`) must import that module first, or each trajectory
fails with `Unknown trajectory renderer 'appworld'`. `experiments/` is not part of the installed
package, so the renderer is not declared as an `altk_evolve.trajectory_renderers` entry point.

```bash
uv run evolve processing-profiles apply appworld-consistency \
    --file experiments/guideline_pipeline/profiles/appworld_consistency.json --expected-revision 0

uv run python -m experiments.guideline_pipeline mine --adapter appworld --input path/to/appworld_runs \
    --namespace appworld_consistency --processing-profile appworld-consistency \
    --adapter-option consistency=true --adapter-option splits=train --dry-run
```

## VAKRA

The `vakra` adapter reads VAKRA benchmark output. `--input` is one run directory:

```text
<input>/
  <domain>.json               # a list of records: {"uuid", "domain", "status", "model_input": {"tools", ...},
                              #   "trajectory": [{"type": "HumanMessage" | "AIMessage" | "ToolMessage", ...}],
                              #   "output": [{"turn_id", "query", "answer", "sequence": {"tool_call": [{"name", "arguments"}]}}]}
  <domain>_tools.json         # ignored
  results.json                # optional evaluator output: {"domains": {"<domain>": {"dialogues": [{"uuid", "score", "details"}]}}}
```

VAKRA's current runner (`benchmark/runner_helpers.py::save_results_ground_truth`
at IBM/vakra `00dc68f`) writes neither `model_input` nor `trajectory`: the
trajectory goes only to `run.log`. A record whose trajectory holds no
`AIMessage` or `ToolMessage` is therefore rebuilt from its `output` turns: each
turn's `sequence.tool_call` calls, then its answer. Those records carry no
reasoning or observations, and each domain file logs how many of them it has,
plus the uuids of any record left with no agent step at all (it would be mined
as its task and score alone).

A parent of run directories is an error that names the runs beneath it, and a
run nested inside the input run is not read (with a warning). Domain files are
read one at a time, in name order. A file that is not JSON, is not a list of
objects, or has a record without a string `uuid` ends the run with an error
naming it, and so does a `results.json` without that `domains` / `dialogues`
shape (read as empty, every record would silently lose its outcome). Each record
becomes one record:

- **messages**: the first `HumanMessage` with text (else the first turn's
  `query`) as the user message; a record with neither is skipped with a warning.
  Then, as assistant steps: a `TOOL SPACE` summary (the tools the agent called,
  then the names of all tools it was offered), each `AIMessage`'s `reasoning`,
  each of its `tool_calls` as a function call with the real tool name and
  arguments, its `content` as the answer, each `ToolMessage` result as an
  `OBSERVATION:` (a structured result as JSON), and any later `HumanMessage` as a
  `USER MESSAGE:` (without a trajectory, the output turns' calls and answers, and
  each later turn's query as a `USER MESSAGE:`). Message content is a string or a list of content blocks, whose
  text parts are joined; any other type is left out rather than rendered as a
  Python repr. Text longer than a step is split into `(part i/n)` steps rather
  than truncated, and tool-call arguments are kept whole (still valid JSON). Long runs are passed on whole, as for
  CUGA; publish the CUGA sample profile to keep their ending.
- **outcome**: from the record's `results.json` dialogue, matched by the domain
  file's name and the uuid (the evaluator names each results domain after its
  file and pairs uuids only within a domain, so a uuid repeated in another domain
  keeps its own evaluation). `success` is
  `score >= 1` for a finite numeric score. Any other score (NaN, a string, a
  bool) is ignored with a warning, so it gives no outcome rather than a failure.
  The record's `status` is execution status only and is not used. A failed
  dialogue's `failed_checks` are the sub-checks (policy, exact match, answer,
  groundedness) that failed one of its turns, with the judge's explanation. As in
  VAKRA's scorer, a turn that scored 1 contributes none, and an exact match of 0
  counts only when the answer judge failed the turn too (otherwise it merely sent
  the turn to that judge). The `detail`
  is the per-turn scores and explanations, cut to 2000 characters. A dialogue
  with only a score gets just `success`; a record with no results entry has no
  outcome.
- **trace_id** and **batch**: the record's `uuid` is the trace, conversation and
  batch ID (source `vakra`); the revision digests the record's content, as for CUGA.
- **metadata**: `domain` (the record's `domain`, else its file's name), `split`
  (`train` or `heldout`) and `score`.

### Train / held-out split

A record is held out when the first 8 bytes of `sha256(uuid)`, read as a fraction
of 2^64, fall below `dev_frac` (default 0.3, so about 30% of records). Only one side
is yielded. By default that is the train side, so `mine` never sees a held-out query.

The hash looks only at the record's own uuid, so its side never changes when a
dataset revision inserts, removes or reorders records, or when another run of the
same dialogues is mined into the namespace. A record mined once can therefore
never later turn up held out, as long as `dev_frac` stays the same: keep one
`dev_frac` per namespace, because raising it moves train records (perhaps already
mined) into held-out. The cost is that each domain's split is only
approximately `dev_frac`, and a small domain can end up with nothing held out or
nothing to mine. Reading logs each file's counts to stderr
(`authors.json: 5 train, 4 held out (dev_frac=0.3)`), so check them in a dry run.

The held-out side is recorded in a manifest, `{domain: [{uuid, query, answer, score}, ...]}`,
for a later retrieval evaluation. Set `heldout_out=<file>` and the adapter writes it
when reading starts, from the same options as the split it yields, so the
manifest is exactly the complement of the mined records. Domain files whose
records share a `domain` share one list. A held-out record whose query (ignoring
case and whitespace) is also a train record's query is not really unseen, so
building the manifest logs those uuids. The file is deterministic: the same input
and options always produce the same bytes. A dry run writes it too, without an
LLM call. From Python, `VakraAdapter(...).heldout_manifest(path)` returns the same dict.

Options (`--adapter-option KEY=VALUE`):

| Key | Effect |
| --- | --- |
| `dev_frac=F` | Hold out records whose uuid hash is below F, `0 <= F < 1` (default 0.3). |
| `split=heldout` | Yield the held-out records instead of the train records (default `train`). |
| `domains=authors,hockey` | Only these domain files (by name without `.json`). A missing domain ends the run with an error, and so does a value that names none. |
| `include_tools=false` | Leave out the `TOOL SPACE` step. |
| `results=<file>` | Read the evaluation from this file instead of `<input>/results.json`. Inside the run directory, it is not read as a domain file. |
| `heldout_out=<file>` | Write the held-out manifest to this file. Inside the run directory, it is not read as a domain file. |

```bash
# Publish the CUGA sample profile under VAKRA's own ID, once.
uv run evolve processing-profiles apply vakra-guidelines \
    --file experiments/guideline_pipeline/profiles/cuga.json --expected-revision 0

# Check the split and write the held-out manifest, without touching storage.
uv run python -m experiments.guideline_pipeline mine --adapter vakra --input path/to/vakra_run \
    --namespace vakra --processing-profile vakra-guidelines \
    --adapter-option heldout_out=vakra_heldout.json --dry-run

# Mine the train split with the same options.
uv run python -m experiments.guideline_pipeline mine --adapter vakra --input path/to/vakra_run \
    --namespace vakra --processing-profile vakra-guidelines
```

The CUGA sample profile is used here as is. Evaluating
retrieval on the held-out queries is not part of this stage; a later eval stage
will read the manifest.

## tau

The `tau` adapter (named `tau-retail` before it also read τ²-bench runs; `--adapter tau-retail`
still works) reads τ-bench runs in two forms: exported as one text file per task (below), or,
with `consistency=true`, a τ²-bench run's own `results.json` for accurate consistency mining
(see [tau2 consistency mining](#tau2-consistency-mining)). Text-export records keep the
batch source `tau-retail`, so namespaces mined before the rename are not reprocessed.

Reads τ-bench retail runs exported as one text file per task. `--input` is a
directory of `task_*.txt` files (read in task-number order, not recursively) or
a single `task_*.txt` file. Each file has `=====`-ruled sections: a
`TASK <n>  reward=<r>  breakdown={...}` header, `USER SCENARIO`,
`GROUND-TRUTH EVALUATION CRITERIA`, `AGENT DOMAIN POLICY`, `CONVERSATION`
(`[ASSISTANT]` / `[USER]` turns, `-> CALL name(...)` with `args: {...}`, and
`<- RESULT ...`), `FINAL ANSWER`, and `JUDGE / REWARD DETAILS`. See
`tests/fixtures/tau/` for the exact layout. A rule starts a section only when a
section title follows it, so a `=====` line inside a turn stays in that turn.
A title is recognised by how its line starts, so when a `=====` line inside a
turn is followed by a line like `FINAL ANSWER: ...`, that section appears twice
and the task is skipped with a warning rather than read with turns missing.

Each task becomes one record:

- **messages:** the conversation's first `[USER]` turn as the task (what the
  agent was actually asked, so guidelines are keyed like the queries that will
  retrieve them), then the other turns in order. Each call is an assistant
  function call with its tool name and arguments; results and both speakers'
  other turns are labelled assistant messages. The `USER SCENARIO` is the user
  simulator's hidden brief (`reason_for_call`, `known_info`,
  `task_instructions`), which the agent never saw, so it is left out unless
  `include_scenario=true`.
- **Long runs:** long turns are split into parts under the extractor's
  2000-character step cap, and every step is passed on. The extractor's default
  window is the first 50 steps, so set `trajectory_tail_steps` in the profile to
  keep a longer conversation's ending. `EVOLVE_TRAJECTORY_TAIL_STEPS` only counts
  when the profile is published, where it is captured as that profile's default;
  setting it when mining against an already-published profile changes nothing.
- **outcome:** `success` when the reward is 1.0; judge lines with
  `action_match=False` or `met=False` (or the JSON / dict forms
  `"action_match": false`, `'met': False`) become `failed_checks`, and the start
  of the judge section becomes `detail`. When pretty-printed JSON puts the flag
  on its own line, the check is named from its object: the action's `name` and
  `arguments`, or the `nl_assertion` text.
- **trace_id / batch:** the file name (`task_12`), prefixed with the split when
  the header records one (`train/task_12`), because splits can reuse task
  numbers. The conversation is the same; the batch is the file name. The revision digests
  the record's content, so editing a task, or changing an option that changes
  what is processed, reprocesses that task; re-running unchanged input skips it.
- **metadata:** the header's reward, breakdown, termination reason, `split` and
  the other fields it carries; `model=` in the header sets the record's model.

A file without the header (and its reward), a conversation or a user turn in it
is skipped with a warning on stderr, and the run continues. A run that reads no
task logs a warning too.

Options (`--adapter-option KEY=VALUE`):

| Key | Effect |
| --- | --- |
| `include_policy=true` | Add the agent domain policy as the record's `rules`, rendered in its own Rules and Constraints prompt section that guidelines must stay consistent with. It is the same in every task, so it is off by default. |
| `include_scenario=true` | Add the user simulator's scenario as a `system` context message. It holds facts the agent never had, so guidelines mined with it can encode them. |
| `splits=train` | Only tasks in these splits. Without `split_file`, a task's split is the `split=` its header records: a task without one is skipped with a warning, and a listed split that no task records ends the run with an error. A value that lists no split is an error. |
| `split_file=<split_tasks.json>` | Select task IDs using tau2's `split_tasks.json` (a JSON object mapping each split to its task IDs) for explicit `splits=` selection. A task is matched on the number in its file name (`task_12.txt` is task `12`). Without `splits=`, tasks marked `test*` by either the file or header are skipped (case-insensitive). A listed split that the file lacks is an error. |
| `consistency=true` | Read a τ²-bench run's `results.json` (the run directory or the file) instead of text exports, into records for accurate consistency mining. `include_policy` and `include_scenario` do not apply, and `splits` needs `split_file`. See [tau2 consistency mining](#tau2-consistency-mining). |
| `tasks=1,7` | **(`consistency=true` only)** Only these task IDs. |
| `trial=0` | **(`consistency=true` only)** Which trial of each task to read (default 0). |
| `resample_model=<name>` | **(`consistency=true` only)** The model each call is replayed with. Default: the captured model, without a `litellm_proxy/` prefix. |
| `samples_from=<dir>` | **(`consistency=true` only)** Reuse the resamples of an earlier run: its debug directory, or a directory of per-task debug directories (`<dir>/<task_id>/trajectory_ir.<task_id>_cns.json`). Each step takes the first unused cached step with the same name and recorded response; the rest are resampled. |

Context is supporting history: the extractor sees it, but it is not counted as
new material.

**Splits and leakage.** Mining test tasks and then evaluating on them leaks the
test set into the namespace, and known `test*` tasks are skipped by default. Tasks with unknown splits are retained; one summary warning per completed run reports skipped test tasks and successfully read unknown tasks. Only `train` and `test*` labels establish train/test membership; labels such as `base` remain unknown. Use `splits=test` to opt in explicitly. tau2's retail
`train` and `test` splits are lists of task IDs over the `base` set, so a normal
run over `base` holds both in one directory and its headers can record at most
`split=base`. These headers alone cannot protect test tasks: the default retains them with an unknown-split warning. Pass tau2's split file to mine only the training tasks:

```bash
uv run python -m experiments.guideline_pipeline mine --adapter tau \
    --input runs/tau-retail-base/trajectories --namespace tau_retail \
    --processing-profile guidelines-consistency \
    --adapter-option include_policy=true \
    --adapter-option split_file=tau2-bench/data/tau2/domains/retail/split_tasks.json \
    --adapter-option splits=train --dry-run
```

When the runs record their split in each header (`split=train`), `splits=train`
alone selects on it.

### tau2 consistency mining

With `consistency=true` the adapter reads a τ²-bench run of a two-phase ReAct agent (per turn,
a THINK call without tools, then an ACT call with them) and turns each selected simulation
into a record whose `inference_steps` are every agent LLM call, replayed with exactly its
captured input. THINK outputs and ACT text replies are `AnyAgent_content` steps; ACT tool calls
are `AnyAgent_tool_calls` steps with the bound tools. In `messages`, each turn's reasoning is
its own assistant message before that turn's response, so every call is one assistant message
(the fixed opening greeting is an assistant message too, but not a call). The task description
is the customer's first message. A task in a `test*` split of `split_file` is skipped unless
`splits=` names it. See [tau_consistency.py](adapters/tau_consistency.py).

The `tau` renderer, which the profile names, shows the generator the system prompt, the user
messages, each turn's `AGENT REASONING` and `AGENT RESPONSE` (text reply or tool calls) with
uncertainty markers, and the tool results. A flagged tool call's marker says whether the tool
or its arguments varied across the samples.

**Recording requirements.** τ²-bench keeps neither the THINK reasoning (it never enters the
conversation) nor the calls' inputs, so the agent has to record them: every agent message
after the opening greeting carries, in `raw_data.react_capture`,

```json
{"model": "<agent model>",
 "think": {"messages": [...], "tools": null, "output": "<reasoning>"},
 "act":   {"messages": [...], "tools": [<OpenAI tool schema>, ...]}}
```

where `think.messages` and `act.messages` are the exact inputs of that turn's two calls (system
prompt, conversation, and the THINK / ACT instruction; the ACT instruction carries the
reasoning) in LiteLLM's message format. A simulation with an agent message lacking the capture
is skipped with a warning, and a run in which no selected simulation can be read ends with an
error naming these requirements.

[profiles/tau_consistency.json](profiles/tau_consistency.json) runs the accurate method with
the `tau` renderer: 5 samples for every call (`max_steps` 1000), `sbert_small` for text
(reasoning and replies), `jaccard` on the function name and `sbert_small` on the arguments of
tool calls (so a reworded free-text argument is not disagreement), and HIGH markers from
uncertainty 0.15. Model and provider are captured when the profile is published.

**Where processing runs.** The `tau` renderer is registered when
`experiments.guideline_pipeline.adapters.tau_consistency` is imported, which `mine --adapter tau`
does. A process that runs this profile without the adapter (the API's `POST /trajectories`,
`evolve processing run`) must import that module first, or each trajectory fails with
`Unknown trajectory renderer 'tau'`. `experiments/` is not part of the installed package, so the
renderer is not declared as an `altk_evolve.trajectory_renderers` entry point.

```bash
uv run evolve processing-profiles apply tau-consistency \
    --file experiments/guideline_pipeline/profiles/tau_consistency.json --expected-revision 0

uv run python -m experiments.guideline_pipeline mine --adapter tau --input runs/<captured_train_run> \
    --namespace tau2_airline --processing-profile tau-consistency \
    --adapter-option consistency=true \
    --adapter-option split_file=tau2-bench/data/tau2/domains/airline/split_tasks.json \
    --adapter-option splits=train --dry-run
```

## Writing an adapter

An adapter is any object with a `name` and a `records(path)` method that yields
`AdapterRecord`s lazily. Register an instance in `adapters/__init__.py`:

```python
from collections.abc import Iterator
from pathlib import Path

from altk_evolve.processing import TrajectoryBatch, TrajectoryOutcome

from experiments.guideline_pipeline.adapters.base import AdapterRecord


class MyDatasetAdapter:
    name = "my-dataset"

    def records(self, path: Path) -> Iterator[AdapterRecord]:
        for task in read_tasks(path):  # stream; don't load the whole dataset
            yield AdapterRecord(
                messages=task.messages,          # this attempt's conversation
                context_messages=[],             # supporting history, not counted as new material
                rules=None,                      # optional rules/policy guidelines must stay consistent with
                tools=task.tools,
                model=task.model,
                trace_id=task.id,                # the source task id
                metadata={"split": task.split},
                batch=TrajectoryBatch(
                    source="my-dataset",
                    conversation_id=task.id,
                    batch_id=f"attempt-{task.attempt}",
                    revision="1",                # bump when this record's content or outcome changes
                ),
                outcome=TrajectoryOutcome(success=task.passed, failed_checks=tuple(task.failed_checks)),
            )


ADAPTERS = {adapter.name: adapter for adapter in (MyDatasetAdapter(),)}
```

`AdapterRecord` is an `altk_evolve.processing.Trajectory` with `batch` and
`trace_id` required, so every field means what it means to Evolve:

- **Batch identity** must be stable across runs and unique per record; it is what
  makes re-runs skip completed work. Never derive it from a position in the file
  or from message count.
- **Outcome** is optional. When set, the built-in `evolve.guidelines` processor
  sets `evidence` to `success` or `failure` on every guideline it generates from
  the record. An outcome added after a record was
  mined needs a new `batch.revision`, or the record is skipped.
- Messages must be JSON-serializable; `--dry-run` checks this.

To take `--adapter-option` settings, also implement `configure(options)`, which
validates the `KEY=VALUE` strings and returns a configured copy (see
`ConfigurableAdapter` in `adapters/base.py` and `adapters/cuga.py`).
`option_boolean` and `option_names` in `adapters/base.py` parse boolean and
comma-separated options strictly: a typo or an empty filter is an error.

Pass every step on. Bounding long runs is the extractor's job: its window
(`trajectory_max_steps`, `trajectory_tail_steps`) is set in the processing
profile, and a profile for a dataset with long runs should set a tail so their
ending is kept. One path does not apply the window yet: the accurate consistency
method (`guidelines_mode` `consistency` or `all` with `consistency_method:
accurate`) renders only the first 50 steps, whatever the profile sets, so it
still loses a long run's ending. With `EVOLVE_DEBUG_DIR` set, its debug dump also
grows with the square of the run's length.

Each adapter needs unit tests under `tests/` that use a tiny synthetic fixture,
never a copy of the real dataset. See `tests/fakes.py` and `tests/fixtures/`.

## Tests

```bash
uv run pytest -v experiments/
```

They use a filesystem backend, an echo processor and a scripted guideline
processor, with consolidation's clustering and merge mocked: no LLM calls, no
network.
