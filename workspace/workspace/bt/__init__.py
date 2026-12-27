"""Workspace BT framework — Behaviour Tree execution layer.

Drop-in, opinionated wrapper around ``py_trees`` for lab-automation
projects. Provides:

* :class:`WorkspaceBehaviour`, :class:`RecipeAction`,
  :class:`PredicateCondition`, :class:`DeviceCondition` — base classes
  every project leaf subclasses.
* :class:`BTEngine` — the rate-controlled tick loop with runtime
  pause/resume/kill awareness and a replan-on-signal hook.
* :class:`ReplanRequested` — the signal a leaf raises to ask the engine
  for a tree rebuild.
* Helpers (:func:`guarded`, :func:`with_retry`, :func:`with_recovery`,
  :func:`replan_on_failure`, :func:`from_schedule`, …) — the tree
  patterns every project assembles.

See ``docs/bt-framework-guide.md`` for the discipline document
(authoring rules, naming conventions, project skeleton).
"""

from __future__ import annotations

from workspace.bt.behaviours import (
    DeviceCondition,
    PredicateCondition,
    RecipeAction,
    WorkspaceBehaviour,
    WorkspaceContext,
)
from workspace.bt.builder import (
    from_schedule,
    guarded,
    parallel_all,
    parallel_any,
    replan_on_failure,
    selector,
    sequence,
    with_recovery,
    with_retry,
)
from workspace.bt.engine import (
    BTEngine,
    EngineConfig,
    ReplanRequested,
)
from workspace.bt.dsl import (
    Action,
    ActionRegistry,
    Expr,
    Fact,
    Predicate,
    bind_conditions,
    make_predicate_condition,
    predicate,
    state_to_frozen,
)
from workspace.bt.watcher import Watcher
# Launcher helpers (load_recipes, load_checks, run_protocol,
# read_yaml_or_j2). Imported by each project's main.py — exposed here
# too for ``from workspace.bt import load_recipes`` convenience.
from workspace.bt.launcher import (
    load_checks,
    load_recipes,
    read_yaml_or_j2,
    run_protocol,
)
# The route: Phase (phases.py) and Protocol (the resolved ROUTE).
from workspace.bt.phase import Phase
from workspace.bt.protocol import Protocol, load_route
# Bench — one phase of a phased project from a notebook, the project as
# the only source of truth (``from workspace.bt import Bench``).
from workspace.bt.bench import Bench
# Remove — the platform-reserved ``removed(item)`` fact (bt/remove.py).
from workspace.bt.remove import removed


__all__ = [
    # behaviours
    "WorkspaceContext",
    "WorkspaceBehaviour",
    "RecipeAction",
    "PredicateCondition",
    "DeviceCondition",
    # engine
    "BTEngine",
    "EngineConfig",
    "ReplanRequested",
    # builder helpers
    "guarded",
    "with_retry",
    "with_recovery",
    "replan_on_failure",
    "sequence",
    "selector",
    "parallel_any",
    "parallel_all",
    "from_schedule",
    # DSL — the declarative authoring layer
    "Action",
    "Watcher",
    "ActionRegistry",
    "Expr",
    "Fact",
    "Predicate",
    "predicate",
    "bind_conditions",
    "make_predicate_condition",
    "state_to_frozen",
    # Launcher helpers (called from each project's main.py)
    "load_checks",
    "load_recipes",
    "read_yaml_or_j2",
    "run_protocol",
    # The route
    "Phase",
    "Protocol",
    "load_route",
    # Phase bench (notebooks)
    "Bench",
    # Remove (bt/remove.py)
    "removed",
]
