"""Dispatch against the exact optimum, on random instances.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.dispatch_bench

The scheduler's rankings are chosen by measurement, and this is the
measurement: small random routes, each solved exactly once (CP-SAT, the
optimum proven), then scheduled by ``dispatch`` and compared. No project, no
robot; the score takes a second.

Two families:

  A  single-item devices and stations. 2-5 items on one route of 3-6 steps;
     each step is a robot step (45%; tool A/B/C, 5-40 s), a station step
     (30%; station 1 or 2 together with the robot, a tool, 5-40 s) or a
     device step (25%; station 1 or 2 alone, 10-120 s). A station holds one
     step at a time.
  B  a device that takes a group, with seats. 2-6 items in groups of 2-3;
     the route is one or two robot steps, load (takes the item's seat), run
     (the device, once per group, when the whole group is on), unload
     (gives the seat back), one or two robot steps.

A tool change is 10 s, the first pick-up too.

    score                 every instance with a proven optimum (default)
    score time            … under one ranking alone (time / soonest)
    solve A 420           solve family A's instances 0-419 that are not in
                          the file yet: 20 s each at most, two workers —
                          minutes to an hour on the Pi. Only proven optima
                          are kept (dispatch_bench_optima.json).

Every schedule is checked before it is scored: each pre() true at its start
on what has ENDED by then, no resource held twice at once, room for the tool
change between robot steps of different tools.
"""
import json
import os
import random
import sys

from workspace.planner import dispatch_scheduler as ds
from workspace.planner.plan_scheduler import ActionMeta, _resources
from workspace.planner.route import Template

OPTIMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dispatch_bench_optima.json")
SWAP = 10


# ── the instances ───────────────────────────────────────────────────────────
def family_a(seed):
    r = random.Random(seed)
    n, m = r.randint(2, 5), r.randint(3, 6)
    steps = []
    for _ in range(m):
        x = r.random()
        if x < 0.45:
            steps.append({"kind": "robot", "tool": r.choice("ABC"), "dur": r.randint(5, 40)})
        elif x < 0.75:
            steps.append({"kind": "station", "station": r.choice([1, 2]), "tool": r.choice("ABC"),
                          "dur": r.randint(5, 40)})
        else:
            steps.append({"kind": "device", "station": r.choice([1, 2]), "dur": r.randint(10, 120)})
    return {"seed": seed, "n": n, "steps": steps}


def family_b(seed):
    r = random.Random(10_000 + seed)
    size = r.randint(2, 3)
    n = r.randint(size, 6)

    def robot():
        return {"kind": "robot", "tool": r.choice("AB"), "dur": r.randint(5, 40)}

    steps = [robot() for _ in range(r.randint(1, 2))]
    steps += [{"kind": "load", "tool": r.choice("AB"), "dur": r.randint(5, 20)},
              {"kind": "run", "dur": r.randint(30, 200)},
              {"kind": "unload", "tool": r.choice("AB"), "dur": r.randint(5, 20)}]
    steps += [robot() for _ in range(r.randint(1, 2))]
    return {"seed": seed, "n": n, "group": size, "steps": steps}


FAMILIES = {"A": family_a, "B": family_b}


# ── the exact optimum ───────────────────────────────────────────────────────
def optimum(inst, limit=20.0, workers=2):
    """The shortest schedule of the instance, by CP-SAT: ``(makespan, proven)``."""
    from ortools.sat.python import cp_model
    n, steps, size = inst["n"], inst["steps"], inst.get("group")
    horizon = sum(s["dur"] + SWAP for s in steps) * n + SWAP
    md = cp_model.CpModel()
    start, end, interval, robot_ops, on_station = {}, {}, {}, [], {}
    for k, s in enumerate(steps):
        # a run is one operation per group; every other step one per item
        owners = [("group", g) for g in sorted({i // size for i in range(n)})] if s["kind"] == "run" else range(n)
        for o in owners:
            key = (k, o)
            start[key] = md.NewIntVar(0, horizon, f"s{key}")
            end[key] = md.NewIntVar(0, horizon, f"e{key}")
            interval[key] = md.NewIntervalVar(start[key], s["dur"], end[key], f"i{key}")
            if s["kind"] in ("robot", "station", "load", "unload"):
                robot_ops.append((key, s["tool"]))
            if s["kind"] in ("station", "device"):
                on_station.setdefault(s["station"], []).append(interval[key])

    def op(k, i):                          # the operation of step k that item i takes part in
        return (k, ("group", i // size)) if steps[k]["kind"] == "run" else (k, i)

    for i in range(n):                     # an item's steps in route order
        for k in range(len(steps) - 1):
            md.Add(start[op(k + 1, i)] >= end[op(k, i)])
    for ivs in on_station.values():
        md.AddNoOverlap(ivs)
    if size:                               # a seat is taken from the load's start to the unload's end
        load = next(k for k, s in enumerate(steps) if s["kind"] == "load")
        unload = next(k for k, s in enumerate(steps) if s["kind"] == "unload")
        seats = {}
        for i in range(n):
            length = md.NewIntVar(0, horizon, f"seat{i}")
            md.Add(length == end[(unload, i)] - start[(load, i)])
            seats.setdefault(i % size, []).append(
                md.NewIntervalVar(start[(load, i)], length, end[(unload, i)], f"on_seat{i}"))
        for ivs in seats.values():
            md.AddNoOverlap(ivs)
    # the robot's steps are one circuit; an arc between different tools carries the change
    arcs = []
    for a, (ka, tool_a) in enumerate(robot_ops, 1):
        first = md.NewBoolVar(f"first{a}")
        arcs.append((0, a, first))
        md.Add(start[ka] >= SWAP).OnlyEnforceIf(first)
        arcs.append((a, 0, md.NewBoolVar(f"last{a}")))
        for b, (kb, tool_b) in enumerate(robot_ops, 1):
            if a != b:
                then = md.NewBoolVar(f"{a}>{b}")
                arcs.append((a, b, then))
                md.Add(start[kb] >= end[ka] + (SWAP if tool_a != tool_b else 0)).OnlyEnforceIf(then)
    if robot_ops:
        md.AddCircuit(arcs)
    makespan = md.NewIntVar(0, horizon, "makespan")
    md.AddMaxEquality(makespan, list(end.values()))
    md.Minimize(makespan)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = limit
    solver.parameters.num_search_workers = workers
    status = solver.Solve(md)
    found = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    return (int(solver.ObjectiveValue()) if found else None), status == cp_model.OPTIMAL


# ── the instance as the scheduler sees it ───────────────────────────────────
def build(inst):
    """``(templates, state, goal, items, meta, step_facts, capacity_names)`` —
    the instance as a route: fact ("d", k, i) is "item i has done step k"."""
    n, steps, size = inst["n"], inst["steps"], inst.get("group")
    items = list(range(n))
    templates, meta, facts = [], {}, {}

    def group_of(i):
        return [j for j in items if j // size == i // size]

    for k, s in enumerate(steps):
        name, kind = f"s{k}_{s['kind']}", s["kind"]
        if kind == "run":                  # the device, once per group, when the whole group is on
            def needs(i, k=k):
                return {("d", k - 1, j) for j in group_of(i)}

            def adds(i, k=k):
                return {("d", k, j) for j in group_of(i)}

            def takes(i):
                return set()
            meta[name] = ActionMeta(duration=s["dur"], resource="device")
        else:
            def needs(i, k=k, kind=kind):
                return ({("d", k - 1, i)} if k else set()) | ({("seat_free", i % size)} if kind == "load" else set())

            def adds(i, k=k, kind=kind):
                return {("d", k, i)} | ({("seat_free", i % size)} if kind == "unload" else set())

            def takes(i, kind=kind):
                return {("seat_free", i % size)} if kind == "load" else set()
            if kind == "device":
                meta[name] = ActionMeta(duration=s["dur"], resource=f"station{s['station']}")
            else:
                holds = (f"station{s['station']}", "robot") if kind == "station" else "robot"
                meta[name] = ActionMeta(duration=s["dur"], resource=holds, tool=s["tool"], tool_required=True,
                                        tool_swap_duration=SWAP)
        facts[name] = (needs, adds, takes, k)
        templates.append(Template(
            name=name, param_iter=lambda st: [(i,) for i in items], static_params=True,
            pre=lambda st, p, needs=needs, k=k: all(f in st for f in needs(p[0])) and ("d", k, p[0]) not in st,
            eff=lambda st, p, adds=adds, takes=takes: (frozenset(st) - takes(p[0])) | adds(p[0])))

    def step_facts(step, state):
        needs, adds, takes, k = facts[step.name]
        i = step.params[0]
        return {"pre_pos": set(needs(i)), "pre_neg": {("d", k, i)}, "added": set(adds(i)), "removed": set(takes(i))}

    state = frozenset(("seat_free", k) for k in range(size)) if size else frozenset()
    last = len(steps) - 1
    return (templates, state, lambda st: all(("d", last, i) in st for i in items), items, meta, step_facts,
            ["seat_free"] if size else [])


def makespan(inst, ranking=None):
    """dispatch()'s makespan on the instance, its schedule checked first."""
    templates, state, goal, items, meta, step_facts, capacities = build(inst)
    plan, sched, swaps, _ = ds.dispatch(templates, state, goal, items, meta, step_facts=step_facts,
                                        capacity_names=capacities, optimizer=ranking)
    runs = [(t, t + max(1, int(meta[st.name].duration)), st) for st, (_, _, t) in zip(plan, sched)]
    by_end = sorted(runs, key=lambda x: x[1])
    for t, _, st in runs:                  # every pre() true at its start, on what has ended by then
        done = state
        for _, e2, st2 in by_end:
            if e2 <= t + 1e-9:
                done = st2.eff(done)
        assert st.pre(done), f"{st!r} starts at {t} before what it needs has ended"
    held = {}
    for t, e, st in runs:
        for r in set(_resources(meta[st.name].resource) or ("robot",)):
            held.setdefault(r, []).append((t, e, st))
    for r, rows in held.items():           # no resource held twice at once
        rows.sort(key=lambda x: x[0])
        for a, b in zip(rows, rows[1:]):
            assert b[0] >= a[1] - 1e-9, f"{r} held twice: {a[2]!r} and {b[2]!r}"
    robot = sorted((t, e, meta[st.name].tool) for t, e, st in runs if meta[st.name].tool_required)
    tool, free = None, 0.0
    for t, e, wants in robot:              # room for the tool change before each robot step
        assert t >= free + (SWAP if wants != tool else 0) - 1e-9, f"no room for the tool change before t={t}"
        tool, free = wants, e
    for at, _, _, seconds in swaps:        # … and the change itself never overlaps a robot step
        for t, e, _ in robot:
            assert at + seconds <= t + 1e-9 or at >= e - 1e-9, f"the tool change at {at} overlaps the step at {t}"
    return max(e for _, e, _ in runs)


# ── commands ────────────────────────────────────────────────────────────────
def score(ranking=None):
    optima = json.load(open(OPTIMA))
    for family, make in FAMILIES.items():
        ratios = sorted(makespan(make(int(seed)), ranking) / best for seed, best in optima[family].items())
        k = len(ratios)
        print(f"family {family}: {k} instances; optimal in {sum(r < 1 + 1e-9 for r in ratios) / k * 100:.1f}%; "
              f"mean {(sum(ratios) / k - 1) * 100:.2f}% above the optimum; 9 in 10 within "
              f"{(ratios[int(0.9 * (k - 1))] - 1) * 100:.1f}%; worst {(ratios[-1] - 1) * 100:.1f}%", flush=True)
        assert ratios[0] > 1 - 1e-9, "a schedule shorter than the proven optimum: the model and the route differ"


def solve(family, count):
    optima = json.load(open(OPTIMA)) if os.path.exists(OPTIMA) else {}
    known = optima.setdefault(family, {})
    for seed in range(count):
        if str(seed) in known:
            continue
        best, proven = optimum(FAMILIES[family](seed))
        print(seed, best, "proven" if proven else "not proven (left out)", flush=True)
        if proven:
            known[str(seed)] = best
            json.dump(optima, open(OPTIMA, "w"), sort_keys=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["solve"]:
        solve(args[1], int(args[2]))
    else:
        score({"time": ds.time, "soonest": ds.soonest}[args[1]] if len(args) > 1 else None)
