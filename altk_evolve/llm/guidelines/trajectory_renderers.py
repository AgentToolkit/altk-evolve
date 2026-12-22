"""Named trajectory renderers for consistency guideline generation.

`generate_consistency_guidelines` and `generate_consistency_guidelines_fast` accept a
`trajectory_renderer` callable that replaces the default rendering of the trajectory block
in the generation prompt. A processing profile cannot hold a callable, so profiles name a
renderer instead (`GuidelineConfig.trajectory_renderer`) and the processor resolves it here.

A registered entry is a *factory*, called once per trajectory::

    factory(trajectory: dict, trajectory_ir: dict | None) -> renderer

`trajectory` is the processor's trajectory dict (`Trajectory.model_dump()`), and
`trajectory_ir` the IR built from its `inference_steps`, or None. The accurate method
analyses that IR in place, so by the time the renderer is called its steps carry their
consistency results (including per-field consistencies). The returned renderer has the
generator's renderer signature: ``renderer(messages, consistency_data, step_range=..., config=...)``.

Register in code with `register_trajectory_renderer`, or from an installed package through
the ``altk_evolve.trajectory_renderers`` entry-point group (the entry point loads the factory).
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Any, cast

from altk_evolve.schema.exceptions import EvolveException

Renderer = Callable[..., str | None]
RendererFactory = Callable[[dict[str, Any], dict[str, Any] | None], Renderer]

ENTRY_POINT_GROUP = "altk_evolve.trajectory_renderers"

_REGISTRY: dict[str, RendererFactory] = {}


def register_trajectory_renderer(name: str, factory: RendererFactory) -> None:
    """Register `factory` under `name`. Registering the same factory again is a no-op."""
    if not name or not name.strip():
        raise ValueError("A trajectory renderer needs a non-empty name")
    existing = _REGISTRY.get(name)
    if existing is not None and existing is not factory:
        raise EvolveException(f"Trajectory renderer {name!r} is already registered")
    _REGISTRY[name] = factory


def registered_trajectory_renderers() -> list[str]:
    """Names available now: registered in code, plus installed entry points."""
    return sorted({*_REGISTRY, *(entry.name for entry in entry_points(group=ENTRY_POINT_GROUP))})


def get_trajectory_renderer_factory(name: str) -> RendererFactory:
    """The factory registered as `name`, loading it from an entry point if needed."""
    factory = _REGISTRY.get(name)
    if factory is not None:
        return factory
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name == name:
            loaded = cast(RendererFactory, entry.load())
            register_trajectory_renderer(name, loaded)
            return loaded
    available = ", ".join(registered_trajectory_renderers()) or "none registered"
    raise EvolveException(f"Unknown trajectory renderer {name!r} (available: {available})")


def build_trajectory_renderer(name: str, trajectory: dict[str, Any], trajectory_ir: dict[str, Any] | None) -> Renderer:
    """Resolve `name` and build its renderer for this trajectory."""
    return get_trajectory_renderer_factory(name)(trajectory, trajectory_ir)
