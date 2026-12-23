"""Reusing resamples from an earlier accurate consistency run (adapters' ``samples_from`` option).

Accurate consistency mining resamples every inference step, which is most of its cost. A step
that already carries ``sampling`` is not resampled again, so re-mining the same trajectories
with a changed prompt or renderer can reuse the samples an earlier run saved in its debug
directory (``EVOLVE_DEBUG_DIR``): the analysed IR, ``trajectory_ir.<id>_cns.json`` (written as
``trajectory_ir_<id>_cns.json`` before the separator changed).
"""

from __future__ import annotations

import json
from pathlib import Path


def cached_ir_steps(directory: Path, trace_id: str) -> list[dict] | None:
    """The analysed IR steps saved for ``trace_id`` beneath ``directory``, or None.

    ``directory`` is either a debug directory itself (``<dir>/trajectory_ir.<id>_cns.json``) or a
    directory of per-trajectory debug directories (``<dir>/<id>/trajectory_ir*_cns.json``).
    """
    names = (f"trajectory_ir.{trace_id}_cns.json", f"trajectory_ir_{trace_id}_cns.json")
    candidates = [directory / name for name in names]
    nested = directory / trace_id
    if nested.is_dir():
        candidates += sorted(nested.glob("trajectory_ir.*_cns.json")) + sorted(nested.glob("trajectory_ir_*_cns.json"))
    for path in candidates:
        if path.is_file():
            steps: list[dict] = json.loads(path.read_text())["steps"]
            return steps
    return None


def attach_cached_samples(steps: list[dict], cached_steps: list[dict]) -> int:
    """Give each step the first unused cached step's samples with the same name and recorded
    response; return how many steps got samples. Steps without a match are resampled."""
    unused = [step for step in cached_steps if "sampling" in step]
    attached = 0
    for step in steps:
        for index, old in enumerate(unused):
            if old.get("name") == step["name"] and old.get("raw_response") == step["raw_response"]:
                step["sampling"] = unused.pop(index)["sampling"]
                attached += 1
                break
    return attached
