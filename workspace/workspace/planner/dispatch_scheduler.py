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

    finish       a step that takes a capacity (the hand, a seat) starts only
                 if the batch can still finish from there, one step at a
                 time in the route's own order (the unit furthest along that
                 can move — ``plan_route``'s rule). That order is replayed
                 from the projected world: if it reaches the goal, the start
                 is safe. The first step of that replay is always safe, so
                 a batch the route can finish never stalls here.
    running      a step never starts while it would undo a fact a running
                 step reads (``step_facts`` — the same pre/eff sets the
                 tree's ``build_ordering`` holds its leaves on), so the
                 timing is one the tree runs as scheduled.
    once         a step applies once per item. One that applies again after
                 it ran is the route's named error (``route._repeat``), as
                 in ``plan_route``; a measure → adjust → measure loop is a
                 replan on the observed value, not a planned loop.

Phases: none. The whole route is one set of candidates; a barrier the
process needs (every tube weighed before any is heated) is the waiting
step's own ``pre()``.

Same state in, same schedule out. The result has the scheduler's usual
shape — ``(plan, schedule, swaps)`` — so ``bt.replay`` re-checks it
against the real pre()/eff() exactly like a CP-SAT window.
"""
from __future__ import annotations

import heapq
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from workspace.planner.plan_scheduler import ActionMeta, _resources
from workspace.planner.route import RouteError, Step, Template, _repeat

TOOL_RESOURCE = "robot"

State = FrozenSet[Tuple[Any, ...]]
# step_facts(step, state) -> {"pre_pos", "pre_neg", "added", "removed"}: the
# step's declared facts in that world (bt.dsl._walk_plan_metas for one step).
StepFacts = Callable[[Step, State], Dict[str, set]]


class DispatchStall(RouteError):
    """Nothing can start and nothing is running, yet the goal is not reached."""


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

    def next_step(st_, unit):
        """route._next_step: the first route step that applies to ``unit``
        in ``st_``."""
        for t in templates:
            for params in bindings(t, st_, unit):
                try:
                    ok = t.pre(st_, params)
                except Exception as ex:
                    raise RouteError(f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}") from ex
                if ok:
                    return t.ground(params)
        return None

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

    def finish(st_, pos, seen):
        """The route's sequence from ``st_`` to the goal, one step at a time,
        as ``(steps, states)`` — ``states[k]`` the world before ``steps[k]``,
        plus the world at the end — or None when the route cannot finish."""
        sim, pos, seen = st_, dict(pos), set(seen)
        steps: List[Tuple[Any, Step]] = []
        states: List[State] = [sim]
        while not goal(sim):
            unit, st = route_next(sim, pos)
            if st is None:
                return None
            if (st.name, st.params) in seen:
                raise _repeat(st, unit)
            seen.add((st.name, st.params))
            sim = _fs(st.eff(sim))
            if unit is not None:
                pos[unit] = index[st.name] + 1
            steps.append((unit, st))
            states.append(sim)
        return steps, states

    # The PROOF the batch can finish: a sequence from the projected world to
    # the goal (cert[0] — steps, cert[1] — the world before each, and at the
    # end; cert[1][0] is always ``proj``). Every start keeps one: the step
    # moved to the front of the current proof (cheap — the replay stops where
    # it rejoins the old sequence), else the route's sequence found anew from
    # the world it leaves; neither → the step waits.
    def moved_front(cert, unit, step):
        """The proof with ``step`` taken first: the old sequence replayed in
        its own order, a step that cannot go yet waiting until it can (the
        earliest waiting step always goes first). Done where it rejoins the
        old sequence — nothing waiting and the same world — or at the goal."""
        steps, states = cert
        k = next((j for j, (_, s_) in enumerate(steps) if s_ == step), None)
        if k is None:
            return None
        sim = _fs(step.eff(states[0]))
        new_steps: List[Tuple[Any, Step]] = [(unit, step)]
        new_states: List[State] = [states[0], sim]
        queue = deque(j for j in range(len(steps)) if j != k)
        waiting: List[int] = []
        while queue or waiting:
            if not waiting and queue and queue[0] > k and sim == states[queue[0]]:
                j = queue[0]                          # rejoined: the old tail holds as it was
                return new_steps + steps[j:], new_states[:-1] + states[j:]
            for j in waiting + ([queue[0]] if queue else []):
                u_, s_ = steps[j]
                try:
                    ok = s_.pre(sim)
                except Exception as ex:
                    raise RouteError(f"{s_!r}: pre() raised {type(ex).__name__}: {ex}") from ex
                if ok:
                    if queue and j == queue[0]:
                        queue.popleft()
                    else:
                        waiting.remove(j)
                    sim = _fs(s_.eff(sim))
                    new_steps.append((u_, s_))
                    new_states.append(sim)
                    break
            else:
                if not queue:
                    return None                       # a step that can never go
                waiting.append(queue.popleft())
        return (new_steps, new_states) if goal(sim) else None

    def proof_after(unit, step):
        """The proof once ``step`` starts, or None (it would leave a world
        the batch cannot finish from)."""
        got = moved_front(cert, unit, step)
        if got is not None:
            return got
        after = _fs(step.eff(proj))
        pos = dict(unit_pos)
        if unit is not None:
            pos[unit] = index[step.name] + 1
        rest = finish(after, pos, taken | {(step.name, step.params)})
        if rest is None:
            return None
        return [(unit, step)] + rest[0], [proj] + rest[1]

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
    suffix: Dict[Any, List[Dict[str, float]]] = {}
    for unit in units:
        acc: Dict[str, float] = {}
        rows: List[Dict[str, float]] = [dict()] * (len(templates) + 1)
        for j in range(len(templates) - 1, -1, -1):
            t = templates[j]
            if meta.get(t.name) and bindings(t, settled, unit):
                acc = dict(acc)
                for r in _res_of(t.name):
                    acc[r] = acc.get(r, 0.0) + float(meta[t.name].duration)
            rows[j] = acc
        suffix[unit] = rows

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
    taken: set = set()                              # every (name, params) started: a step runs once
    tool = initial_tool
    now = 0.0
    seq = 0

    cert = finish(proj, unit_pos, taken)
    if cert is None:
        raise DispatchStall(stall_message(
            "dispatch: the route cannot finish the batch from this world, one step at a time:"))

    def settle_until(t):
        nonlocal settled
        while inflight and inflight[0][0] <= t + 1e-9:
            _, sq, st = heapq.heappop(inflight)
            reads.pop(sq, None)
            settled = _fs(st.eff(settled))

    def ready(unit):
        if unit_free.get(unit, 0.0) > now + 1e-9:
            return None
        step = next_step(proj, unit)
        if step is None:
            return None
        if (step.name, step.params) in taken:      # its last run is done and it applies again
            raise _repeat(step, unit)
        try:
            if not step.pre(settled):          # its enabling step hasn't finished yet
                return None
        except Exception as ex:
            raise RouteError(f"{step!r}: pre() raised {type(ex).__name__}: {ex}") from ex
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

    def start(step, unit, proof):
        """Start ``step`` now; ``proof`` is the batch's finish proof with it
        at the front (proof_after)."""
        nonlocal proj, tool, seq, cert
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
        proj = _fs(step.eff(proj))
        cert = (proof[0][1:], proof[1][1:])
        taken.add((step.name, step.params))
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
        after_step = next_step(_fs(step.eff(proj)), unit)     # the item's actual next step
        nxt = after_step.name if after_step is not None else None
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
        world or taken a station), undoes nothing running, and leaves the
        batch finishable: the proof with it at the front, or None."""
        if unit_free.get(unit, 0.0) > now + 1e-9:
            return None
        if not (step.pre(proj) and step.pre(settled)):
            return None
        if any(res_free.get(r, 0.0) > now + 1e-9 for r in _rs(step.name)):
            return None
        if undoes_running(step):
            return None
        return proof_after(unit, step)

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
                    proof = startable(st, unit)
                    if proof is not None:
                        start(st, unit, proof)
                        started = True
                elif robot_free:
                    cands.append((pos, unit, st))
            if robot_free and cands:
                left = work_left()
                ranked = sorted((candidate(pos, unit, st, left) for pos, unit, st in cands), key=key_of)
                for c in ranked:
                    proof = startable(c.step, c.item)
                    if proof is not None:
                        start(c.step, c.item, proof)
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
            # Nothing runs, so settled == proj and every resource is free:
            # the proof's first step is allowed and keeps the proof — the
            # batch never stalls while it has one.
            if cert[0] and cert[0][0][1].name in meta:
                unit, st = cert[0][0]
                start(st, unit, ([(unit, st)] + cert[0][1:], [proj] + cert[1][1:]))
                continue
            raise DispatchStall(stall_message(
                "dispatch: nothing can start and nothing is running — the goal is not reached."))
        now = min(future)
    return plan, sched, swaps, tool
