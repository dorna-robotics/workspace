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
    the robot    among its candidates, the RANKING picks — a key over a
                 Candidate (below), lowest first (``time``):
                   1. works at the bottleneck — the step holds a station
                      besides the robot (resource ("scale", "robot")), and
                      that station has at least as much work left as the
                      robot (so it mustn't sit idle)
                   2. feeds the bottleneck — the item's next route step is
                      a device step, and that device has at least as much
                      work left as the robot
                   3. setup — the tool swap seconds it needs first (0: none)
                   4. feeds a device — the item's next route step is a
                      device step (the load before a shake)
                   5. furthest along the route
                   6. item order, then route order (deterministic)
                 "Work left" on a resource is the summed durations of the
                 route steps every unit still has ahead on it. Feeding any
                 device ahead of a tool swap (the ranking up to 2026-10)
                 lost most where devices are few and short: a device only
                 jumps the swap when it is the bottleneck. Measured against
                 the exact optimum (CP-SAT) on 425 random instances: a
                 station step first ALWAYS (not only at the bottleneck) lost
                 3% on average, and so did making the robot wait for one;
                 a liquid-change flag, "serves a device", "same step as last"
                 and "shorter first" changed nothing or lost.

The scheduler and its ranking are one built-in thing, the platform's like
motion planning: no project replaces either (launch.yaml names no
``optimizer:`` and no ``scheduler: <file>.py`` — ``resolve()`` refuses them).

Three rules keep it general — the same for every project, nothing tuned
per route:

    hold         never hold one capacity while waiting on another (hold-and-
                 wait is the deadlock): a step that takes a capacity (the
                 hand, a seat) — robot or device — walks its item forward
                 alone on the projected world; stuck before it gives the
                 capacity back, and a capacity is all it is missing, it
                 waits. Stuck on anything else (a bank still filling) is
                 fine. "All it is missing" is asked, not remembered: the
                 item's steps say which facts they looked for and did not
                 find, the capacity facts among them are put in the world,
                 and the steps are asked again — until one applies (it was
                 waiting on a capacity) or none names another. So it holds
                 from any world, a replan's too, where capacities are
                 already taken when planning starts. The walk is the item's
                 route at most; a pre()/eff() that raises is the route's
                 error.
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
    """One robot step the ranking may pick now."""
    step: Step                 # the grounded step (name, params)
    item: Any                  # its item (None: a run-level step)
    item_pos: int              # the item's place in the batch
    index: int                 # its place in the route (higher = further along)
    duration: float            # seconds, the action's estimate
    swap_s: float              # tool swap seconds it needs first (0: none)
    finish: float              # when it would end if started now
    feeds_device: bool         # the item's next step is a device's (load before a shake)
    feeds_bottleneck: bool = False   # feeds a device with at least the robot's work left
    at_bottleneck: bool = False      # holds a station (besides the robot) with at least the robot's work left


def time(c: Candidate):
    """The ranking: keep the bottleneck busy (work at it, then load it), then
    the least setup, keep devices fed, finish items."""
    return (not c.at_bottleneck, not c.feeds_bottleneck, c.swap_s, not c.feeds_device, -c.index,
            c.item_pos, c.index)


def resolve(launch: Dict[str, Any], project_dir=None):
    """The scheduler for a project: always the built-in ``dispatch`` with its
    ``time`` ranking. A launch.yaml that asks for a project optimizer or a
    scheduler file is refused — the scheduler is the platform's.
    Returns (dispatch_fn, key_fn)."""
    sched = str((launch or {}).get("scheduler") or "dispatch")
    opt = (launch or {}).get("optimizer")
    if sched.endswith(".py") or (opt and str(opt) != "time"):
        raise ValueError("the scheduler is built in: a project can't bring its own scheduler or optimizer "
                         "(remove 'optimizer:' and use 'scheduler: dispatch' in launch.yaml)")
    return dispatch, time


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
    """Run the window to ``goal``. Returns (plan, schedule, swaps, tool at the end).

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
    memo = FactMemo()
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

    def next_step(st_, unit):
        """route._next_step: the first route step that applies to ``unit``
        in ``st_``."""
        if fixed_bindings:
            return memo.over(unit, st_, _scan, unit)
        return _scan(st_, unit)

    def progress(st_, unit):
        """route._progress: the highest route index whose effects already
        hold for the unit — where a replan from an observed world finds it."""
        if unit is None:
            return -1
        best = -1
        for i, t in enumerate(templates):
            for params in bindings(t, st_, unit):
                try:
                    if t.eff(st_, params) == st_:
                        best = i
                except Exception:
                    pass
                break
        return best

    # Each unit's route position (the index after its last step): read from
    # the facts at the start, so a replan mid-batch knows what is behind.
    unit_pos: Dict[Any, int] = {u: progress(settled, u) + 1 for u in units}

    # ── finish: the route's own one-step-at-a-time order ────────────────
    def route_next(st_, pos):
        """The step the route takes next from ``st_``: the unit furthest
        along that can move, ties to the earlier unit; the run's itemless
        steps rank as an item at the start (plan_route's key)."""
        order = sorted(range(len(units)),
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

    def held_up(st_, unit):
        """Nothing of ``unit`` applies in ``st_``: is a capacity all it is
        missing? Its steps are asked what they looked for and did not find
        (route.Asked); the capacity facts among those are put in the world
        and the steps asked again, until one applies (yes) or none names
        another (no)."""
        world = st_
        while True:
            missing = set()
            for t in templates:
                for params in bindings(t, world, unit):
                    asked = Asked(world)
                    try:
                        applies = t.pre(asked, params)
                    except RouteError:
                        raise
                    except Exception as ex:
                        raise RouteError(f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}") from ex
                    if applies:
                        return True
                    missing.update(f for f, was in asked.reads.items() if not was and f[0] in caps)
            if not missing:
                return False
            world = world | missing

    def hold_ok(step, unit):
        """hold: may ``step`` take the capacity it takes? Its item walks
        forward alone from the world it leaves, at most its route's length;
        stuck before giving the capacity back with only a capacity missing
        is a hold-and-wait — no."""
        if unit is None or not caps:
            return True
        try:
            after = _fs(step.eff(proj))
        except Exception as ex:
            raise RouteError(f"{step!r}: eff() raised {type(ex).__name__}: {ex}") from ex
        held = [f for f in proj if f[0] in caps and f not in after]
        if not held:
            return True
        sim = after
        for _ in range(len(templates)):
            if all(f in sim for f in held):
                return True
            nxt = next_step(sim, unit)
            if nxt is None:
                return not held_up(sim, unit)
            try:
                sim = _fs(nxt.eff(sim))
            except Exception as ex:
                raise RouteError(f"{nxt!r}: eff() raised {type(ex).__name__}: {ex}") from ex
        return True                          # held through its whole route (a seat it keeps)

    def stall_message(head):
        lines = []
        for unit in units:
            st = next_step(proj, unit)
            who = "run" if unit is None else f"item {unit!r}"
            lines.append(f"{who}: next {st!r}" if st is not None else f"{who}: nothing allowed")
        recent = ", ".join(repr(s_) for s_ in plan[-12:])
        return head + "\n  " + "\n  ".join(lines) + (f"\n  last started: {recent}" if recent else "")

    key_of = optimizer or time

    # Work left per resource, for "is that device the bottleneck?": each
    # unit's route from its next position on (the steps that bind to it),
    # summed per device and for the robot. Suffix sums, worked out once.
    def _res_of(name):
        rs = [r for r in _rs(name) if r != tool_resource]
        return tuple(rs) if name in device_steps else (tool_resource,)
    # … and, with them, each unit's next route step after a given one: the
    # next template that binds to it (None at the end of its route).
    suffix: Dict[Any, List[Dict[str, float]]] = {}
    after: Dict[Any, List[Optional[str]]] = {}
    for unit in units:
        acc: Dict[str, float] = {}
        rows: List[Dict[str, float]] = [dict()] * (len(templates) + 1)
        nxt_name: Optional[str] = None
        nxts: List[Optional[str]] = [None] * len(templates)
        for j in range(len(templates) - 1, -1, -1):
            t = templates[j]
            nxts[j] = nxt_name
            if bindings(t, settled, unit):
                nxt_name = t.name
                if meta.get(t.name):
                    acc = dict(acc)
                    for r in _res_of(t.name):
                        acc[r] = acc.get(r, 0.0) + float(meta[t.name].duration)
            rows[j] = acc
        suffix[unit] = rows
        after[unit] = nxts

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
    reads: Dict[int, Tuple[set, set]] = {}          # running step seq -> (facts it needs, facts it needs absent)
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

    def undoes_running(step):
        """Would this step undo a fact a running step needs? (build_ordering's
        consumer-before-undoer edge: the tree would hold it anyway.)"""
        if not reads:
            return False
        f = step_facts(step, proj)
        return any((f["removed"] & need) or (f["added"] & absent) for need, absent in reads.values())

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
        f = step_facts(step, proj)
        reads[seq] = (set(f["pre_pos"]), set(f["pre_neg"]))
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

    def candidate(item_pos, unit, step, left):
        i = index.get(step.name, 0)
        m = meta[step.name]
        nxt = after[unit][i]                   # the unit's next route step
        feeds = nxt in device_steps
        robot_left = left.get(tool_resource, 0.0)
        swap_s = float(m.tool_swap_duration) if (m.tool_required and m.tool != tool) else 0.0
        return Candidate(
            step=step, item=unit, item_pos=item_pos, index=i, duration=float(m.duration), swap_s=swap_s,
            finish=now + swap_s + max(1, int(m.duration)),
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

    guard = 0
    while True:
        guard += 1
        if guard > 200000:
            raise DispatchStall("dispatch: too many events — aborting")
        settle_until(now)
        done_starting = goal(proj)
        started = False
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
            if robot_free and cands:
                left = work_left()
                ranked = sorted((candidate(pos, unit, st, left) for pos, unit, st in cands), key=key_of)
                for c in ranked:
                    if startable(c.step, c.item):
                        start(c.step, c.item)
                        started = True
                        break
        if started:
            continue
        if done_starting and not inflight:
            break
        # advance to the next event
        nxt_times = [e for e, _, _ in inflight]
        nxt_times += [t for t in res_free.values() if t > now + 1e-9]
        nxt_times += [t for t in unit_free.values() if t > now + 1e-9]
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
