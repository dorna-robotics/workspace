"""Dispatch scheduler — choose the best allowed step each time something frees up.

The CP-SAT scheduler times a whole window up front: every step of every
item in the window, all the way to the phase goal, in one model. That
model grows with window width x protocol depth, which is why a big
protocol is cut into phases and hand-written cycles.

This scheduler never builds that model. It runs the window as an
event-driven simulation and, at every event (the robot or a device frees
up), asks the ROUTE what each item may do next and picks one:

    candidates   for every unit (the itemless run steps + each item) the
                 route's next step (``route._next_step``) whose ``pre``
                 holds — in the projected world (everything started so far
                 applied, so a seat taken is taken) AND in the settled
                 world (only what has finished, so a step never starts
                 before the step that enables it is done) — and whose
                 resources are free now. One step at a time per item.
    devices      steps that do not use the tool-holding resource (a shake,
                 a rest, a vortex run) start the moment they are allowed:
                 they compete for nothing the robot needs.
    look ahead   the robot does not choose only among what can start now.
                 A step that holds in the projected world and waits only on
                 steps that are running (a shake about to end, a prime) is
                 certain to be able to start, at a known moment: it is a
                 candidate too, with its wait. Holding the robot for it is
                 allowed only when it can start before the quickest of all
                 the candidates would be done — a longer wait is time in
                 which a whole step fits, so that step goes first and the
                 question is asked again after it (the conflict window of
                 an active schedule, Giffler & Thompson). The wait is never
                 a number someone tunes. When the robot is held, the tool
                 swap the step needs is placed to end as the step can start
                 (during the prime, not after it); the robot wakes then, and
                 everything is asked afresh.
    the robot    among its candidates, the RANKING picks — a key over a
                 Candidate (below), lowest first (``time``):
                   1. works at the bottleneck — the step holds a station
                      besides the robot (resource ("scale", "robot")), and
                      that station has at least as much work left as the
                      robot (so it mustn't sit idle)
                   2. feeds the bottleneck — the item's next route step is
                      a device step, and that device has at least as much
                      work left as the robot
                   3. robot time spent on nothing before it starts — the
                      tool swap, and the wait for a step that cannot start
                      yet (the swap runs during the wait: the longer of the
                      two). For a step that feeds a device the wait is not
                      counted: a device set running is worth it
                   4. feeds a device — the item's next route step is a
                      device step (the load before a shake)
                   5. most device time still ahead on the item's route —
                      its devices run while the robot does the rest
                   6. soonest device run — the least robot work left before
                      the device run ahead of the item can start, its whole
                      group's (a group of one runs before a group of four)
                   7. furthest along the route
                   8. item order, then route order (deterministic)
                 "Work left" on a resource is the summed durations of the
                 route steps every unit still has ahead on it; a device run
                 that serves several items (a shake runs its whole group) is
                 one run, counted once — the route says which items share
                 it: after the step for one, its effects already hold for
                 the others. Feeding any device ahead of a tool swap (the
                 ranking up to 2026-10) lost most where devices are few and
                 short: a device only jumps the swap when it is the
                 bottleneck. Measured against the exact optimum (CP-SAT) on
                 random instances — single-item devices and stations, and
                 group devices with seats (``tests/dispatch_bench.py``: any
                 change to a ranking is scored there): a station step first
                 ALWAYS (not only at the bottleneck) lost 3% on average, and
                 so did making the robot wait for one; feeding a device
                 before the idle seconds, a liquid-change flag, "serves a
                 device", "same step as last" and "shorter first" changed
                 nothing or lost.

    two plans    a ranking is a greedy rule: right most of the time, and
                 wrong in ways another rule is not. The batch is planned
                 under two (``RANKINGS``) and the plan that ends soonest is
                 kept: ``time`` above, and ``soonest`` — bottleneck first,
                 then the device run that can start soonest (idle seconds
                 plus the robot work left before the run ahead of the item,
                 its whole group's). ``soonest`` alone is worse on big
                 batches, where the robot is what limits the run, and better
                 on small ones, where a device set running early is; the
                 better of the two is never worse than ``time``. Both obey
                 the same rules below, so either plan is one the tree runs.
                 Against the exact optimum: mean above optimum 2.5% -> 1.8%
                 (single-item devices), 3.3% -> 1.7% (group devices).

The scheduler and its rankings are one built-in thing, the platform's like
motion planning: no project replaces either (launch.yaml names no
``optimizer:`` and no ``scheduler: <file>.py`` — ``resolve()`` refuses them).

Three rules keep it general — the same for every project, nothing tuned
per route:

    hold         never hold one capacity while waiting on another (hold-and-
                 wait is the deadlock): a step that takes a capacity (the
                 hand, a seat) — robot or device — walks its item forward
                 alone on the projected world; stuck before it gives the
                 capacity back, and a capacity is all it is missing, it
                 waits. Stuck on anything else (a group still filling) is
                 fine. "All it is missing" is asked, not remembered: the
                 item's steps say which facts they looked for and did not
                 find, the capacity facts among them are put in the world,
                 and the steps are asked again — until one applies (it was
                 waiting on a capacity) or none names another. So it holds
                 from any world, a replan's too, where capacities are
                 already taken when planning starts. The walk is the item's
                 route at most; a pre()/eff() that raises is the route's
                 error.
                 A group is one waiting party. An item that sits on a seat
                 waiting for a run it shares (its group still filling) has
                 the items sharing that run walk forward too. If one of
                 them is missing only a capacity, every unit walks (the
                 route's own order): the holder may be about to give it
                 back — a seat beside a group that is running is loaded
                 ahead — or it is waiting, in its turn, on this item. Then
                 the group cannot get on: the same hold-and-wait, one item
                 removed, and the step waits. So two half-loaded groups on
                 one device, each holding the seats the other needs, never
                 happen.
    stuck        if nothing can start and nothing runs, the route's own
                 one-step-at-a-time sequence (``plan_route``'s order: the
                 unit furthest along that can move) is run from the world as
                 it stands: its first step starts, or — no sequence reaches
                 the goal — the batch is named as unable to finish.
    running      a step never starts while it would undo a fact a running
                 step reads (``step_facts`` — the same pre/eff sets the
                 tree's ``build_ordering`` holds its leaves on), so the
                 timing is one the tree runs as scheduled.
    again        a step may run again once its last run has finished — the
                 whole run is one plan, so a run-level step whose span opens
                 twice (bna's A1 source tube: opened for the surrogate, again
                 for the internal standard) is simply offered again; the
                 tree tells the runs apart (``builder.entry_keys``). A step
                 that changes nothing is the route's error: its ``pre()``
                 would hold forever.

Phases: none. The whole route is one set of candidates; a barrier the
process needs (every tube weighed before any is heated) is the waiting
step's own ``pre()``.

Same state in, same schedule out. The result has the scheduler's usual
shape — ``(plan, schedule, swaps)`` — so ``bt.replay`` re-checks it
against the real pre()/eff() exactly like a CP-SAT window.
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from workspace.planner.plan_scheduler import ActionMeta, _resources
from workspace.planner.route import Asked, FactMemo, RouteError, Step, Template

TOOL_RESOURCE = "robot"

State = FrozenSet[Tuple[Any, ...]]
# step_facts(step, state) -> {"pre_pos", "pre_neg", "added", "removed"}: the
# step's declared facts in that world (bt.dsl._walk_plan_metas for one step).
StepFacts = Callable[[Step, State], Dict[str, set]]


class DispatchStall(RouteError):
    """Nothing can start and nothing is running, yet the goal is not reached."""


def _no_change(step: Step, unit: Any) -> RouteError:
    who = "the run" if unit is None else f"item {unit!r}"
    return RouteError(
        f"{step!r} for {who} changes nothing, yet its pre() holds — it would run "
        f"forever: a step's pre() must be false once its effects hold (guard it "
        f"with the negation of a fact it asserts)."
    )


# The longest the route's own sequence may run before it is called a loop
# (steps that undo each other without end) rather than a batch.
_FINISH_LIMIT = 200000


@dataclass(frozen=True)
class Candidate:
    """One robot step the ranking may pick: one that can start now, or one
    that is certain to be able to in ``wait_s`` seconds (it only waits on
    steps that are running, whose ends are known)."""
    step: Step                 # the grounded step (name, params)
    item: Any                  # its item (None: a run-level step)
    item_pos: int              # the item's place in the batch
    index: int                 # its place in the route (higher = further along)
    duration: float            # seconds, the action's estimate
    swap_s: float              # tool swap seconds it needs first (0: none)
    finish: float              # when it would end if the robot took it now
    feeds_device: bool         # the item's next step is a device's (load before a shake)
    feeds_bottleneck: bool = False   # feeds a device with at least the robot's work left
    at_bottleneck: bool = False      # holds a station (besides the robot) with at least the robot's work left
    wait_s: float = 0.0              # seconds until it can start (0: now)
    device_ahead_s: float = 0.0      # device seconds still ahead on the item's route, after this step
    run_in_s: float = float("inf")   # robot seconds still to do before the device run ahead of it can start


def time(c: Candidate):
    """The ranking: keep the bottleneck busy (work at it, then load it), then
    the least robot time spent on nothing before the step starts, keep
    devices fed, the item with the most device time still ahead, the device
    run that can start soonest, finish items.

    Time spent on nothing is the tool swap and the wait for a step that
    cannot start yet; the swap runs during the wait, so it is the longer of
    the two. For a step that feeds a device the wait is not counted: a
    device set running is worth a short wait, and the wait is short — the
    look-ahead only offers a step that can start before any other could be
    done."""
    idle_s = c.swap_s if c.feeds_device else max(c.swap_s, c.wait_s)
    return (not c.at_bottleneck, not c.feeds_bottleneck, idle_s, not c.feeds_device,
            -c.device_ahead_s, c.run_in_s, -c.index, c.item_pos, c.index)


def soonest(c: Candidate):
    """The second ranking: keep the bottleneck busy, then the device run that
    can start soonest — the robot time on nothing before the step plus the
    robot work left before the run ahead of its item (its whole group's);
    a step with no device ahead of it last; then finish items."""
    no_run = c.run_in_s == float("inf")
    return (not c.at_bottleneck, not c.feeds_bottleneck, no_run,
            max(c.swap_s, c.wait_s) + (0.0 if no_run else c.run_in_s), -c.index, c.item_pos, c.index)


# The batch is planned under each of these and the shortest plan is kept
# (a tie: the earlier ranking's).
RANKINGS = (time, soonest)


def resolve(launch: Dict[str, Any], project_dir=None):
    """The scheduler for a project: always the built-in ``dispatch`` with its
    own rankings. A launch.yaml that asks for a project optimizer or a
    scheduler file is refused — the scheduler is the platform's.
    Returns (dispatch_fn, key_fn) — key_fn None: the built-in rankings."""
    sched = str((launch or {}).get("scheduler") or "dispatch")
    opt = (launch or {}).get("optimizer")
    if sched.endswith(".py") or (opt and str(opt) != "time"):
        raise ValueError("the scheduler is built in: a project can't bring its own scheduler or optimizer "
                         "(remove 'optimizer:' and use 'scheduler: dispatch' in launch.yaml)")
    return dispatch, None


def least_possible(schedule, meta: Dict[str, ActionMeta], *, initial_tool: Optional[str] = None,
                   tool_resource: str = TOOL_RESOURCE) -> Tuple[float, str]:
    """A time no schedule of these steps can end before: the busiest
    resource's own work, its steps one after the other — for the robot with
    the fewest tool changes they allow (each tool it does not start with,
    picked up once). ``schedule`` rows are ``(name, item, start)``. Returns
    ``(seconds, resource)``. How far a plan ends past it is the most the plan
    can be from the best one; the real distance is smaller wherever that
    resource must also wait for another."""
    work: Dict[str, float] = {}
    tools: Dict[Optional[str], float] = {}
    for name, _, _ in schedule:
        m = meta[name]
        holds = set(_resources(m.resource) or (tool_resource,))
        if m.tool_required:
            holds.add(tool_resource)
            tools[m.tool] = min(tools.get(m.tool, float("inf")), float(m.tool_swap_duration))
        for r in holds:
            work[r] = work.get(r, 0.0) + max(1, int(m.duration))
    if tools:
        work[tool_resource] = work.get(tool_resource, 0.0) + sum(s for t, s in tools.items() if t != initial_tool)
    busiest = max(sorted(work), key=lambda r: work[r])
    return work[busiest], busiest


def _fs(state) -> State:
    return state if isinstance(state, frozenset) else frozenset(state)


def dispatch(
    templates: Sequence[Template],
    state,
    goal,
    items: Sequence[Any],
    meta: Dict[str, ActionMeta],
    *,
    step_facts: StepFacts,
    initial_tool: Optional[str] = None,
    capacity_names: Sequence[str] = (),
    tool_resource: str = TOOL_RESOURCE,
    optimizer: Optional[Callable[[Candidate], Any]] = None,
) -> Tuple[List[Step], List[Tuple[str, int, float]], List[Tuple[float, Optional[str], Optional[str], int]], Optional[str]]:
    """Plan the window to ``goal``: under each of the scheduler's rankings
    (``RANKINGS``), the plan that ends soonest kept — or under ``optimizer``
    alone, when one is given (a test's, a benchmark's). Returns what
    :func:`_run` does: (plan, schedule, swaps, tool at the end)."""
    memo = FactMemo()                      # pre() answers hold for every ranking: one memo for the call
    best = None
    for key in ((optimizer,) if optimizer else RANKINGS):
        res = _run(templates, state, goal, items, meta, key, memo, step_facts=step_facts,
                   initial_tool=initial_tool, capacity_names=capacity_names, tool_resource=tool_resource)
        end = max((t + max(1, int(meta[name].duration)) for name, _, t in res[1]), default=0.0)
        if best is None or end < best[0] - 1e-9:
            best = (end, res)
    return best[1]


def _run(
    templates: Sequence[Template],
    state,
    goal,
    items: Sequence[Any],
    meta: Dict[str, ActionMeta],
    key_of: Callable[[Candidate], Any],
    memo: FactMemo,
    *,
    step_facts: StepFacts,
    initial_tool: Optional[str] = None,
    capacity_names: Sequence[str] = (),
    tool_resource: str = TOOL_RESOURCE,
) -> Tuple[List[Step], List[Tuple[str, int, float]], List[Tuple[float, Optional[str], Optional[str], int]], Optional[str]]:
    """Run the window to ``goal`` under one ranking. Returns (plan, schedule,
    swaps, tool at the end).

    ``schedule`` rows are ``(name, item, start seconds from 0)`` in plan
    order — the item as the other schedulers give it (the step's item
    parameter, 0 for a run-level step), which is what the tree names its
    leaves by (``prime(t0)``) and matches its precedence edges to;
    ``swaps`` rows ``(start, from tool, to tool, seconds)`` — the same
    shapes ``schedule_cpsat`` returns.

    Raises :class:`DispatchStall` when the route cannot finish the batch
    from ``state`` (checked before the first step), and the route's named
    error when a step applies again after it ran.
    """
    settled = _fs(state)                       # what has finished
    proj = settled                             # plus everything started
    units: List[Any] = [None] + list(items)
    place = {u: k for k, u in enumerate(units)}
    index = {t.name: i for i, t in enumerate(templates)}
    caps = set(capacity_names)

    def _rs(name):
        """The resources a step holds — as the tree runs it: none declared
        is the robot (launcher's ``action_resources``)."""
        return _resources(meta[name].resource) or (tool_resource,)

    # Device steps start the moment they are allowed. A step that declares a
    # tool (even None: put it down) is not one: the robot must hold that tool
    # through it, so it is ordered with the robot's work like a robot step —
    # as CP-SAT orders every tool-declaring action against the robot's.
    device_steps = {t.name for t in templates
                    if meta.get(t.name) and tool_resource not in _rs(t.name)
                    and not meta[t.name].tool_required}

    # Bindings per unit. A template whose param_iter is the default (the
    # window's objects, fixed for this call) is enumerated once: doing it
    # for every unit at every event was nearly all of the time. One that
    # overrides param_iter (state-dependent) is enumerated on the world it
    # is asked about, as route._bindings_for does.
    def _group(params_iter):
        per: Dict[Any, List[Tuple[Any, ...]]] = {}
        for params in params_iter:
            params = tuple(params)
            per.setdefault(params[0] if params else None, []).append(params)
        return per

    static = {t.name: _group(t.param_iter(settled)) for t in templates if t.static_params}

    def bindings(t, st_, unit):
        per = static.get(t.name)
        if per is None:
            per = _group(t.param_iter(st_))
        if unit is None:
            return [p for p in per.get(None, ()) if not p]
        return per.get(unit, ())

    # Every pre() here is asked through the memo (route.FactMemo): an answer
    # is kept with the facts it rests on and reused on any world where those
    # are unchanged. One start changes a handful of facts, so nearly every
    # question the next pass asks — each step's pre, each unit's next step —
    # was already answered: the memo is told each time the projected world
    # moves (memo.move) and re-asks only what that touched. Without it the
    # scheduler evaluated every route step's pre for every unit at every
    # event (1.1 M pre() calls for 700 steps: 97% of its time).
    memo.move(proj)                        # the projected world is the one asked about most
    by_name = {t.name: t for t in templates}
    # A unit's next step rests on pre() answers alone when every template's
    # bindings are fixed for this call; a state-dependent param_iter is asked
    # afresh each time.
    fixed_bindings = all(t.static_params for t in templates)

    def pre_of(t, params, st_):
        """``t.pre`` for ``params`` in the world ``st_``."""
        try:
            return memo.get((t.name, params), st_, t.pre, params)
        except RouteError:
            raise
        except Exception as ex:
            raise RouteError(f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}") from ex

    def _scan(st_, unit):
        for t in templates:
            for params in bindings(t, st_, unit):
                if pre_of(t, params, st_):
                    return t.ground(params)
        return None

    # With fixed bindings a unit's steps are one list, in route order, made
    # once: the scan is the scheduler's innermost loop.
    steps_of = ({u: [((t.name, p), t, p) for t in templates for p in bindings(t, settled, u)] for u in units}
                if fixed_bindings else {})

    def _scan_fixed(st_, unit):
        get = memo.get
        t = params = None
        try:
            for key, t, params in steps_of[unit]:
                if get(key, st_, t.pre, params):
                    return t.ground(params)
        except RouteError:
            raise
        except Exception as ex:
            raise RouteError(f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}") from ex
        return None

    def next_step(st_, unit):
        """route._next_step: the first route step that applies to ``unit``
        in ``st_``."""
        if fixed_bindings:
            return memo.over(unit, st_, _scan_fixed, unit)
        return _scan(st_, unit)

    def effects_hold(t, st_, params):
        """Do the step's effects already hold in ``st_``? (It is behind.)"""
        try:
            return t.eff(st_, params) == st_
        except Exception:
            return False

    def progress(st_, unit):
        """route._progress: the highest route index whose effects already
        hold for the unit — where a replan from an observed world finds it."""
        if unit is None:
            return -1
        best = -1
        for i, t in enumerate(templates):
            for params in bindings(t, st_, unit):
                if effects_hold(t, st_, params):
                    best = i
                break
        return best

    # Each unit's route position (the index after its last step): read from
    # the facts at the start, so a replan mid-batch knows what is behind.
    unit_pos: Dict[Any, int] = {u: progress(settled, u) + 1 for u in units}

    # ── finish: the route's own one-step-at-a-time order ────────────────
    def route_next(st_, pos, among=None):
        """The step the route takes next from ``st_``: the unit furthest
        along that can move, ties to the earlier unit; the run's itemless
        steps rank as an item at the start (plan_route's key). ``among``:
        only these units (their places in ``units``) may move."""
        order = sorted(range(len(units)) if among is None else among,
                       key=lambda k: (-(pos[units[k]] - 1 if units[k] is not None else -1), k))
        for k in order:
            st = next_step(st_, units[k])
            if st is not None:
                return units[k], st
        return None, None

    def finish(st_, pos):
        """stuck: the route's sequence from ``st_`` to the goal, one step at a
        time, as ``[(unit, step), ...]`` — or None when it cannot reach it."""
        sim, pos = st_, dict(pos)
        steps: List[Tuple[Any, Step]] = []
        while not goal(sim):
            unit, st = route_next(sim, pos)
            if st is None:
                return None
            nxt = _fs(st.eff(sim))
            if nxt == sim:
                raise _no_change(st, unit)
            if len(steps) >= _FINISH_LIMIT:
                raise DispatchStall(f"dispatch: the route runs {_FINISH_LIMIT} steps without reaching "
                                    f"the goal — steps that undo each other (last: {st!r})")
            sim = nxt
            if unit is not None:
                pos[unit] = index[st.name] + 1
            steps.append((unit, st))
        return steps

    def _held_up(world, unit):
        asking = isinstance(world, Asked)      # the memo's world: it notes what the answer rests on
        real = world.real if asking else world
        put: set = set()                       # the capacity facts put in the world so far
        while True:
            there = real | put if put else real
            missing = set()
            for t in templates:
                for params in bindings(t, there, unit):
                    asked = Asked(there)
                    try:
                        applies = t.pre(asked, params)
                    except RouteError:
                        raise
                    except Exception as ex:
                        raise RouteError(f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}") from ex
                    if asking:                 # a fact put in was not asked of the world: the rest was
                        world.note(f for f in asked.reads if f not in put)
                        if asked.nonempty is not None:
                            bool(world)
                        if asked.whole:
                            world.whole = True
                    if applies:
                        return True
                    missing.update(f for f, was in asked.reads.items() if not was and f[0] in caps)
            if not missing:
                return False
            put |= missing

    def held_up(st_, unit):
        """Nothing of ``unit`` applies in ``st_``: is a capacity all it is
        missing? Its steps are asked what they looked for and did not find
        (route.Asked); the capacity facts among those are put in the world
        and the steps asked again, until one applies (yes) or none names
        another (no). Remembered like a pre(), by the facts it asked about:
        the same question comes back at every event an item waits through."""
        if fixed_bindings:
            return memo.get(("held up", unit), st_, _held_up, unit)
        return _held_up(st_, unit)

    def effect(step, st_):
        try:
            return _fs(step.eff(st_))
        except Exception as ex:
            raise RouteError(f"{step!r}: eff() raised {type(ex).__name__}: {ex}") from ex

    def group_walk(sim, unit, i):
        """``unit`` (last step: route index ``i``) can do nothing in ``sim``
        and holds a capacity. If it waits for a device run it shares, the
        units sharing that run walk forward (the route's order, the run's
        itemless steps with them) until it can move or none of them can.
        If one of them is then missing only a capacity, every unit walks:
        whoever holds that capacity may be about to give it back (a group
        being unloaded) — or is waiting, in its turn, on this one.
        Returns ``(world, what)``: "moves" — it can, in ``world``; "held up"
        — it cannot even when every unit has done all it can; "waits" — its
        group is stuck on something that is not a capacity."""
        d = run_ahead[unit][i + 1]
        mates = [u for u in sharers[(templates[d].name, unit)] if u != unit] if d is not None else []
        if not mates:
            return sim, "waits"
        pos = dict(unit_pos)
        try:
            for walkers in ([0] + [place[u] for u in mates], None):    # units[0] is the run (None)
                for _ in range(len(templates) * len(units)):           # at most their routes
                    memo.move(sim)             # the walk is the world asked about while it lasts
                    if next_step(sim, unit) is not None:
                        return sim, "moves"
                    u, st = route_next(sim, pos, walkers)
                    if st is None:
                        break
                    nxt = effect(st, sim)
                    if nxt == sim:
                        raise _no_change(st, u)
                    sim = nxt
                    if u is not None:
                        pos[u] = index[st.name] + 1
                if not any(next_step(sim, u) is None and held_up(sim, u) for u in mates):
                    return sim, "waits"
            return sim, "held up"
        finally:
            memo.move(proj)

    def hold_ok(step, unit):
        """hold: may ``step`` take the capacity it takes? Its item walks
        forward alone from the world it leaves, at most its route's length,
        until the capacity is back. Where it can do nothing:
          - only a capacity is missing: a hold-and-wait — no
          - it waits for a run it shares (a group still filling): the items
            sharing the run walk too (``group_walk``). One of them missing a
            capacity that nobody is about to give back is the same
            hold-and-wait, one item removed — no
          - anything else is fine.
        The capacity back is not the end of it when the item took another on
        the way and sits on it (picked: the hand is back once it is on the
        seat): the group is asked there too."""
        if unit is None or not caps:
            return True
        sim = effect(step, proj)
        held = [f for f in proj - sim if f[0] in caps]
        if not held:
            return True
        taken: set = set()                   # capacities taken on the way and not given back
        last = step
        for _ in range(len(templates)):
            back = all(f in sim for f in held)
            if back and not taken:
                return True
            nxt = next_step(sim, unit)
            if nxt is None:
                if not back and held_up(sim, unit):
                    return False
                world, what = group_walk(sim, unit, index[last.name])
                if back or what != "moves":
                    return what != "held up"
                sim = world
                continue
            if back:
                return True
            new = effect(nxt, sim)
            taken = {f for f in taken if f not in new} | {f for f in sim - new if f[0] in caps}
            sim, last = new, nxt
        return True                          # held through its whole route (a seat it keeps)

    def stall_message(head):
        lines = []
        for unit in units:
            st = next_step(proj, unit)
            who = "run" if unit is None else f"item {unit!r}"
            lines.append(f"{who}: next {st!r}" if st is not None else f"{who}: nothing allowed")
        recent = ", ".join(repr(s_) for s_ in plan[-12:])
        return head + "\n  " + "\n  ".join(lines) + (f"\n  last started: {recent}" if recent else "")

    # Work left per resource, for "is that device the bottleneck?": each
    # unit's route from its next position on (the steps that bind to it),
    # summed per device and for the robot. Suffix sums, worked out once.
    def _res_of(name):
        rs = [r for r in _rs(name) if r != tool_resource]
        return tuple(rs) if name in device_steps else (tool_resource,)
    #
    # One run of a device step can serve several items (a shake runs its
    # whole group, whichever item it is started for). The route says which:
    # after the step for one unit its effects already hold for the others —
    # the test ``progress`` reads a unit's position by. ``sharers`` gives the
    # units of a (step, unit)'s run; its seconds are work left once, under
    # the first of them.
    sharers: Dict[Tuple[str, Any], List[Any]] = {}
    for t in templates:
        if t.name not in device_steps:
            continue
        runs: List[Tuple[State, List[Any]]] = []
        for unit in units:
            for params in bindings(t, settled, unit):
                run = next((members for world, members in runs if effects_hold(t, world, params)), None)
                if run is None:
                    run = [unit]
                    try:
                        runs.append((_fs(t.eff(settled, params)), run))
                    except Exception:
                        pass                    # not a step to be run from this world: a run of its own
                else:
                    run.append(unit)
                sharers[(t.name, unit)] = run
                break
    # … and, with them, each unit's next route step after a given one: the
    # next template that binds to it (None at the end of its route), the
    # device seconds ahead on its own route (a shared run is ahead of every
    # item in it), its next device step, and the robot seconds from each step
    # (included) to that one.
    suffix: Dict[Any, List[Dict[str, float]]] = {}
    after: Dict[Any, List[Optional[str]]] = {}
    device_ahead: Dict[Any, List[float]] = {}
    run_ahead: Dict[Any, List[Optional[int]]] = {}      # the unit's next device step from a route index on
    to_run: Dict[Any, List[float]] = {}
    for unit in units:
        acc: Dict[str, float] = {}
        rows: List[Dict[str, float]] = [dict()] * (len(templates) + 1)
        nxt_name: Optional[str] = None
        nxts: List[Optional[str]] = [None] * len(templates)
        ahead = 0.0
        aheads: List[float] = [ahead] * (len(templates) + 1)
        run: Optional[int] = None
        runs_: List[Optional[int]] = [run] * (len(templates) + 2)
        reach = float("inf")
        reaches: List[float] = [reach] * (len(templates) + 1)
        for j in range(len(templates) - 1, -1, -1):
            t = templates[j]
            nxts[j] = nxt_name
            if bindings(t, settled, unit):
                nxt_name = t.name
                if meta.get(t.name):
                    dur = float(meta[t.name].duration)
                    if t.name in device_steps:
                        ahead, run, reach = ahead + dur, j, 0.0
                    else:
                        reach += dur
                    if t.name not in device_steps or sharers[(t.name, unit)][0] == unit:
                        acc = dict(acc)
                        for r in _res_of(t.name):
                            acc[r] = acc.get(r, 0.0) + dur
            rows[j] = acc
            aheads[j] = ahead
            runs_[j] = run
            reaches[j] = reach
        suffix[unit] = rows
        after[unit] = nxts
        device_ahead[unit] = aheads
        run_ahead[unit] = runs_
        to_run[unit] = reaches

    def run_in(unit, i):
        """The robot seconds still to do before the device run ahead of
        ``unit`` (at route step ``i``) can start: its own steps up to the
        run, and those of every unit the run is shared with."""
        d = run_ahead[unit][i]
        if d is None:
            return float("inf")
        total = to_run[unit][i]
        for u in sharers[(templates[d].name, unit)]:
            p = unit_pos[u]
            if u != unit and p <= d and run_ahead[u][p] == d:
                total += to_run[u][p]
        return total

    def work_left():
        tot: Dict[str, float] = {}
        for unit in units:
            for r, v in suffix[unit][min(unit_pos[unit], len(templates))].items():
                tot[r] = tot.get(r, 0.0) + v
        return tot

    plan: List[Step] = []
    sched: List[Tuple[str, int, float]] = []
    swaps: List[Tuple[float, Optional[str], Optional[str], int]] = []
    res_free: Dict[str, float] = {}
    unit_free: Dict[Any, float] = {}
    inflight: List[Tuple[float, int, Step]] = []   # heap of (end, seq, step)
    reads: Dict[int, Tuple[set, set, float]] = {}   # running step seq -> (facts it needs, facts it needs absent, its end)
    running: set = set()                            # (name, params) started and not finished
    tool = initial_tool
    now = 0.0
    seq = 0

    def settle_until(t):
        nonlocal settled
        while inflight and inflight[0][0] <= t + 1e-9:
            _, sq, st = heapq.heappop(inflight)
            reads.pop(sq, None)
            running.discard((st.name, st.params))     # finished: it may be offered again
            settled = _fs(st.eff(settled))

    def ready(unit):
        if unit_free.get(unit, 0.0) > now + 1e-9:
            return None
        step = next_step(proj, unit)
        if step is None:
            return None
        if (step.name, step.params) in running:
            return None
        if not pre_of(by_name[step.name], step.params, settled):   # its enabling step hasn't finished yet
            return None
        if step.name not in meta:
            return None
        if any(res_free.get(r, 0.0) > now + 1e-9 for r in _rs(step.name)):
            return None
        return step

    def undoes_running(step, at=None):
        """Would this step undo a fact a running step needs? (build_ordering's
        consumer-before-undoer edge: the tree would hold it anyway.) ``at``:
        asked for a start at that later moment — the steps still running then."""
        if not reads:
            return False
        f = step_facts(step, proj)
        return any((f["removed"] & need) or (f["added"] & absent)
                   for need, absent, end in reads.values() if at is None or end > at + 1e-9)

    def start(step, unit):
        nonlocal proj, tool, seq
        m = meta[step.name]
        t = now
        rs = _rs(step.name)
        if m.tool_required and m.tool != tool:
            swaps.append((t, tool, m.tool, m.tool_swap_duration))
            t += m.tool_swap_duration
            tool = m.tool
        end = t + max(1, int(m.duration))
        for r in rs:
            res_free[r] = end
        if m.tool_required:                   # the robot holds its tool through it
            res_free[tool_resource] = max(res_free.get(tool_resource, 0.0), end)
        unit_free[unit] = end
        unit_pos[unit] = index.get(step.name, 0) + 1
        for u in sharers.get((step.name, unit), ()):    # the run is behind every unit it serves
            unit_pos[u] = max(unit_pos[u], unit_pos[unit])
        f = step_facts(step, proj)
        reads[seq] = (set(f["pre_pos"]), set(f["pre_neg"]), end)
        nxt = _fs(step.eff(proj))
        if nxt == proj:
            raise _no_change(step, unit)
        proj = nxt
        memo.move(proj)
        running.add((step.name, step.params))
        try:
            raw = step.params[m.item_arg_index]
            item = raw if isinstance(raw, int) else int(raw)
        except (IndexError, ValueError, TypeError):
            item = 0
        sched.append((step.name, item, t))
        plan.append(step)
        heapq.heappush(inflight, (end, seq, step))
        seq += 1

    def candidate(item_pos, unit, step, left, at):
        i = index.get(step.name, 0)
        m = meta[step.name]
        nxt = after[unit][i]                   # the unit's next route step
        feeds = nxt in device_steps
        robot_left = left.get(tool_resource, 0.0)
        swap_s = float(m.tool_swap_duration) if (m.tool_required and m.tool != tool) else 0.0
        wait_s = max(0.0, at - now)
        return Candidate(
            step=step, item=unit, item_pos=item_pos, index=i, duration=float(m.duration), swap_s=swap_s,
            finish=now + max(swap_s, wait_s) + max(1, int(m.duration)), wait_s=wait_s,
            device_ahead_s=device_ahead[unit][min(i + 1, len(templates))], run_in_s=run_in(unit, i),
            feeds_device=feeds,
            feeds_bottleneck=feeds and max((left.get(r, 0.0) for r in _res_of(nxt)), default=0.0) >= robot_left,
            at_bottleneck=max((left.get(r, 0.0) for r in _rs(step.name) if r != tool_resource),
                              default=-1.0) >= robot_left)

    def startable(step, unit):
        """Still allowed now (an earlier start this pass may have changed the
        world or taken a station), undoes nothing running, and no hold-and-wait."""
        if unit_free.get(unit, 0.0) > now + 1e-9:
            return False
        t = by_name[step.name]
        if not (pre_of(t, step.params, proj) and pre_of(t, step.params, settled)):
            return False
        if any(res_free.get(r, 0.0) > now + 1e-9 for r in _rs(step.name)):
            return False
        return not undoes_running(step) and hold_ok(step, unit)

    def coming(unit, worlds):
        """look ahead: the unit's next robot step when it cannot start yet but
        is certain to — it holds in the projected world and waits only on
        steps that are running — and the moment it can: ``(step, time)``.
        ``worlds``: the settled world after each running step's end, in order."""
        step = next_step(proj, unit)
        if step is None or step.name not in meta or step.name in device_steps:
            return None
        if (step.name, step.params) in running:
            return None
        at = max([now, unit_free.get(unit, 0.0)]
                 + [res_free.get(r, 0.0) for r in _rs(step.name) if r != tool_resource])
        t = by_name[step.name]
        w = settled
        for end, world in worlds:
            if end > at + 1e-9:
                if pre_of(t, step.params, w):
                    break
                at = end
            w = world
        else:
            if not pre_of(t, step.params, w):
                return None
        return (step, at) if at > now + 1e-9 else None

    def comes(step, unit, at):
        """May the robot hold itself for ``step``, due at ``at``? The checks a
        start makes that do not depend on the wait: nothing still running then
        is undone, and no hold-and-wait."""
        return not undoes_running(step, at) and hold_ok(step, unit)

    def swap_for(step):
        """The robot changes to ``step``'s tool now, ahead of the step."""
        nonlocal tool
        m = meta[step.name]
        swaps.append((now, tool, m.tool, m.tool_swap_duration))
        tool = m.tool
        res_free[tool_resource] = now + m.tool_swap_duration

    guard = 0
    while True:
        guard += 1
        if guard > 200000:
            raise DispatchStall("dispatch: too many events — aborting")
        settle_until(now)
        done_starting = goal(proj)
        started = False
        wake = None
        if not done_starting:
            # one pass over the units: devices start at once (they take
            # nothing the robot needs); the robot's candidates are ranked
            robot_free = res_free.get(tool_resource, 0.0) <= now + 1e-9
            cands = []
            for pos, unit in enumerate(units):
                st = ready(unit)
                if st is None:
                    continue
                if st.name in device_steps:
                    if startable(st, unit):
                        start(st, unit)
                        started = True
                elif robot_free:
                    cands.append((pos, unit, st))
            later = []
            if robot_free:
                # look ahead: with the steps that can start now, those certain
                # to be able to soon. One is worth holding the robot for only
                # if it can start before the quickest of them all would be
                # done — a longer wait is time in which a whole step fits.
                if inflight:
                    worlds, w = [], settled
                    for end, _, st in sorted(inflight):
                        w = _fs(st.eff(w))
                        worlds.append((end, w))
                    ready_now = {unit for _, unit, _ in cands}
                    for pos, unit in enumerate(units):
                        if unit not in ready_now:
                            c = coming(unit, worlds)
                            if c is not None:
                                later.append((pos, unit, c[0], c[1]))
            if robot_free and (cands or later):
                left = work_left()
                pool = [candidate(pos, unit, st, left, now) for pos, unit, st in cands]
                pool += [candidate(pos, unit, st, left, at) for pos, unit, st, at in later]
                quickest = min(c.finish for c in pool)
                ranked = sorted((c for c in pool
                                 if not c.wait_s or now + max(c.swap_s, c.wait_s) < quickest - 1e-9), key=key_of)
                for c in ranked:
                    if not c.wait_s:
                        if startable(c.step, c.item):
                            start(c.step, c.item)
                            started = True
                            break
                    elif comes(c.step, c.item, now + c.wait_s):
                        # the robot is held for it: its swap ends as it can start
                        if c.swap_s and c.swap_s >= c.wait_s - 1e-9:
                            swap_for(c.step)
                            started = True
                        else:
                            wake = now + c.wait_s - c.swap_s
                        break
        if started:
            continue
        if done_starting and not inflight:
            break
        # advance to the next event
        nxt_times = [e for e, _, _ in inflight]
        nxt_times += [t for t in res_free.values() if t > now + 1e-9]
        nxt_times += [t for t in unit_free.values() if t > now + 1e-9]
        if wake is not None:
            nxt_times.append(wake)
        future = [t for t in nxt_times if t > now + 1e-9]
        if not future:
            if goal(proj):
                break
            # stuck: nothing runs, so settled == proj and every resource is
            # free. The route's own sequence from here: its first step starts.
            seq_ = finish(proj, unit_pos)
            if seq_:
                unit, st = seq_[0]
                if st.name in meta:
                    start(st, unit)
                    continue
            raise DispatchStall(stall_message(
                "dispatch: nothing can start and nothing is running, and the route's own "
                "one-step-at-a-time sequence cannot reach the goal from here."))
        now = min(future)
    return plan, sched, swaps, tool
