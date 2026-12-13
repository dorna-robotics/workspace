"""Fact memo — a remembered pre() answer is the answer the pre() would give.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.fact_memo

No project, no robot, seconds. Proves, on random expressions and random worlds:
  - Expr.why returns Expr.evaluate's value, and the facts it names do fix it:
    change anything else in the world and the value stays
  - FactMemo.get / FactMemo.over return what the function returns on the plain
    state — declared expressions, computed conditions and ones that look at the
    whole world alike — while the head world moves and other worlds are asked
  - dispatch makes the same schedule with the memo as without it (keep=0)
"""
import random, sys, time
from workspace.bt.dsl import Expr, Fact
from workspace.planner.dispatch_scheduler import dispatch
from workspace.planner.plan_scheduler import ActionMeta
from workspace.planner.route import Asked, FactMemo, Template

FAILS = []
def ok(l, c, x=""):
    print(("PASS " if c else "FAIL ") + l, "" if c else x, flush=True)
    if not c: FAILS.append(l)

rng = random.Random(7)
FACTS = [Fact("f", (i,)) for i in range(14)]
TUPLES = [f.as_tuple() for f in FACTS]

def rand_expr(depth):
    if depth == 0 or rng.random() < 0.25:
        r = rng.random()
        if r < 0.04: return Expr.true()
        if r < 0.08: return Expr.false()
        return rng.choice(FACTS).expr()
    r = rng.random()
    if r < 0.2: return ~rand_expr(depth - 1)
    e = rand_expr(depth - 1)
    for _ in range(rng.randint(1, 3)):
        e = (e & rand_expr(depth - 1)) if r < 0.6 else (e | rand_expr(depth - 1))
    return e

def rand_world():
    return frozenset(t for t in TUPLES if rng.random() < 0.5)

# 1) Expr.why: the value, and facts that alone fix it
bad_value = bad_fix = checked = 0
for _ in range(1500):
    e = rand_expr(4); w = rand_world()
    changes = {t: rng.randint(0, 5) for t in TUPLES if rng.random() < 0.7} if rng.random() < 0.8 else None
    value, facts = e.why(w, changes)
    bad_value += value is not e.evaluate(w)
    free = [t for t in TUPLES if t not in facts]
    for _ in range(8):
        w2 = frozenset(w ^ {t for t in free if rng.random() < 0.5}); checked += 1
        bad_fix += e.evaluate(w2) is not value
ok("Expr.why gives Expr.evaluate's value (1500 random expressions)", bad_value == 0, f"{bad_value} differ")
ok(f"the facts Expr.why names fix the value ({checked} worlds changed everywhere else)", bad_fix == 0, f"{bad_fix} changed")

# 2) FactMemo against the plain function
def declared(e):                       # what protocol's pre_fn does with a declared expression
    def fn(world):
        if type(world) is Asked:
            value, facts = e.why(world.real, world.changes); world.note(facts); return value
        return e.evaluate(world)
    return fn
def computed(a, b, c):                 # a condition worked out in Python, fact by fact
    return lambda world: (a in world and b not in world) or c in world
def whole(a):                          # one that looks at the whole world
    return lambda world: len(world) > 6 or a in world
def empty():
    return lambda world: not world

fns = ([declared(rand_expr(4)) for _ in range(25)]
       + [computed(*rng.sample(TUPLES, 3)) for _ in range(8)]
       + [whole(rng.choice(TUPLES)) for _ in range(3)] + [empty()])
groups = [rng.sample(range(len(fns)), 5) for _ in range(8)]
def first_true(state, memo, group):    # a derived answer: the first function of the group that holds
    for k in group:
        if memo.get(k, state, fns[k]): return k
    return None
def first_true_plain(state, group):
    for k in group:
        if fns[k](state): return k
    return None

memo = FactMemo(); head = rand_world(); memo.move(head)
wrong = asked = 0
for step in range(2500):
    r = rng.random()
    if r < 0.03: head = frozenset()
    elif r < 0.9: head = frozenset(head ^ set(rng.sample(TUPLES, rng.randint(1, 2))))
    else: head = rand_world()
    memo.move(head)
    for _ in range(6):
        k = rng.randrange(len(fns)); asked += 1
        wrong += memo.get(k, head, fns[k]) is not fns[k](head)
    for g in rng.sample(range(len(groups)), 3):
        asked += 1
        wrong += memo.over(("first", g), head, first_true, memo, groups[g]) != first_true_plain(head, groups[g])
    other = frozenset(head ^ set(rng.sample(TUPLES, rng.randint(0, 3))))   # a world that is not the head
    for _ in range(3):
        k = rng.randrange(len(fns)); asked += 1
        wrong += memo.get(k, other, fns[k]) is not fns[k](other)
    g = rng.randrange(len(groups)); asked += 1
    wrong += memo.over(("first", g), other, first_true, memo, groups[g]) != first_true_plain(other, groups[g])
ok(f"FactMemo.get / over equal the plain function ({asked} answers, 2500 head moves)", wrong == 0, f"{wrong} wrong")

runs = [0]
def counted(world):
    runs[0] += 1
    return TUPLES[0] in world
memo = FactMemo(); head = frozenset({TUPLES[0]}); memo.move(head)
for i in range(1, 9):
    memo.get("k", head, counted); head = head | {TUPLES[i]}; memo.move(head)
ok("an answer is not re-asked while the facts it asked about stand", runs[0] == 1, f"ran {runs[0]} times")
memo.move(head - {TUPLES[0]}); memo.get("k", head - {TUPLES[0]}, counted)
ok("… and is re-asked once one of them changes", runs[0] == 2, f"ran {runs[0]} times")

# 3) dispatch: the same schedule with the memo and without it
N = 12; ITEMS = list(range(N))
def T(name, pre, add=(), rem=()):
    return Template(name=name, param_iter=lambda s: [(i,) for i in ITEMS], pre=pre,
                    eff=lambda s, p: (frozenset(s) - {(r, p[0]) if r != "hand" else ("hand",) for r in rem})
                                     | {(a, p[0]) if a != "hand" else ("hand",) for a in add},
                    static_params=True)
templates = [
    T("pick",  lambda s, p: ("held", p[0]) not in s and ("placed", p[0]) not in s and ("out", p[0]) not in s and ("hand",) not in s,
      add=("held", "hand")),
    T("place", lambda s, p: ("held", p[0]) in s and ("spun", p[0]) not in s and not any(("placed", i) in s and ("spun", i) not in s for i in ITEMS),
      add=("placed",), rem=("held", "hand")),
    T("spin",  lambda s, p: ("placed", p[0]) in s and ("spun", p[0]) not in s, add=("spun",)),
    T("take",  lambda s, p: ("spun", p[0]) in s and ("placed", p[0]) in s and ("hand",) not in s and ("out", p[0]) not in s, add=("taken", "hand")),
    T("drop",  lambda s, p: ("taken", p[0]) in s and ("out", p[0]) not in s, add=("out",), rem=("placed", "hand", "taken")),
]
meta = {"pick": ActionMeta(duration=6, resource="robot"), "place": ActionMeta(duration=5, resource="robot"),
        "spin": ActionMeta(duration=40, resource="spinner"), "take": ActionMeta(duration=6, resource="robot"),
        "drop": ActionMeta(duration=5, resource="robot")}
READS = {"pick": ((), ("held", "placed", "out")), "place": (("held",), ("spun",)), "spin": (("placed",), ("spun",)),
         "take": (("spun", "placed"), ("out",)), "drop": (("taken",), ("out",))}
EFF = {"pick": (("held",), ()), "place": (("placed",), ("held",)), "spin": (("spun",), ()),
       "take": (("taken",), ()), "drop": (("out",), ("placed", "taken"))}
def step_facts(step, state):
    i = step.params[0]
    return {"pre_pos": {(n, i) for n in READS[step.name][0]}, "pre_neg": {(n, i) for n in READS[step.name][1]},
            "added": {(n, i) for n in EFF[step.name][0]}, "removed": {(n, i) for n in EFF[step.name][1]}}
def run():
    t = time.perf_counter()
    plan, sched, swaps, tool = dispatch(templates, frozenset(), lambda s: all(("out", i) in s for i in ITEMS),
                                        ITEMS, meta, step_facts=step_facts)
    return [(s.name, s.params) for s in plan], sched, swaps, tool, time.perf_counter() - t
with_memo = run()
default = FactMemo.__init__.__defaults__
FactMemo.__init__.__defaults__ = (0,)
try:
    plain = run()
finally:
    FactMemo.__init__.__defaults__ = default
ok(f"dispatch: {len(with_memo[0])} steps for {N} items, the same schedule with the memo as without",
   with_memo[:4] == plain[:4] and len(with_memo[0]) == 5 * N)
print(f"TIMING dispatch, {N} items: with the memo {with_memo[4] * 1000:.0f} ms, without {plain[4] * 1000:.0f} ms")

print(f"\n{'ALL PASS' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
