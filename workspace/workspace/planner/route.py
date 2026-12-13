"""The route planner — a declared route, looked up against the world.

A project DECLARES the route its items take: an ordered list of action
classes (``ROUTE`` in actions.py, or per phase in phases.py). Nothing
searches for it. Planning is a lookup:

    an item's next step is the first step of the route whose ``pre``
    holds in the world as it stands.

The plan for a window is that lookup applied to the units — the run's
itemless steps (``Start``, ``Park``) and the items in window order —
ONE STEP AT A TIME, always to the unit that is FURTHEST ALONG THE
ROUTE among those that can move (ties: the earlier unit; the itemless
unit only when no item can move). So an item mid-station finishes its
station before another item starts one, an item behind moves only
while the ones ahead cannot, and a step whose ``pre`` spans several
items (a shake that needs its whole bank seated) simply waits until
the others have caught up. That order is what keeps a pipeline free
of deadlock: an item never takes the hand or a seat while an item
further along could still finish its carry and release one (measured
both ways: bna's vial 4 picked for the shaker while bank 0 still
needed the hand to unload; the phased example's tube 0 picked for the
balance while tube 1 sat on it needing the hand). "Furthest along" is
read from the facts — the highest step of the route whose effects
already hold for the item — so a replan from an observed state ranks
the items the same way a fresh plan does. Each step's ``eff`` is
applied as it is taken, so every later ``pre`` is evaluated against
the world that step leaves — the same simulation ``bt.replay``
performs. The scheduler then overlaps the plan on the resources; the
plan's order is only a valid order, never the timing.

Constant time in the batch, deterministic for a given world and
window, and every failure is a NAMED failure of the route:

  * a step applies again after it ran — its ``pre`` does not turn
    false once the step is behind the item (guard it with the negation
    of a fact a later step asserts);
  * an item stalls — no step applies and the goal is not reached;
    the error names the item, its last step, and what the next steps
    in route order are missing;
  * every item finished the route and the goal still does not hold —
    the route does not assert the fact the goal (or the phase) waits
    for.

There is no fallback: a route that does not close is a project fault,
reported at replay, never a search on the bench.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, FrozenSet, Iterable, List, Optional, Sequence, Tuple


log = logging.getLogger(__name__)


# A single fact is a tuple (predicate_name, *args).
Fact = Tuple[Any, ...]
State = FrozenSet[Fact]
Goal = Callable[[State], bool]


@dataclass(frozen=True)
class Step:
    """One grounded step of a plan — an action bound to its parameters.

    ``pre(state) -> bool`` and ``eff(state) -> state`` are pure: the
    planner only moves in-memory states. ``__eq__`` / ``__hash__``
    compare on name + params (the dataclass excludes the callables),
    so two Steps with the same binding are the same logical step.
    """

    name: str
    params: Tuple[Any, ...]
    pre: Callable[[State], bool] = field(compare=False)
    eff: Callable[[State], State] = field(compare=False)

    def __repr__(self) -> str:
        if self.params:
            return f"{self.name}({', '.join(map(repr, self.params))})"
        return self.name


@dataclass
class Template:
    """One action class as the planner sees it.

    ``param_iter(state)`` enumerates the candidate bindings (the
    Cartesian product of the window's objects for the declared
    params); ``pre(state, params)`` / ``eff(state, params)`` are the
    class's contract, evaluated on a fresh state. Built by
    ``workspace.bt.protocol.Protocol.templates``.
    """

    name: str
    param_iter: Callable[[State], Iterable[Tuple[Any, ...]]]
    pre: Callable[[State, Tuple[Any, ...]], bool]
    eff: Callable[[State, Tuple[Any, ...]], State]
    # True when param_iter is the default (the window's objects): its
    # bindings do not depend on the state, so a scheduler may enumerate
    # them once per window. False: enumerate on the world asked about.
    static_params: bool = False

    def ground(self, params: Tuple[Any, ...]) -> Step:
        p = tuple(params)
        return Step(
            name=self.name,
            params=p,
            pre=(lambda s, _p=p, _t=self: _t.pre(s, _p)),
            eff=(lambda s, _p=p, _t=self: _t.eff(s, _p)),
        )


class RouteError(RuntimeError):
    """The declared route does not close from this world. The message
    names the item, the step and the facts, so the fix is in the
    project, not in a search."""


class Asked:
    """A world that notes what it is asked. ``fact in world`` — the one
    question pre() and the DSL's expressions put to a state — is noted
    with its answer; so is "is it empty?". Anything that needs the whole
    world (iterating it, its length, comparing or combining it) still
    answers correctly, from the real state, and marks the result as one
    that cannot be told by single facts (``whole``).

    ``note`` adds facts an answer rests on without asking them one by
    one — a declared expression's own account of what fixes its value
    (``Expr.why``); ``changes`` is the memo's count of how often each
    fact has changed, for that account to choose by."""

    __slots__ = ("real", "reads", "nonempty", "whole", "changes")

    def __init__(self, real: State, changes: Optional[dict] = None):
        self.real = real
        self.reads: dict = {}                 # fact -> was it there
        self.nonempty: Optional[bool] = None  # bool(world), if asked
        self.whole = False
        self.changes = changes

    def __contains__(self, fact) -> bool:
        r = fact in self.real
        self.reads[fact] = r
        return r

    def note(self, facts) -> None:
        real, reads = self.real, self.reads
        for fact in facts:
            reads[fact] = fact in real

    def __bool__(self) -> bool:
        r = self.nonempty = bool(self.real)
        return r

    def _all(self) -> State:
        self.whole = True
        return self.real

    def __iter__(self):
        return iter(self._all())

    def __len__(self) -> int:
        return len(self._all())

    def __hash__(self) -> int:
        return hash(self._all())

    def __repr__(self) -> str:
        return f"Asked({self.real!r})"

    def __getattr__(self, name):
        # union(), issubset(), copy() … — the real state's, on the whole world
        return getattr(self._all(), name)


def _whole_op(name: str):
    def op(self, other):
        other = other._all() if isinstance(other, Asked) else other
        return getattr(self._all(), name)(other)
    op.__name__ = name
    return op


for _name in ("__eq__", "__ne__", "__le__", "__lt__", "__ge__", "__gt__",
              "__or__", "__and__", "__sub__", "__xor__",
              "__ror__", "__rand__", "__rsub__", "__rxor__"):
    setattr(Asked, _name, _whole_op(_name))


class FactMemo:
    """Answers remembered by the facts they depended on.

    A ``pre()`` is a function of the world, but it only ever ASKS about
    a few facts. :meth:`get` runs it on a world that notes those
    questions (:class:`Asked`) and keeps the answer with them: on any
    later world where the same facts are there / not there as before,
    it would ask the same questions, get the same answers and return
    the same thing — so the kept answer is returned without running it.
    Nothing about the project is assumed: declared expressions and
    computed conditions are treated alike, by what they ask. One that
    looked at the whole world (iterated it, took its length) is simply
    run every time.

    One planner call's lifetime: the functions must depend on nothing
    else that changes meanwhile (the window's objects, the run's
    parameters are fixed while a plan is made). ``keep`` answers per
    key, most recently used first — one per distinct set of questions;
    ``keep=0`` remembers nothing (every call runs the function on the
    plain state — the reference the memo is checked against).

    THE HEAD. A planner asks mostly about one world that moves a few
    facts at a time (the plan so far). :meth:`move` names that world:
    the memo sees which facts differ from the last one and drops, from
    the answers standing for the head, only those that asked about one
    of them. Every other answer stands for the new head with no check
    at all — a step costs what it changed, not the size of the batch.
    Questions about any other world are answered by comparing the facts.

    DERIVED ANSWERS. :meth:`over` remembers, for the head, something
    worked out from ``get`` answers alone ("this unit's next step": the
    first step whose pre holds). It stands exactly while every answer
    it used stands, and falls with the first of them.
    """

    _NONEMPTY = object()                    # the index entry for "is the world empty?"
    _MISSING = object()

    def __init__(self, keep: int = 8):
        self._keep = keep
        self._kept: dict = {}               # key -> [(reads, nonempty, value), ...] most recent first
        self._head: Optional[State] = None  # the world the planner is at
        self._stands: dict = {}             # key -> the answer that stands for the head
        self._askers: dict = {}             # fact -> the keys whose standing answer asked about it
        self._changes: dict = {}            # fact -> times it changed as the head moved
        self._derived: dict = {}            # key -> a derived answer standing for the head
        self._users: dict = {}              # get key -> the derived keys that used its answer
        self._using: Optional[list] = None  # the get keys of the derived answer being worked out
        self._sound = True                  # … and whether it may stand

    def move(self, state: State) -> None:
        """The planner's world is now ``state``."""
        old = self._head
        self._head = state
        if old is None:
            return
        changed = list(old ^ state)
        if bool(old) is not bool(state):
            changed.append(self._NONEMPTY)
        stands, askers, users, derived, changes = (
            self._stands, self._askers, self._users, self._derived, self._changes)
        for fact in changed:
            changes[fact] = changes.get(fact, 0) + 1
            for key in askers.pop(fact, ()):
                if stands.pop(key, None) is not None:
                    for d in users.pop(key, ()):
                        derived.pop(d, None)

    def _stand(self, key, answer) -> None:
        self._stands[key] = answer
        askers = self._askers
        for fact, _ in answer[0]:
            asked = askers.get(fact)
            if asked is None:
                askers[fact] = {key}
            else:
                asked.add(key)
        if answer[1] is not None:
            askers.setdefault(self._NONEMPTY, set()).add(key)

    def get(self, key, state: State, fn, *args):
        """``fn(world, *args)`` for ``state`` — remembered under ``key``."""
        if not self._keep:
            return fn(state, *args)
        at_head = state is self._head
        if self._using is not None:
            self._using.append(key)
            if not at_head:
                self._sound = False
        if at_head:
            answer = self._stands.get(key)
            if answer is not None:
                return answer[2]
        kept = self._kept.get(key)
        if kept is not None:
            for i, answer in enumerate(kept):
                reads, nonempty, value = answer
                for fact, was in reads:
                    if (fact in state) is not was:
                        break
                else:
                    if nonempty is None or bool(state) is nonempty:
                        if i:
                            kept.insert(0, kept.pop(i))
                        if at_head:
                            self._stand(key, answer)
                        return value
        world = Asked(state, self._changes)
        value = fn(world, *args)
        if world.whole:
            self._sound = False             # nothing to stand on: a derived answer using it cannot stand either
            return value
        if kept is None:
            kept = self._kept[key] = []
        answer = (tuple(world.reads.items()), world.nonempty, value)
        kept.insert(0, answer)
        del kept[self._keep:]
        if at_head:
            self._stand(key, answer)
        return value

    def over(self, key, state: State, fn, *args):
        """``fn(state, *args)``, which asks the world only through
        :meth:`get` on that same ``state`` — remembered for the head."""
        if not self._keep or state is not self._head:
            return fn(state, *args)
        value = self._derived.get(key, self._MISSING)
        if value is not self._MISSING:
            return value
        self._using, self._sound = [], True
        try:
            value = fn(state, *args)
            used, sound = self._using, self._sound
        finally:
            self._using = None
        if sound:
            self._derived[key] = value
            users = self._users
            for k in used:
                u = users.get(k)
                if u is None:
                    users[k] = {key}
                else:
                    u.add(key)
        return value


def _bindings_for(t: Template, state: State, unit: Any) -> Iterable[Tuple[Any, ...]]:
    """The template's candidate bindings for one unit: ``()`` for the
    itemless unit (``None``), else every binding whose first parameter
    is the item — by convention the first param is the item."""
    for params in t.param_iter(state):
        params = tuple(params)
        if unit is None:
            if not params:
                yield params
        elif params and params[0] == unit:
            yield params


def _next_step(templates: Sequence[Template], state: State, unit: Any) -> Optional[Step]:
    """The first step of the route that applies to ``unit`` now."""
    for t in templates:
        for params in _bindings_for(t, state, unit):
            try:
                ok = t.pre(state, params)
            except Exception as ex:
                raise RouteError(
                    f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}"
                ) from ex
            if ok:
                return t.ground(params)
    return None


def _progress(templates: Sequence[Template], state: State, unit: Any) -> int:
    """How far along the route ``unit`` is: the highest route index
    whose step's effects already hold for it (applying them changes
    nothing). ``-1`` for the itemless unit and for an item at the start."""
    if unit is None:
        return -1
    best = -1
    for i, t in enumerate(templates):
        for params in _bindings_for(t, state, unit):
            try:
                if t.eff(state, params) == state:
                    best = i
            except Exception:
                pass
            break
    return best


def plan_route(
    templates: Sequence[Template],
    state: State,
    goal: Goal,
    items: Sequence[Any],
    *,
    explain: Optional[Callable[[Template, State, Tuple[Any, ...]], str]] = None,
) -> List[Step]:
    """The plan for ``items`` along the route ``templates`` from ``state``.

    ``templates`` are the candidate steps IN ROUTE ORDER — the run's
    itemless steps plus the open phase's steps (``Protocol.candidates``).
    ``goal(state)`` is what this window must reach: the phase for its
    items, or the run's goal on the last window — and where the plan
    STOPS: no step is taken past it. ``explain`` renders, for the stall
    message, what a step's pre is missing.

    Returns the plan, or raises :class:`RouteError` — never ``None``.
    """
    if not isinstance(state, frozenset):
        state = frozenset(state)
    sim = state
    plan: List[Step] = []
    taken: set = set()
    last: dict = {}                       # unit -> last Step it took
    units: List[Any] = [None] + list(items)

    while not goal(sim):
        # ONE step: the unit furthest along the route among those that
        # can move; ties to the earlier unit; the itemless unit last.
        # The plan ends the moment the goal holds — a phase's window
        # stops at the boundary, a bench run at its phase; only the
        # run's last window carries on to Park.
        best = None
        for k, unit in enumerate(units):
            step = _next_step(templates, sim, unit)
            if step is None:
                continue
            key = (_progress(templates, sim, unit), -k)
            if best is None or key > best[0]:
                best = (key, unit, step)
        if best is None:
            break                                   # nothing moves
        _, unit, step = best
        key = (step.name, step.params)
        if key in taken:
            raise _repeat(step, unit)
        taken.add(key)
        try:
            nxt = step.eff(sim)
        except Exception as ex:
            raise RouteError(f"{step!r}: eff() raised {type(ex).__name__}: {ex}") from ex
        sim = nxt if isinstance(nxt, frozenset) else frozenset(nxt)
        plan.append(step)
        last[unit] = step

    if goal(sim):
        return plan
    raise _stall(templates, sim, units, last, explain)


def _stall(templates, sim, units, last, explain) -> RouteError:
    """Nothing applies and the goal is not reached: name it, per unit."""
    lines = []
    for unit in units:
        who = "run-level steps" if unit is None else f"item {unit!r}"
        prev = last.get(unit)
        head = f"{who}: last step {prev!r}" if prev is not None else f"{who}: no step applied"
        wants = []
        for t in templates:
            for params in _bindings_for(t, sim, unit):
                try:
                    if t.pre(sim, params):
                        continue
                except Exception:
                    continue
                why = explain(t, sim, params) if explain is not None else ""
                wants.append(f"{t.name}{params} needs {why}" if why else f"{t.name}{params}")
                break
        if wants:
            head += "; not applicable: " + "; ".join(wants[:4])
        lines.append(head)
    return RouteError(
        "the route does not reach the goal from this state — no step applies "
        "and the goal is not met:\n  " + "\n  ".join(lines)
    )


def _step_of(t: Template, state: State, unit: Any) -> Optional[Step]:
    """``t`` grounded for ``unit`` if its pre holds now, else ``None``."""
    for params in _bindings_for(t, state, unit):
        try:
            ok = t.pre(state, params)
        except Exception as ex:
            raise RouteError(f"{t.name}{params}: pre() raised {type(ex).__name__}: {ex}") from ex
        if ok:
            return t.ground(params)
    return None


def _repeat(step: Step, unit: Any) -> RouteError:
    who = "the run" if unit is None else f"item {unit!r}"
    return RouteError(
        f"{step!r} applies again after it ran for {who} in this plan: "
        f"a step's pre() must be false once the step is behind the "
        f"item — guard it with the negation of a fact a later step "
        f"asserts (~unloaded(t) on a load, ~done(t) on the last step)."
    )


def plan_cycle(
    templates: Sequence[Template],
    state: State,
    goal: Goal,
    rounds: Sequence[Sequence[Any]],
    cycle: Sequence[Sequence[Tuple[str, int, Optional[int]]]],
    *,
    explain: Optional[Callable[[Template, State, Tuple[Any, ...]], str]] = None,
) -> List[Step]:
    """The plan for a phase that DECLARES its order across items.

    ``rounds`` are the window's items grouped as the phase's ``group``
    says (``Phase.rounds``); ``cycle`` is the phase's cycle as STAGES
    (``Protocol.cycle``): each stage a list of ``(step name, round
    offset, count)`` sharing one offset. Round ``k`` takes the stages
    in order; a stage tagged ``offset`` acts on round ``k + offset``,
    walking that round's items one by one and taking, for each item,
    the stage's steps in order when they apply now (``count``: at most
    that many items take the step this round), each step's ``eff``
    applied as it is taken. So ``[Unload, Decap]`` is "unload and decap
    each tube", and ``[Unload], [Decap]`` is "unload every tube, then
    decap every tube". A step whose ``pre`` spans the round (a shake)
    fires with the item that completes it. The rounds run ``0, 1, …``
    and keep going past the last one while a negative offset still
    finds work (the last bank's extraction), so the list never has to
    mention the edges. Run-level steps (``Start``) are taken whenever
    they apply, ahead of the round.

    Same contract as :func:`plan_route`: the plan stops the moment the
    goal holds; a step that applies again after it ran, or a goal not
    reached when nothing applies, is a named :class:`RouteError`.
    Linear in the batch, no search.
    """
    if not isinstance(state, frozenset):
        state = frozenset(state)
    by_name = {t.name: t for t in templates}
    for stage in cycle:
        for name, _off, _cnt in stage:
            if name not in by_name:
                raise RouteError(f"cycle names {name!r}, which is not a step of this phase")
    sim = state
    plan: List[Step] = []
    taken: set = set()
    last: dict = {}
    items = [it for r in rounds for it in r]
    K = len(rounds)
    # How far past the last round a negative offset still reaches: the
    # last bank's ``[-1]`` stages run in round K.
    depth = max([-stage[0][1] for stage in cycle if stage and stage[0][1] < 0] + [0])

    def take(step: Step, unit: Any) -> None:
        nonlocal sim
        key = (step.name, step.params)
        if key in taken:
            raise _repeat(step, unit)
        taken.add(key)
        try:
            nxt = step.eff(sim)
        except Exception as ex:
            raise RouteError(f"{step!r}: eff() raised {type(ex).__name__}: {ex}") from ex
        sim = nxt if isinstance(nxt, frozenset) else frozenset(nxt)
        plan.append(step)
        last[unit] = step

    k = 0
    while not goal(sim):
        moved = False
        for t in templates:                      # run-level steps first (Start)
            step = _step_of(t, sim, None)
            if step is not None:
                take(step, None)
                moved = True
        for stage in cycle:
            if not stage:
                continue
            r = k + stage[0][1]
            if r < 0 or r >= K:
                continue
            took = [0] * len(stage)
            for it in rounds[r]:
                for e, (name, _off, count) in enumerate(stage):
                    if count is not None and took[e] >= count:
                        continue
                    step = _step_of(by_name[name], sim, it)
                    if step is None:
                        continue
                    take(step, it)
                    took[e] += 1
                    moved = True
                    if goal(sim):
                        return plan
        k += 1
        # Every round a stage can still reach is tried before the walk
        # ends: a replan that resumes mid-cycle (the window's bank
        # already loaded, only its ``[-1]`` stages left) has nothing to
        # do in round 0 and all its work in round 1 — ending on the
        # first round that did not move stalled it.
        if k >= K + depth and not moved:
            break                                # the trailing offsets ran dry
    if goal(sim):
        return plan
    raise _stall(templates, sim, [None] + items, last, explain)
