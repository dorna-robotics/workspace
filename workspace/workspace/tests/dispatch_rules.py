"""Dispatch rules — hold, running, tool, again, stuck, look ahead, shared runs — on toy routes.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.dispatch_rules

No project, no robot, under a second. Each case is a route of a few steps
that only one rule keeps right:
  - hold, from a world mid-run: a seat is already taken when planning starts
    (a replan after a removed item, an outcome, a failure). The item that
    needs the seat must not take the hand first — the item on the seat needs
    the hand to leave it
  - running: a step that undoes a fact a running step reads waits for it
  - tool: a station step that declares a tool keeps the robot for the swap
  - again: a step that changes nothing while its pre() holds is named
  - stuck: a route that cannot reach the goal is named, not looped on
  - look ahead: the tool swap for a step that waits on a running device ends
    as the step can start; the robot waits for a step that sets a device
    running only when no whole step fits in the wait
  - shared runs: a device run that serves a whole group is one run of work,
    not one per item; the group that can start its device soonest goes first
  - hold, a group: an item takes a seat for a run it shares only when the rest
    of its group can get on too — two half-loaded groups wait on each other
  - two plans: the batch is planned under both rankings, the shorter kept
"""
import sys
from workspace.planner.dispatch_scheduler import dispatch, DispatchStall
from workspace.planner.plan_scheduler import ActionMeta
from workspace.planner.route import RouteError, Template

FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)

ITEMS = [0, 1]
FACTS = {}          # step name -> params -> (needs, needs absent, adds, removes)
def T(name, pre, add=lambda p: (), rem=lambda p: (), reads=lambda p: ((), ()), only=None):
    FACTS[name] = lambda p: (set(reads(p)[0]), set(reads(p)[1]), set(add(p)), set(rem(p)))
    return Template(name=name, param_iter=lambda s: [(i,) for i in ITEMS if only is None or i in only], pre=pre,
                    eff=lambda s, p: (frozenset(s) - set(rem(p))) | set(add(p)), static_params=True)
def step_facts(step, state):
    pp, pn, a, r = FACTS[step.name](step.params)
    return {"pre_pos": pp, "pre_neg": pn, "added": a, "removed": r}
def starts(res):
    return {f"{n}({st.params[0]})": t for st, (n, i, t) in zip(res[0], res[1])}

# hold, from a world mid-run. Route: pick (takes the hand) -> load (needs the
# seat, gives the hand back) -> spin -> unload (takes the hand, frees the seat)
# -> drop. Item 0 is on the seat, spun; item 1 has not started. The ranking is
# told to want pick first: only the hold rule keeps the hand for item 0.
HAND, SEAT = ("hand_empty",), ("seat_free",)
templates = [
    T("pick", lambda s, p: ("picked", p[0]) not in s and HAND in s,
      add=lambda p: [("picked", p[0])], rem=lambda p: [HAND]),
    T("load", lambda s, p: ("picked", p[0]) in s and ("loaded", p[0]) not in s and SEAT in s,
      add=lambda p: [("loaded", p[0]), HAND], rem=lambda p: [SEAT]),
    T("spin", lambda s, p: ("loaded", p[0]) in s and ("spun", p[0]) not in s, add=lambda p: [("spun", p[0])]),
    T("unload", lambda s, p: ("spun", p[0]) in s and ("unloaded", p[0]) not in s and HAND in s,
      add=lambda p: [("unloaded", p[0]), SEAT], rem=lambda p: [HAND]),
    T("drop", lambda s, p: ("unloaded", p[0]) in s and ("out", p[0]) not in s,
      add=lambda p: [("out", p[0]), HAND]),
]
meta = {"pick": ActionMeta(duration=5, resource="robot"), "load": ActionMeta(duration=5, resource="robot"),
        "spin": ActionMeta(duration=30, resource="spinner"), "unload": ActionMeta(duration=5, resource="robot"),
        "drop": ActionMeta(duration=5, resource="robot")}
goal = lambda s: all(("out", i) in s for i in ITEMS)
pick_first = lambda c: (c.step.name != "pick", c.item_pos)
mid_run = frozenset({("picked", 0), ("loaded", 0), ("spun", 0), HAND})      # the seat is taken: no seat_free
try:
    t = starts(dispatch(templates, mid_run, goal, ITEMS, meta, step_facts=step_facts,
                        capacity_names=["hand_empty", "seat_free"], optimizer=pick_first))
    ok("hold, seat already taken at the start: the item on the seat leaves before the next takes the hand",
       t["unload(0)"] < t["pick(1)"] and len(t) == 7, str(t))
except RouteError as ex:
    ok("hold, seat already taken at the start: the item on the seat leaves before the next takes the hand",
       False, str(ex).splitlines()[0])
t = starts(dispatch(templates, frozenset({HAND, SEAT}), goal, ITEMS, meta, step_facts=step_facts,
                    capacity_names=["hand_empty", "seat_free"], optimizer=pick_first))
ok("hold, from the start: both items through, the second picked only once the seat is free again",
   len(t) == 10 and t["pick(1)"] >= t["unload(0)"] + 5, str(t))

# running: open_door(1) removes door_closed, which the running shake(0) reads.
meta = {"load": ActionMeta(duration=5, resource="robot"), "shake": ActionMeta(duration=30, resource="shaker"),
        "open_door": ActionMeta(duration=5, resource="robot")}
templates = [
    T("load", lambda s, p: ("loaded", p[0]) not in s, add=lambda p: [("loaded", p[0])]),
    T("shake", lambda s, p: p[0] == 0 and ("loaded", 0) in s and ("shaken", 0) not in s and ("door_closed",) in s,
      add=lambda p: [("shaken", p[0])], reads=lambda p: ([("loaded", p[0]), ("door_closed",)], [])),
    T("open_door", lambda s, p: p[0] == 1 and ("loaded", 1) in s and ("door_closed",) in s,
      rem=lambda p: [("door_closed",)], add=lambda p: [("door_opened_by", 1)]),
]
t = starts(dispatch(templates, frozenset({("door_closed",)}),
                    lambda s: ("shaken", 0) in s and ("door_opened_by", 1) in s, ITEMS, meta, step_facts=step_facts))
ok("running: a step that undoes a fact a running step reads waits for it to finish",
   t["open_door(1)"] >= t["shake(0)"] + 30, str(t))

# tool: weigh runs on the scale alone but declares a tool (none: the gripper is put down).
meta = {"pick": ActionMeta(duration=20, resource="robot", tool="gripper", tool_required=True, tool_swap_duration=10),
        "dry": ActionMeta(duration=5, resource="dryer"),
        "weigh": ActionMeta(duration=10, resource="scale", tool=None, tool_required=True, tool_swap_duration=10)}
templates = [
    T("pick", lambda s, p: ("picked", p[0]) not in s, add=lambda p: [("picked", p[0])]),
    T("dry", lambda s, p: ("picked", p[0]) in s and ("dry", p[0]) not in s, add=lambda p: [("dry", p[0])]),
    T("weigh", lambda s, p: ("dry", p[0]) in s and ("weighed", p[0]) not in s, add=lambda p: [("weighed", p[0])]),
]
res = dispatch(templates, frozenset(), lambda s: all(("weighed", i) in s for i in ITEMS), ITEMS, meta,
               step_facts=step_facts, initial_tool="gripper")
swap_at = {s[0] for s in res[2]}
robot = sorted((t, t + meta[n].duration + (10 if t in swap_at else 0)) for n, i, t in res[1] if meta[n].tool_required)
ok("tool: a station step that declares a tool never overlaps the robot's other work",
   all(a[1] <= b[0] + 1e-9 for a, b in zip(robot, robot[1:])), str(robot))

# again: a step whose pre() holds after it ran and that changes nothing.
meta = {"measure": ActionMeta(duration=5, resource="robot")}
templates = [T("measure", lambda s, p: True, add=lambda p: [("measured", p[0])])]
try:
    dispatch(templates, frozenset(), lambda s: False, ITEMS, meta, step_facts=step_facts); named = ""
except DispatchStall as ex:
    named = ""
except RouteError as ex:
    named = str(ex)
ok("again: a step that changes nothing while its pre() holds is named", "changes nothing" in named, named[:80])

# stuck: nothing can ever start.
meta = {"a": ActionMeta(duration=5, resource="robot")}
templates = [T("a", lambda s, p: ("x",) in s, add=lambda p: [("a", p[0])])]
try:
    dispatch(templates, frozenset(), lambda s: all(("a", i) in s for i in ITEMS), ITEMS, meta, step_facts=step_facts)
    named = ""
except DispatchStall as ex:
    named = str(ex)
ok("stuck: a route that cannot reach the goal is named", "cannot reach the goal" in named, named[:80])

# look ahead, the tool swap: prime runs on the pump for 20 s; dose needs it done
# and the tip in the hand (a 10 s swap). The swap is made during the prime.
ITEMS = [0]
meta = {"prime": ActionMeta(duration=20, resource="pump"),
        "dose": ActionMeta(duration=5, resource="robot", tool="tip", tool_required=True, tool_swap_duration=10)}
templates = [
    T("prime", lambda s, p: ("primed", p[0]) not in s, add=lambda p: [("primed", p[0])]),
    T("dose", lambda s, p: ("primed", p[0]) in s and ("dosed", p[0]) not in s, add=lambda p: [("dosed", p[0])]),
]
res = dispatch(templates, frozenset(), lambda s: ("dosed", 0) in s, ITEMS, meta, step_facts=step_facts,
               initial_tool="gripper")
ok("look ahead: the tool swap ends as the step it is for can start",
   [(a, b, c) for a, b, c, d in res[2]] == [(10, "gripper", "tip")] and starts(res)["dose(0)"] == 20,
   f"{res[2]} {starts(res)}")

# look ahead, the wait: item 0 soaks 12 s, then move(0) puts it on the spinner
# (12 s). Items 1 and 2 have a sort of 8 s each. At 0 a whole sort fits before
# the soak ends: it goes. At 8 the next sort would end at 16, after move(0)
# could have started (12): the robot waits 4 s and the spinner starts at 17,
# not 21.
ITEMS = [0, 1, 2]
meta = {"soak": ActionMeta(duration=12, resource="bath"), "move": ActionMeta(duration=5, resource="robot"),
        "spin": ActionMeta(duration=12, resource="spinner"), "sort": ActionMeta(duration=8, resource="robot")}
templates = [
    T("soak", lambda s, p: ("soaked", p[0]) not in s, add=lambda p: [("soaked", p[0])], only=[0]),
    T("move", lambda s, p: ("soaked", p[0]) in s and ("moved", p[0]) not in s, add=lambda p: [("moved", p[0])], only=[0]),
    T("spin", lambda s, p: ("moved", p[0]) in s and ("spun", p[0]) not in s, add=lambda p: [("spun", p[0])], only=[0]),
    T("sort", lambda s, p: ("sorted", p[0]) not in s, add=lambda p: [("sorted", p[0])], only=[1, 2]),
]
t = starts(dispatch(templates, frozenset(), lambda s: ("spun", 0) in s and ("sorted", 1) in s and ("sorted", 2) in s,
                    ITEMS, meta, step_facts=step_facts))
ok("look ahead: a whole step that fits in the wait goes first; a short wait sets the device running",
   (t["sort(1)"], t["move(0)"], t["spin(0)"], t["sort(2)"]) == (0, 12, 17, 17), str(t))

# shared runs, counted once: prep (tool A) -> load (tool B) -> one shake for
# the group of three. The shake is 40 s of device work, not 120: the robot has
# more left than the shaker, so it finishes the preps before changing tool —
# two swaps, not six.
group = lambda i: [3] if i == 3 else [0, 1, 2]
meta = {"prep": ActionMeta(duration=5, resource="robot", tool="A", tool_required=True, tool_swap_duration=10),
        "load": ActionMeta(duration=15, resource="robot", tool="B", tool_required=True, tool_swap_duration=10),
        "shake": ActionMeta(duration=40, resource="shaker")}
templates = [
    T("prep", lambda s, p: ("prepped", p[0]) not in s, add=lambda p: [("prepped", p[0])]),
    T("load", lambda s, p: ("prepped", p[0]) in s and ("loaded", p[0]) not in s, add=lambda p: [("loaded", p[0])]),
    T("shake", lambda s, p: all(("loaded", j) in s for j in group(p[0])) and ("shaken", p[0]) not in s,
      add=lambda p: [("shaken", j) for j in group(p[0])]),
]
shaken = lambda s: all(("shaken", i) in s for i in ITEMS)
res = dispatch(templates, frozenset(), shaken, ITEMS, meta, step_facts=step_facts)
ok("shared runs: a run for a whole group is one run of work left (the preps are not cut by tool swaps)",
   len(res[2]) == 2 and len(res[0]) == 7, f"{res[2]} {starts(res)}")

# shared runs, soonest first: items 0-2 are one group, item 3 a group of its own.
# Its shake can start after 20 s of robot work, the group of three after 60: it
# goes first, and the shaker runs while the robot fills the other group.
ITEMS = [0, 1, 2, 3]
meta = {"prep": ActionMeta(duration=10, resource="robot"), "load": ActionMeta(duration=10, resource="robot"),
        "shake": ActionMeta(duration=100, resource="shaker")}
t = starts(dispatch(templates, frozenset(), shaken, ITEMS, meta, step_facts=step_facts))
ok("shared runs: the group that can start its device soonest goes first",
   t["shake(3)"] == 20 and t["shake(0)"] == 120, str(t))

# hold, a group: a shaker with two seats (item i sits on seat i % 2), groups
# {0, 1} and {2, 3}. Mid-run: item 2 is on seat 0, its group mate 3 is late (not
# prepped); 0 and 1 are prepped. The ranking is told to load first. Seat 1 is
# free, but item 1 must not take it: item 0 could never follow (its seat is
# item 2's), and item 3 would find its seat gone.
ITEMS = [0, 1, 2, 3]
group = lambda i: [0, 1] if i < 2 else [2, 3]
seat = lambda i: ("seat_free", i % 2)
meta = {"prep": ActionMeta(duration=10, resource="robot"), "load": ActionMeta(duration=5, resource="robot"),
        "shake": ActionMeta(duration=30, resource="shaker"), "unload": ActionMeta(duration=5, resource="robot")}
templates = [
    T("prep", lambda s, p: ("prepped", p[0]) not in s, add=lambda p: [("prepped", p[0])]),
    T("load", lambda s, p: ("prepped", p[0]) in s and ("loaded", p[0]) not in s and seat(p[0]) in s,
      add=lambda p: [("loaded", p[0])], rem=lambda p: [seat(p[0])]),
    T("shake", lambda s, p: all(("loaded", j) in s for j in group(p[0])) and ("shaken", p[0]) not in s,
      add=lambda p: [("shaken", j) for j in group(p[0])]),
    T("unload", lambda s, p: ("shaken", p[0]) in s and ("out", p[0]) not in s,
      add=lambda p: [("out", p[0]), seat(p[0])]),
]
late = frozenset({("prepped", 0), ("prepped", 1), ("prepped", 2), ("loaded", 2), ("seat_free", 1)})
load_first = lambda c: (c.step.name != "load", c.item_pos)
try:
    t = starts(dispatch(templates, late, lambda s: all(("out", i) in s for i in ITEMS), ITEMS, meta,
                        step_facts=step_facts, capacity_names=["seat_free"], optimizer=load_first))
    ok("hold, a group: an item takes a seat only when the rest of its group can get on",
       t["load(1)"] >= t["unload(3)"] and len(t) == 10, str(t))
except RouteError as ex:
    ok("hold, a group: an item takes a seat only when the rest of its group can get on", False, str(ex).splitlines()[0])

# two plans: a benchmark instance (three items, groups of two) where the two
# rankings differ — dispatch() returns the shorter of their plans.
from workspace.planner.dispatch_scheduler import soonest, time as least_idle
from workspace.tests import dispatch_bench as bench
inst = bench.family_b(152)
both, a, b = bench.makespan(inst), bench.makespan(inst, least_idle), bench.makespan(inst, soonest)
ok("two plans: the shorter of the two rankings' plans is kept", both == min(a, b) and a != b, f"{both} {a} {b}")

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
