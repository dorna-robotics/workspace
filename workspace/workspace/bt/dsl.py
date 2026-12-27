"""Declarative DSL for BT projects — one block per action, everything in one place.

The pre-DSL pace_bt had four scattered declarations per action:

  domain.py    — Template (preconditions + effects for the planner)
  actions.py   — RecipeAction subclass with execute() + apply_effects()
  schedule.py  — ActionMeta (duration + resource)
  conditions.py — PredicateCondition subclass per testable fact

The DSL collapses them. One :class:`Action` subclass per action declares
preconditions, effects, duration, resource, and the recipe call —
is planned, scheduled and run as a BT leaf from that one declaration,
and apply_effects derivation. Conditions for any predicate are
auto-generated when you write ``has_cap.condition(tube)``.

Authoring style:

    from workspace.bt.dsl import Action, predicate

    # Declare predicates once. Each gives you fact construction +
    # auto-generated BT conditions.
    in_source  = predicate("in_source")
    has_cap    = predicate("has_cap")
    in_working = predicate("in_working")

    class Decap(Action):
        '''Remove cap, move tube into the working rack.'''
        params   = ["tube"]
        duration = 10
        resource = "robot"

        def pre(self, tube):
            return in_source(tube) & has_cap(tube)

        def eff(self, tube):
            return -has_cap(tube), -in_source(tube), +in_working(tube)

        def execute(self, tube):
            return self.ctx.recipes["decapper"].decap(tube)

That's it — no domain.py, no separate condition class, no schedule
META dict, no _LEAVES dict. The framework reads the class and wires
everything up.

The DSL is a thin layer over the route planner + scheduler + BT
machinery; nothing here is *required* — projects with unusual needs
can drop down to the raw building blocks (``Template``,
``ActionMeta``, ``RecipeAction``) any time. Use the DSL for the 90%
case; escape hatch for the 10%.

Capacity facts (single-slot shared resources)
----------------------------------------------

Most predicates are causal — "item 3 has a cap" — and should keep
creating scheduling edges. A different, common shape is a **shared,
single-slot resource** that toggles across *different* items sharing
one physical thing: the gripper's payload, a scale seat, a station's
"nothing currently in it" state:

    hand_empty = predicate("hand_empty", capacity=True)
    scale_free = predicate("scale_free", capacity=True)

Flag these with ``capacity=True``. Nothing about *using* the
predicate changes — ``hand_empty()`` in ``pre()``/``eff()`` reads and
writes exactly as before. What changes is how the scheduler treats
it: an un-flagged fact ties precedence to "whichever action the
plan's own linearization happened to set it last," which — for a fact
shared across items — welds every item's action chain into one long
serial sequence in whatever order the classical planner's search
produced (harmless for a single item, but for four tubes revisiting
the gripper twice each it collapses batching into full one-tube-at-
a-time execution). A capacity-flagged fact instead gets a proper
mutual-exclusion constraint between items' occupancy *spans* (see
:func:`derive_capacity_spans`), leaving the CP-SAT scheduler free to
interleave items so it can still cluster by tool. Forgetting the flag
is never *wrong* — the schedule stays correct, just needlessly
serial; there's no reason not to flag every predicate that fits this
shape.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
    Type,
)

import py_trees

from workspace.bt.behaviours import (
    PredicateCondition,
    RecipeAction,
    WorkspaceContext,
)
from workspace.recovery import ActionStopped, FaultRecovery
from workspace.planner.route import State


log = logging.getLogger(__name__)


class RecipeUnavailable(KeyError):
    """A recipe alias that could not be built at launch was used at run time.

    Distinct from a plain ``KeyError`` because the two need OPPOSITE
    handling. A step that fails because the world moved is replannable
    — that is what the replanner is for. A recipe that failed to
    instantiate at launch is not: the plan is already correct and comes
    out byte-identical every cycle, so replanning just burns a
    scheduling pass per attempt until the no-progress cap trips.
    Measured on bna: 6 s of CP-SAT per useless cycle.

    It also carries the CAUSE. ``rcp["in_rack"]`` raising bare
    ``KeyError: 'in_rack'`` names the symptom and hides the reason the
    alias is missing, which was logged minutes earlier during recipe
    loading and has scrolled away by then.
    """


# ── State-aware eff() detection ────────────────────────────────────────────


# State is exposed to pre()/eff() bodies via ``self.state`` on the
# Action instance, NOT via the parameter list. The framework sets
# ``instance.state`` to a frozenset snapshot of the planning-time
# world before calling either method. Static-signature pre/eff that
# don't touch ``self.state`` keep working unchanged; actions that
# need to inspect the world (e.g. "mark every tube currently on the
# shaker") just read ``self.state``.
#
# Why on self instead of an argument: signatures stay clean for the
# 95% case ("def pre(self, tube): return ..."), and the same access
# pattern opens the door to ``self.ctx``, ``self.recipes``, etc. that
# project authors may want.


# ── Registration helper ────────────────────────────────────────────────────


def _is_park_trigger(cls) -> bool:
    """Is this a Park-cleanup action (``trigger = "park"``)?

    Reads ``trigger`` via normal attribute lookup — inherits like
    every other class attribute. Subclasses of a ``trigger="park"``
    action are also park-cleanup actions unless they explicitly set
    ``trigger = None`` (or some other value).
    """
    return getattr(cls, "trigger", None) == "park"


# ── Internal: facts and predicates ─────────────────────────────────────────


class Fact:
    """A polarity-tagged fact tuple — the unit of state and effects.

    ``Fact("has_cap", (3,), polarity=True)`` represents "tube 3 has a cap"
    (positive) or its absence (negative). Polarity matters in effects
    (``-has_cap(tube)`` removes the fact; ``+has_cap(tube)`` adds it) but
    not in state membership tests.

    Authors never construct :class:`Fact` directly — they call
    predicates: ``has_cap(tube_3)`` returns ``Fact("has_cap", (tube_3,))``.
    """

    # ``_tuple`` and ``_expr`` are memo slots, not state: the planner
    # re-derives both on the order of a million times per plan (every
    # grounded action's pre() is rebuilt for every state expanded), and
    # they are pure functions of the other three fields.
    __slots__ = ("pred", "args", "polarity", "_tuple", "_expr")

    def __init__(self, pred: str, args: Tuple[Any, ...], polarity: bool = True):
        self.pred = pred
        self.args = args
        self.polarity = polarity
        self._tuple: Optional[Tuple[Any, ...]] = None
        self._expr: Optional["_FactExpr"] = None

    # Polarity operators. The unary ``+`` and ``-`` are sugar for "add"
    # and "remove" when used inside an ``eff()`` return value.
    def __pos__(self) -> "Fact":
        return Fact(self.pred, self.args, polarity=True)

    def __neg__(self) -> "Fact":
        return Fact(self.pred, self.args, polarity=False)

    # Logical combinators for use in ``pre()`` expressions. Promoting a
    # Fact to an Expr via these ops lets authors write
    # ``a & b & ~c`` naturally without thinking about wrapping.
    def __invert__(self) -> "Expr":
        return Expr.not_(self.expr())

    def __and__(self, other) -> "Expr":
        return Expr.and_(self.expr(), _ensure_expr(other))

    def __rand__(self, other) -> "Expr":
        return Expr.and_(_ensure_expr(other), self.expr())

    def __or__(self, other) -> "Expr":
        return Expr.or_(self.expr(), _ensure_expr(other))

    def __ror__(self, other) -> "Expr":
        return Expr.or_(_ensure_expr(other), self.expr())

    def as_tuple(self) -> Tuple[Any, ...]:
        """The (predicate_name, *args) tuple a State holds."""
        t = self._tuple
        if t is None:
            t = self._tuple = (self.pred,) + self.args
        return t

    def expr(self) -> "_FactExpr":
        """This fact as an :class:`Expr`, built once and reused.

        Every ``&``/``|``/``~`` on a Fact used to allocate a fresh
        ``_FactExpr`` wrapper; at ~1.4M wrappers per bna batch-4 plan
        that was one of the three largest costs in the search.
        """
        e = self._expr
        if e is None:
            e = self._expr = _FactExpr(self)
        return e

    def __repr__(self) -> str:
        sign = "" if self.polarity else "¬"
        return f"{sign}{self.pred}{self.args!r}"


# ── Expressions for preconditions ──────────────────────────────────────────


class Expr:
    """Boolean expression over facts. Built via ``&``, ``|``, ``~`` on facts.

    Authors return :class:`Expr` (or a bare :class:`Fact`) from
    :meth:`Action.pre`. The framework evaluates the expression against
    the current state to decide if the action is applicable.

    Construct via the class-method factories so the constructor stays
    private — users compose expressions through fact arithmetic, never
    by hand.
    """

    __slots__ = ("op", "args")

    def __init__(self, op: str, args: Sequence["Expr"]):
        self.op = op  # "and" | "or" | "not" | "fact" | "true" | "false"
        self.args = tuple(args)

    # ── Factories ───────────────────────────────────────────────────────
    @classmethod
    def and_(cls, a: "Expr", b: "Expr") -> "Expr":
        # FLATTENED. ``x & y & z`` built a left-nested binary tree, so a
        # ten-term precondition cost ten nodes and ten levels of
        # recursion in evaluate(). Merging same-op children keeps it one
        # node with ten args — same semantics, and evaluate()'s ``all``
        # short-circuits across the whole conjunction instead of once
        # per level.
        args = (a.args if a.op == "and" else (a,)) + \
               (b.args if b.op == "and" else (b,))
        return cls("and", args)

    @classmethod
    def or_(cls, a: "Expr", b: "Expr") -> "Expr":
        args = (a.args if a.op == "or" else (a,)) + \
               (b.args if b.op == "or" else (b,))
        return cls("or", args)

    @classmethod
    def not_(cls, a: "Expr") -> "Expr":
        return cls("not", (a,))

    @classmethod
    def true(cls) -> "Expr":
        return cls("true", ())

    @classmethod
    def false(cls) -> "Expr":
        return cls("false", ())

    # ── Combinators on Expr instances ───────────────────────────────────
    def __and__(self, other) -> "Expr":
        return Expr.and_(self, _ensure_expr(other))

    def __or__(self, other) -> "Expr":
        return Expr.or_(self, _ensure_expr(other))

    def __invert__(self) -> "Expr":
        return Expr.not_(self)

    # ── Evaluation against a frozenset of fact tuples ───────────────────
    def evaluate(self, state: FrozenSet[Tuple[Any, ...]]) -> bool:
        if self.op == "and":
            return all(a.evaluate(state) for a in self.args)
        if self.op == "or":
            return any(a.evaluate(state) for a in self.args)
        if self.op == "not":
            return not self.args[0].evaluate(state)
        if self.op == "true":
            return True
        if self.op == "false":
            return False
        # "fact" — handled by _FactExpr subclass.
        raise AssertionError(f"unknown expr op: {self.op!r}")

    def why(self, state: FrozenSet[Tuple[Any, ...]],
            changes: Optional[Dict[Tuple[Any, ...], int]] = None) -> Tuple[bool, Tuple[Tuple[Any, ...], ...]]:
        """The value, and facts that alone fix it: while each of them is
        there / not there as now, the expression has this value whatever
        else changes. What a memo keeps an answer by (planner/route.py
        ``FactMemo``).

        An ``and`` that is false needs ONE false term for that, an ``or``
        that is true one true term — any of them will do, and the choice
        only decides how long the answer lasts: the term whose facts have
        changed least so far (``changes``: fact -> times it changed), the
        later term on a tie. So "every item is through" stays answered by
        an item still far from it, not by the next one to arrive, and a
        step waiting on its own item's fact is not re-asked each time the
        hand changes."""
        op = self.op
        if op == "and" or op == "or":
            forcing = (op == "or")          # the value one term alone can force
            best = None
            every: List[Tuple[Any, ...]] = []
            for a in self.args:
                v, facts = a.why(state, changes)
                if v is forcing:
                    rank = max((changes.get(f, 0) for f in facts), default=0) if changes else 0
                    if best is None or rank <= best[0]:
                        best = (rank, facts)
                elif best is None:
                    every.extend(facts)
            if best is not None:
                return forcing, best[1]
            return (not forcing), tuple(every)
        if op == "not":
            v, facts = self.args[0].why(state, changes)
            return (not v), facts
        if op == "true":
            return True, ()
        if op == "false":
            return False, ()
        raise AssertionError(f"unknown expr op: {self.op!r}")


class _FactExpr(Expr):
    """Expr wrapping a single Fact — evaluates to fact-in-state."""

    __slots__ = ("fact",)

    def __init__(self, fact: Fact):
        super().__init__("fact", ())
        self.fact = fact

    def evaluate(self, state: FrozenSet[Tuple[Any, ...]]) -> bool:
        return self.fact.as_tuple() in state

    def why(self, state, changes=None):
        fact = self.fact.as_tuple()
        return (fact in state), (fact,)


def _ensure_expr(x: Any) -> Expr:
    """Coerce a Fact or Expr (or True/False) into an Expr."""
    if isinstance(x, Expr):
        return x
    if isinstance(x, Fact):
        return x.expr()
    if isinstance(x, bool):
        return Expr.true() if x else Expr.false()
    raise TypeError(
        f"expected Fact or Expr in pre(), got {type(x).__name__}: {x!r}"
    )


# ── Predicate — factory for facts and conditions ───────────────────────────


# Names of predicates declared with ``capacity=True`` — see Predicate
# and predicate() below. Populated at project-module-load time (when
# the project's ``actions.py`` calls ``predicate("x", capacity=True)``
# at the top level, same as every other predicate declaration) and
# consulted by build_precedence / derive_capacity_spans purely by
# fact-tuple name, since Fact/state tuples carry no reference back to
# the Predicate object that produced them.
_CAPACITY_PREDICATE_NAMES: set = set()


class Predicate:
    """A named relation. Apply to args to get a :class:`Fact`.

    Also serves as the canonical home for the predicate's auto-generated
    BT condition leaves: ``has_cap.condition(tube_3)`` returns a
    :class:`PredicateCondition` that checks ``has_cap(tube_3)`` in the
    workspace context.

    Predicate identity is by name. Two ``predicate("has_cap")`` calls
    return distinct objects but the facts they produce are
    interchangeable in state sets (it's the tuple that matters).

    ``capacity=True`` marks a predicate as a **shared-resource** fact
    rather than a causal one — a zero-arg (or item-agnostic) fact that
    toggles as different items pass through a single-capacity
    station: ``hand_empty``, ``scale_free``, ``nozzle_free``. See the
    module docstring's "Capacity facts" section for the full picture.
    """

    __slots__ = ("name", "capacity", "_cache")

    def __init__(self, name: str, *, capacity: bool = False):
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError(f"predicate name must be a Python identifier, got {name!r}")
        self.name = name
        self.capacity = capacity
        self._cache: "Dict[Tuple[Any, ...], Fact]" = {}
        if capacity:
            _CAPACITY_PREDICATE_NAMES.add(name)

    def __call__(self, *args: Any) -> Fact:
        """The positive fact for these arguments — one shared instance.

        Facts are immutable value objects (``+f``/``-f`` return new
        ones), so handing out the same instance twice is safe, and it
        turns the planner's hottest allocation into a dict hit: the
        expansion loop called this ~1.9M times for one bna batch-4 plan.
        Unhashable arguments simply skip the cache.
        """
        try:
            f = self._cache.get(args)
            if f is None:
                f = self._cache[args] = Fact(self.name, args, polarity=True)
            return f
        except TypeError:                 # unhashable arg — don't cache
            return Fact(self.name, args, polarity=True)

    def condition(self, *args: Any) -> py_trees.behaviour.Behaviour:
        """Build a BT ``PredicateCondition`` checking this predicate.

        The returned behaviour is *not* bound to a context yet — you
        wrap it with ``bind(ctx)`` at tree-construction time, or pass it
        through a builder helper that handles ctx threading. (For
        simplicity, projects usually pass ctx at construction; see
        :func:`make_predicate_condition`.)
        """
        return make_predicate_condition(self, args)

    def __repr__(self) -> str:
        return f"predicate({self.name!r})"


def predicate(name: str, *, capacity: bool = False) -> Predicate:
    """Public helper — same as ``Predicate(name)`` but reads nicer in
    project authoring files.

    ``capacity=True`` — declare this predicate as a shared-resource
    fact (e.g. ``hand_empty = predicate("hand_empty", capacity=True)``).
    :func:`build_precedence` then excludes it from causal-edge
    derivation (a capacity fact toggling across *different* items must
    not weld their action chains into one serial sequence), and
    :func:`derive_capacity_spans` picks it up to give the CP-SAT
    scheduler the narrower "these spans must not interleave" mutex
    constraint instead. Costs nothing to leave off — the default
    (``capacity=False``) is today's behaviour, unchanged.
    """
    return Predicate(name, capacity=capacity)


# ── Condition leaves auto-generated from predicates ────────────────────────


class _AutoCondition(PredicateCondition):
    """A :class:`PredicateCondition` derived from a predicate + bound args.

    Created via :meth:`Predicate.condition` or :func:`make_predicate_condition`.
    Reads the workspace state and tests fact-in-set.
    """

    def __init__(
        self,
        pred: Predicate,
        args: Tuple[Any, ...],
        ctx: Optional[WorkspaceContext] = None,
    ):
        name = f"is_{pred.name}({', '.join(map(repr, args))})"
        # ctx may be None when the leaf is constructed before context
        # is bound (e.g. when assembled into a tree by from_schedule).
        # The framework binds ctx at tick time via ``set_ctx``.
        super().__init__(name=name, ctx=ctx)  # type: ignore[arg-type]
        self.pred = pred
        self.args = args

    def check(self) -> bool:
        if self.ctx is None:
            return False
        facts = _facts_from_state(self.ctx.state)
        return (self.pred.name,) + self.args in facts


def make_predicate_condition(
    pred: Predicate,
    args: Sequence[Any],
    ctx: Optional[WorkspaceContext] = None,
) -> _AutoCondition:
    return _AutoCondition(pred=pred, args=tuple(args), ctx=ctx)


# ── State helpers ──────────────────────────────────────────────────────────


def _facts_from_state(state: Dict[str, Any]) -> set:
    """The framework keeps the live world-state facts in
    ``ctx.state["facts"]``. This helper lazy-creates the set on first
    read so callers can be agnostic about init order."""
    facts = state.get("facts")
    if facts is None:
        facts = set()
        state["facts"] = facts
    return facts


def state_to_frozen(state: Dict[str, Any]) -> FrozenSet[Tuple[Any, ...]]:
    """Take the mutable ctx.state and snapshot the facts as a frozenset.

    The planner only consumes frozensets of fact tuples — the
    framework calls this at the start of each plan request to convert
    the live, mutable state into a planner-friendly snapshot.
    """
    return frozenset(_facts_from_state(state))


# ── Shared lock on ctx.meta — for thread safety in Parallel composites ────


def _ctx_lock(meta: Dict[str, Any]) -> threading.RLock:
    """Return (lazily creating) the ctx-wide lock stored in meta.

    Used by ``_DSLActionLeaf._ensure_tool`` so concurrent leaves under
    a Parallel composite don't race on the ``current_tool`` field.
    Reentrant so nested helpers can also take it safely.
    """
    lock = meta.get("_lock")
    if lock is None:
        lock = threading.RLock()
        meta["_lock"] = lock
    return lock


# ── Precedence — for parallel scheduling ───────────────────────────────────


def _extract_pre_facts(
    expr: Any,
) -> Tuple[set, set]:
    """Walk a pre() Expr and split into (positives, negatives).

    Supports conjunction (& / and) and negation (~ / not) — the shape
    every Action in the codebase uses. OR / true / false are ignored
    (treated as no dependency) — preserves correctness conservatively.
    """
    pos: set = set()
    neg: set = set()

    def walk(e: Any) -> None:
        if isinstance(e, Fact):
            pos.add(e.as_tuple())
            return
        if isinstance(e, bool):
            return
        # _FactExpr stores a Fact
        if isinstance(e, _FactExpr):
            pos.add(e.fact.as_tuple())
            return
        if not isinstance(e, Expr):
            return
        if e.op == "and":
            for a in e.args:
                walk(a)
        elif e.op == "not":
            child = e.args[0]
            if isinstance(child, _FactExpr):
                neg.add(child.fact.as_tuple())
            elif isinstance(child, Fact):
                neg.add(child.as_tuple())
            # nested NOT-AND etc. are uncommon in lab protocols; ignore.

    walk(expr)
    return pos, neg


def _extract_eff_facts(branch: Any) -> Tuple[set, set]:
    """From an eff() branch's facts, split into (added, removed)."""
    added: set = set()
    removed: set = set()
    if branch is None:
        return added, removed
    if isinstance(branch, Fact):
        branch = (branch,)
    for f in branch:
        if not isinstance(f, Fact):
            continue
        if f.polarity:
            added.add(f.as_tuple())
        else:
            removed.add(f.as_tuple())
    return added, removed


def _walk_plan_metas(
    plan: Sequence[Any],
    protocol: Any,
    initial_state: Optional[FrozenSet[Tuple[Any, ...]]],
    ctx: Optional["WorkspaceContext"],
) -> List[Dict[str, set]]:
    """Shared state-walk behind :func:`build_precedence` and
    :func:`derive_capacity_spans` — both need the IDENTICAL per-action
    pre/eff extraction and forward-simulated state (a state-aware
    ``pre()``/``eff()`` must see the same world in both places, so the
    walk is written once here rather than duplicated).

    Returns one ``{"pre_pos", "pre_neg", "added", "removed"}`` dict of
    fact tuples per action, in plan order.
    """
    state: FrozenSet[Tuple[Any, ...]] = (
        initial_state if initial_state is not None else frozenset()
    )
    metas: List[Dict[str, set]] = []
    for action in plan:
        cls = protocol.get(action.name)
        if cls is None:
            metas.append({"pre_pos": set(), "pre_neg": set(),
                          "added": set(), "removed": set()})
            continue
        instance = cls()
        # Expose ctx + the simulated state at this plan step so any
        # state-aware pre/eff sees the right world. ctx is critical
        # for ``self._ctx_objects()`` lookups (param enumeration).
        if ctx is not None:
            instance.ctx = ctx  # type: ignore[attr-defined]
        instance.state = state
        params = tuple(action.params)
        # pre
        pre_expr = instance.pre(*params)
        pre_pos, pre_neg = _extract_pre_facts(pre_expr)
        # eff — default branch (first dict key).
        eff = _normalise_eff(instance.eff(*params), cls.__name__)
        first_branch = eff[next(iter(eff))]
        added, removed = _extract_eff_facts(first_branch)
        metas.append({"pre_pos": pre_pos, "pre_neg": pre_neg,
                      "added": added, "removed": removed})
        # Apply this action's effects to keep the simulated state in
        # sync for the next iteration.
        s = set(state)
        for f in first_branch:
            if not isinstance(f, Fact):
                continue
            if f.polarity:
                s.add(f.as_tuple())
            else:
                s.discard(f.as_tuple())
        state = frozenset(s)
    return metas


def _capacity_relaxation_helps(
    plan: Sequence[Any],
    protocol: Any,
) -> bool:
    """Would relaxing capacity-fact precedence let the scheduler find a
    better tool ordering than it can today?

    Only when some item's actions form MORE THAN ONE contiguous
    same-tool block — i.e. the item puts a tool down and picks it up
    again later (bd: gripper → pipettor → gripper for the re-cap
    chain). Then batching means "every item's block 1, then every
    item's block 2, …", which the capacity welding forbids.

    When every item is a single tool block (the common shape — pick,
    do things, put back, all with one tool), interleaving items can't
    reduce swaps: the schedule is already one swap in, one swap out.
    The welding costs nothing there, and relaxing it only hands
    CP-SAT a much larger search space to rediscover the same answer
    in — measured at 8-40x the solve time on exactly those projects,
    for an identical schedule. So we keep the edges and stay fast.

    Cheap: one pass over the plan, no state simulation.

    Tool-AGNOSTIC actions (no ``tool`` declared — they run with
    whatever is already held, e.g. a ``Weigh`` that just reads a
    balance) are transparent here: they don't end a block, because
    they force no swap. Counting them as boundaries would report a
    revisit for the very common pick → read → place shape and give
    every such project the expensive treatment for nothing.
    """
    meta = protocol.meta()
    blocks_by_item: Dict[Any, int] = {}
    last_tool_by_item: Dict[Any, Any] = {}
    for action in plan:
        if not action.params:
            continue                      # global bookends (Start/Park)
        m = meta.get(action.name)
        if not (m and m.tool_required):
            continue                      # tool-agnostic: inherits, no boundary
        item = action.params[0]
        if last_tool_by_item.get(item, m.tool) != m.tool or item not in last_tool_by_item:
            blocks_by_item[item] = blocks_by_item.get(item, 0) + 1
            last_tool_by_item[item] = m.tool
    return any(count > 1 for count in blocks_by_item.values())


def build_precedence(
    plan: Sequence[Any],          # list of workspace.planner.route.Step
    protocol: Any,                # workspace.bt.protocol.Protocol
    initial_state: Optional[FrozenSet[Tuple[Any, ...]]] = None,
    ctx: Optional["WorkspaceContext"] = None,
) -> List[set]:
    """Compute per-action causal predecessor sets from the plan.

    For each action at index ``i``, returns a set of earlier indices
    ``{j: j < i and action[i].pre intersects action[j].eff (default
    branch)}``. The scheduler uses this to allow actions with no
    causal dependency to overlap on different resources.

    Positive pre-facts (the action needs X to be true): predecessor =
    the most recent earlier action that ADDED X (or none, if X was
    true at t=0).

    Negative pre-facts (the action needs X to be false): predecessor =
    the most recent earlier action that REMOVED X.

    **Capacity facts are excluded** (predicates declared with
    ``predicate(name, capacity=True)``, e.g. ``hand_empty``). Such a
    fact toggles across *different* items sharing one physical slot
    (gripper payload, scale seat, …); tying precedence to "whichever
    action the GIVEN plan's linearization happens to have set it last"
    welds unrelated items' action chains together in whatever order
    the classical planner's search produced them — observed on a real
    protocol as batching collapsing into full one-item-at-a-time
    serialization the moment an item revisits the same tool twice
    (item 2's first gripper action ended up preceded by item 1's
    *very last* action, including its entire unrelated tool-2 phase in
    between). :func:`derive_capacity_spans` supplies the CP-SAT
    scheduler with the narrower constraint this fact actually implies
    (mutual exclusion of same-resource spans) instead, leaving the
    solver free to interleave items to minimise tool swaps. Actions'
    own ``pre()``/``eff()`` are untouched — this only changes which
    facts contribute a *scheduling* edge; the runtime leaf still
    re-checks the real precondition before executing.

    ``initial_state`` — needed when any action uses state-aware
    ``self.state``. The walker simulates state forward along the plan
    so each state-aware pre/eff sees the world it would actually see
    at runtime. Defaults to ``frozenset()`` — fine for purely static
    projects.

    ``ctx`` — set on each fresh action instance so state-aware bodies
    can also reach ``self.ctx`` (e.g. ``self.ctx.meta["objects"]`` to
    enumerate the current slice's items). Without it, helpers like
    ``self._ctx_objects()`` return ``{}`` and any pre/eff that depends
    on object enumeration silently returns no facts — which the
    scheduler then mis-reads as "no dependencies" and runs the action
    at t=0. Always pass ctx when calling this from a project context.
    """
    metas = _walk_plan_metas(plan, protocol, initial_state, ctx)
    # Only skip capacity edges when doing so can actually buy a better
    # tool ordering — see _capacity_relaxation_helps.
    skip_capacity = _capacity_relaxation_helps(plan, protocol)
    start = initial_state if initial_state is not None else frozenset()
    return _causal_edges(metas, skip_capacity, start)


def _causal_edges(metas: List[Dict[str, set]], skip_capacity: bool,
                  start: FrozenSet[Tuple[Any, ...]]) -> List[set]:
    """The producer-before-consumer edges of :func:`build_precedence`,
    from the walked metas."""
    # A capacity fact that is FALSE when the plan starts is held from
    # before the plan — a replan from an observed state with a vial in
    # the arm. Its first release in the plan is a hard predecessor of
    # every step that needs it: the spans cannot say so (the acquire
    # happened before the plan), so the edge stays for that first
    # adder whatever the relaxation. Measured: after a failed return,
    # the next vial's pick was scheduled before the return that frees
    # the hand.
    first_release: Dict[Tuple[Any, ...], int] = {}
    for j, mj in enumerate(metas):
        for f in mj["added"]:
            if f[0] in _CAPACITY_PREDICATE_NAMES and f not in start and f not in first_release:
                first_release[f] = j

    predecessors: List[set] = []
    for i, m in enumerate(metas):
        preds: set = set()
        # Positive pre — last earlier action that added the fact.
        # Stop at first remover (the fact was just removed; we're a bug).
        for f in m["pre_pos"]:
            if skip_capacity and f[0] in _CAPACITY_PREDICATE_NAMES:
                j = first_release.get(f)
                if j is not None and j < i:
                    preds.add(j)
                continue
            for j in range(i - 1, -1, -1):
                if f in metas[j]["added"]:
                    preds.add(j); break
                if f in metas[j]["removed"]:
                    break
        # Negative pre — last earlier action that removed the fact.
        for f in m["pre_neg"]:
            if skip_capacity and f[0] in _CAPACITY_PREDICATE_NAMES:
                continue
            for j in range(i - 1, -1, -1):
                if f in metas[j]["removed"]:
                    preds.add(j); break
                if f in metas[j]["added"]:
                    break
        predecessors.append(preds)
    return predecessors


def build_ordering(
    plan: Sequence[Any],
    protocol: Any,
    initial_state: Optional[FrozenSet[Tuple[Any, ...]]] = None,
    ctx: Optional["WorkspaceContext"] = None,
) -> List[set]:
    """The plan's FULL partial order — what the tree runs on.

    :func:`build_precedence` gives the scheduler the causal edges
    (producer before consumer). The tree needs one more kind: a
    consumer before the later action that UNDOES what it needed — an
    action that needs X true runs before every later action that
    removes X; one that needs X false runs before every later action
    that adds it. The tree runs on real durations: its resource
    branches drift from the clock, and without these edges a branch
    that runs ahead could undo a fact another branch has not consumed
    yet (``from_schedule``).

    The SCHEDULER runs on this same order (the launcher hands it this
    function as its precedence), not on :func:`build_precedence`
    alone: an order the scheduler is free to pick must be one the tree
    can run. With only the causal edges it placed a reader of a
    capacity fact (apc's ClearAnode needs ``hand_empty`` and leaves
    it) after the next item's Pick — nothing causal between them —
    while the tree held that Pick for the reader: a deadlock, the run
    standing still after a drop (bench, 2026-10-08). Every edge points
    forward in plan order, so the plan's own linearization always
    satisfies them and the scheduler's model is never infeasible;
    ``from_schedule`` refuses a schedule that contradicts one anyway.

    Capacity facts follow :func:`build_precedence` (skipped when the
    scheduler relaxed them — their mutual exclusion is a same-resource
    matter, kept by the branch order).
    """
    metas = _walk_plan_metas(plan, protocol, initial_state, ctx)
    skip_capacity = _capacity_relaxation_helps(plan, protocol)
    start = initial_state if initial_state is not None else frozenset()
    edges = _causal_edges(metas, skip_capacity, start)
    removers: Dict[Tuple[Any, ...], List[int]] = {}
    adders: Dict[Tuple[Any, ...], List[int]] = {}
    for k, mk in enumerate(metas):
        for f in mk["removed"]:
            removers.setdefault(f, []).append(k)
        for f in mk["added"]:
            adders.setdefault(f, []).append(k)
    for i, m in enumerate(metas):
        for f in m["pre_pos"]:
            if skip_capacity and f[0] in _CAPACITY_PREDICATE_NAMES:
                continue
            for k in removers.get(f, ()):
                if k > i:
                    edges[k].add(i)
        for f in m["pre_neg"]:
            if skip_capacity and f[0] in _CAPACITY_PREDICATE_NAMES:
                continue
            for k in adders.get(f, ()):
                if k > i:
                    edges[k].add(i)
    return edges


def derive_capacity_spans(
    plan: Sequence[Any],
    protocol: Any,
    initial_state: Optional[FrozenSet[Tuple[Any, ...]]] = None,
    ctx: Optional["WorkspaceContext"] = None,
) -> Dict[str, List[Tuple[int, int]]]:
    """Find the exclusive-occupancy spans a capacity fact implies.

    For each predicate declared ``capacity=True`` (e.g. ``hand_empty``),
    walks the plan and pairs each **acquire** — an action whose
    positive precondition needs the fact true AND whose own effect
    removes it (e.g. ``Pick``: needs ``hand_empty()``, sets
    ``-hand_empty``) — with the next **release** — an action whose
    effect adds the fact back (e.g. ``PlaceOnScale``: sets
    ``+hand_empty``). Each ``(acquire_idx, release_idx)`` pair is one
    span during which that item exclusively holds the resource; two
    spans on the same resource must never interleave (though several
    *disjoint* spans per item are normal — bd's tube visits the
    gripper across five separate hand_empty spans in one run: pick,
    the scale/inspect/scan/decap block, retrieve, pick-for-cap, and
    the final cap-and-return).

    A **reader** — an action whose precondition needs the fact true
    and whose effect neither removes nor adds it (a ``Load`` that
    picks from the rack and seats on the shaker inside one action:
    the hand is empty at both ends and busy in between) — is a span
    of its own, ``(i, i)``: it holds the resource for its own
    duration. Without it the scheduler may place such an action
    between another item's acquire and release, where its
    precondition is false (measured: ``unload(2)`` scheduled while
    the arm carried tube 3 to the balance).

    Returns ``{resource_name: [(acquire_idx, release_idx), ...]}`` —
    only resources with at least one span, in plan order. Feed
    straight to :func:`workspace.planner.cpsat_scheduler.schedule_cpsat`
    (``capacity_spans=``) so it can add a same-resource mutual-
    exclusion circuit; :func:`schedule_greedy` doesn't need this — it
    never reorders away from the given plan, so it stays correct
    without it.

    A capacity fact that gets acquired but never released before the
    plan ends is dropped with a warning (a released-elsewhere modeling
    bug, not something to silently paper over).

    Returns ``{}`` when :func:`build_precedence` kept the capacity
    edges (see :func:`_capacity_relaxation_helps`) — the mutex is
    already enforced by those edges there, and adding a second,
    weaker-propagating encoding of the same constraint would only slow
    the solver down. The two functions MUST agree on this: spans
    without dropped edges is merely redundant, but dropped edges
    without spans would lose the mutual exclusion entirely.
    """
    if not _capacity_relaxation_helps(plan, protocol):
        return {}
    metas = _walk_plan_metas(plan, protocol, initial_state, ctx)
    spans: Dict[str, List[Tuple[int, int]]] = {}
    open_at: Dict[str, int] = {}
    # SORTED, and that is load-bearing. ``_CAPACITY_PREDICATE_NAMES`` is
    # a set of STRINGS, and Python randomises string hashing per
    # process, so iterating it directly made the returned dict's
    # insertion order differ on every launch. The contents were always
    # identical — only the order changed — but the scheduler walks this
    # dict to add constraints, so CP-SAT received a differently-ordered
    # model each run and returned a different (equally valid) schedule.
    # See the determinism note in cpsat_scheduler.schedule_cpsat.
    for i, m in enumerate(metas):
        for name in sorted(_CAPACITY_PREDICATE_NAMES):
            needs = any(f[0] == name for f in m["pre_pos"])
            removes = any(f[0] == name for f in m["removed"])
            releases = any(f[0] == name for f in m["added"])
            if needs and removes and name not in open_at:
                open_at[name] = i
            elif releases and name in open_at:
                spans.setdefault(name, []).append((open_at.pop(name), i))
            elif needs and not removes and not releases:
                spans.setdefault(name, []).append((i, i))      # a reader: its own span
    for name, i in open_at.items():
        log.warning(
            "derive_capacity_spans: %r acquired at plan index %d but never "
            "released before the plan ended — dropping that span (the "
            "scheduler will not enforce mutual exclusion for it)",
            name, i,
        )
    return spans


def _normalise_eff(effs: Any, action_name: str) -> Dict[str, Tuple[Fact, ...]]:
    """Validate and normalise an ``Action.eff()`` return.

    Every ``eff()`` must return a **dict** mapping branch names to the
    facts that branch produces. A single-branch deterministic action
    looks like ``{"decapped": (-has_cap(t), +in_working(t))}``; a
    sensing action looks like ``{"light": ..., "heavy": ...}``.

    Branch values may be:
      * a single :class:`Fact`        → wrapped as ``(fact,)``
      * a tuple / list of Facts       → coerced to tuple
      * ``None`` (no facts in branch) → ``()``

    Returns a dict of ``{branch_name: tuple_of_facts}``. Raises
    ``TypeError`` if the outer shape isn't a dict — the framework
    rejects the legacy single-fact / tuple shortcut to keep one way
    of writing ``eff()``.
    """
    if not isinstance(effs, dict):
        raise TypeError(
            f"{action_name}.eff() must return a dict of "
            f"{{branch_name: facts}} — got {type(effs).__name__}. "
            f"For a deterministic action, use a single-key dict like "
            f'{{"done": (+fact_a, -fact_b)}}.'
        )
    if not effs:
        raise ValueError(
            f"{action_name}.eff() returned an empty dict — needs at "
            f"least one branch (use {{\"none\": None}} for a no-op effect)."
        )
    out: Dict[str, Tuple[Fact, ...]] = {}
    for name, branch in effs.items():
        if branch is None:
            out[name] = ()
        elif isinstance(branch, Fact):
            out[name] = (branch,)
        else:
            out[name] = tuple(branch)
    return out


def _default_branch(effs: Dict[str, Any]) -> str:
    """The first key of the eff dict — the planner's default projection.

    Python 3.7+ guarantees dict insertion order, so "first" is whatever
    the author wrote first.
    """
    return next(iter(effs))


# ── Action — the unified declaration ───────────────────────────────────────


# Snake-case the class name (Decap → "decap", DispenseHeavy → "dispense_heavy").
_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")


def _to_snake(name: str) -> str:
    return _CAMEL_RE.sub("_", name).lower()


class Action:
    """Base class for declarative actions.

    Subclass once per action, and list the subclass in the project's
    ROUTE (``workspace.bt.protocol``) — that is what makes it a step of
    the run. From the class the framework derives:

      * a planner :class:`~workspace.planner.route.Template`
        (preconditions + effects),
      * an ``ActionMeta`` for the scheduler (duration + resource),
      * a BT leaf (``execute`` body wrapped in :class:`RecipeAction` so
        threading + cancellation come for free),
      * tool-swap, pre/post-check, and trigger semantics matching the
        project-guide vocabulary.

    A subclass that is NOT in the ROUTE — an abstract base that only
    shares code, a helper — is never planned. No flag says so.

    Class attributes (the **pace_or-style vocabulary**, see project-guide.md):

        params:             Parameter names — list of strings. Most lab
                            actions have one param: ``["tube"]``.
        duration:           Estimated seconds. Used by the scheduler.
                            Defaults to 1.
        tool:               Tool the robot must hold during this action.
                            Three shapes:

                              * **unset** (default sentinel) — **tool-agnostic**:
                                no constraint, no swap scheduled. Use
                                this for actions that don't drive the
                                robot (e.g. a shaker action on a
                                shaker resource).
                              * ``"gripper"`` (string) — robot must
                                hold this tool when the action runs;
                                framework auto-swaps if needed.
                              * ``None`` — explicitly release the
                                currently-held tool.

                            One tool per action — keep actions atomic.
        tool_swap_duration: Seconds inserted before this action when the
                            previous same-resource action held a
                            different ``tool``. Per-action so swap
                            times can differ (gripper vs. needle racks
                            are at different distances). Default 10.
        resource:           Hardware lock(s) this action claims for
                            scheduling. Three shapes:
                              * ``None``               — claims nothing,
                                                         unlimited parallel.
                              * ``"robot"`` (string)   — single lock.
                              * ``["robot","scale"]``  — multiple locks
                                claimed simultaneously (e.g. arm holds
                                a tube on the scale while it reads).
                            Two actions sharing ANY lock cannot overlap.
                            An autonomous peripheral (shaker running on
                            its own) gets its own lock (``"shaker_1"``)
                            and the robot is free.
        pre_check:          Name of a check method (in ``Checks`` class)
                            to run **before** the tool swap. On False
                            the action is skipped entirely (no tool
                            swap happens). Can be a list of names.
        post_check:         Name of a check method to run after the
                            action completes. Same shape as pre_check.
        recovery:           What happens when the robot stops in the
                            middle of one of this action's motions
                            (workspace.recovery.FaultRecovery, the
                            platform default). Set a subclass's instance
                            for an action that needs its own.
        on_stop:            A branch of ``eff()`` (never the first): the
                            action ENDS with it when the robot stops in
                            one of its motions, instead of ``recovery``.
                            Nothing moves; the next step of the run is
                            the ROUTE's step whose ``pre`` asks for a
                            fact the branch asserts — the project's own
                            recovery, with ``self.stop``
                            (workspace.recovery). Its last exit is not
                            fused into the next action: it is finished
                            before the action ends, so a stop in it is
                            still this action's.
    Methods to override:
        pre(self, *params)     -> Expr or Fact or bool
        eff(self, *params)     -> tuple of Facts (use +/- for add/remove)
        execute(self, *params) -> bool | None  (raise to signal failure)
        cancel(self, *params)  -> None  (optional) — stop a running
                                  execute GRACEFULLY when the leaf is
                                  terminated mid-flight (replan, park,
                                  abort): signal the device loop's own
                                  stop (rcp["shaker"].stop_shaking()).
                                  Without it the worker is cancelled
                                  hard at its next rt.checkpoint().

    Sim vs. real mode is a **framework-level** decision driven by
    ``core._simulation_mode``. Action subclasses don't have to think
    about it — write ``execute`` as the real-hardware logic; in sim
    mode the framework's leaf wrapper sleeps for ``duration`` and
    skips ``execute``.
    """

    # Sentinel that distinguishes "unset" from "set to None" for tool.
    _TOOL_UNSET = object()

    def __class_getitem__(cls, spec):
        """``Cls[offset]`` / ``Cls[offset, count]`` — this step tagged
        with the round it acts on in a phase's ``cycle``
        (:class:`workspace.bt.phase.CycleStep`)."""
        from workspace.bt.phase import CycleStep
        if isinstance(spec, tuple):
            if len(spec) != 2:
                raise TypeError(f"{cls.__name__}[offset, count] takes two values, got {spec!r}")
            offset, count = spec
        else:
            offset, count = spec, None
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise TypeError(f"{cls.__name__}[{offset!r}]: the round offset is an int (0 this round, -1 the previous)")
        if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 1):
            raise TypeError(f"{cls.__name__}[{offset}, {count!r}]: the count is a positive int")
        return CycleStep(cls, offset, count)

    # ── Required class attributes (override in subclass) ────────────────
    params:              List[str] = []
    duration:            int = 1
    resource:            Any = None    # None | "name" | ["a", "b"]
    tool:                Any = _TOOL_UNSET   # unset | None | "name"
    tool_swap_duration:  int = 10      # gap before this action when tool changes
    pre_check:           Any = None    # str | list[str] | None
    post_check:          Any = None
    # What happens when the robot stops in the middle of one of this
    # action's motions (an alarm, it hit something): the operator's
    # Clear / Resume, then on from the same line. A subclass of
    # FaultRecovery here gives this action its own (workspace.recovery).
    recovery:            FaultRecovery = FaultRecovery()
    on_stop:             Optional[str] = None

    # Lifecycle-event hook.
    #
    #   * ``None`` (default) — fires as part of the goal-directed plan.
    #   * ``"park"``         — runs when the operator clicks Park.
    #                          Never a route step; the launcher
    #                          collects every ``trigger="park"`` class
    #                          into the Park-cleanup subtree. Typical: release
    #                          the held tool, return home, dispose waste.
    trigger:             Optional[str] = None

    # ── Framework-managed per-call attributes ──────────────────────────
    # These are set by the framework before invoking pre()/eff() so
    # action bodies can read them directly:
    #
    #   self.state    — frozenset of fact tuples (the world *before*
    #                   this action's effects apply). Use it for
    #                   "operates on whatever's currently loaded"
    #                   logic (e.g. shake() shakes every loaded tube).
    #   self.ctx      — the WorkspaceContext (recipes, runtime, meta).
    #                   Always available once registered.
    #
    # Static-shape actions ignore these; they're only read by overrides
    # that opt into state-aware behavior.
    #   self.stop     — in execute(): the robot stop this step recovers
    #                   (workspace.recovery.Stop), None in every other.
    state: Optional[State] = None
    ctx:   Any = None
    stop:  Any = None

    # ── Registration ────────────────────────────────────────────────────
    # Every subclass is recorded in the active ActionRegistry on class
    # creation, by its snake-case name — the process-wide "what is
    # defined" table. What RUNS is the ROUTE (workspace.bt.protocol);
    # the registry only resolves ``trigger = "park"`` classes, which
    # live outside the route.
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        ActionRegistry.current().register(_to_snake(cls.__name__), cls)

    # ── Authors override these ──────────────────────────────────────────
    def pre(self, *args: Any) -> Any:  # pragma: no cover - abstract-ish
        """Precondition expression. Default = always applicable.

        Returning a bare :class:`Fact` is shorthand for "this fact is
        true in state"; otherwise return an :class:`Expr`.
        """
        return True

    def eff(self, *args: Any) -> Dict[str, Any]:
        """Effects of the action — always a dict of named branches.

        Every action returns a ``dict`` keyed by **branch name**. The
        value is the facts that branch produces:

          * single fact:                ``{"decapped": +in_working(t)}``
          * multiple facts (tuple):     ``{"decapped": (-has_cap(t), +in_working(t))}``
          * no change in this branch:   ``{"observed": None}``

        Deterministic actions have **one** key (name it after the
        outcome state — past tense reads naturally):

            def eff(self, tube):
                return {"decapped": (-has_cap(tube), +in_working(tube))}

        Non-deterministic / sensing actions have **multiple** keys.
        ``execute()`` returns the chosen branch name:

            def eff(self, tube):
                return {
                    "light": +weighed(tube),
                    "heavy": (+weighed(tube), +weight_heavy(tube)),
                }
            def execute(self, tube):
                w = self.ctx.recipes["scale"].weight()
                return "heavy" if w > HEAVY_THRESHOLD else "light"

        The **first key** is the planner's default projection. When
        ``execute()`` returns a non-default key at runtime, the
        framework applies that branch and raises ``ReplanRequested``
        so downstream actions re-evaluate against observed state.

        Use ``+predicate(args)`` to ADD a fact and ``-predicate(args)``
        to REMOVE one.

        This mirrors PDDL's ``oneof`` non-deterministic effects
        (PPDDL, ~2002), with named branches instead of anonymous ones
        for readability.
        """
        return {"none": None}

    def execute(self, *args: Any) -> str:  # pragma: no cover - abstract
        """Run the recipe. **Must return the branch name** — a string
        that matches one of the keys in ``eff()``.

        For a deterministic action with a single-branch eff, just
        return that single key:

            def eff(self, tube):
                return {"decapped": (-has_cap(tube), +in_working(tube))}
            def execute(self, tube):
                ... do the work ...
                return "decapped"

        For a sensing action, return whichever key reflects what the
        hardware observed:

            def execute(self, tube):
                w = self.ctx.recipes["scale"].weight()
                return "heavy" if w > HEAVY_THRESHOLD else "light"

        Return ``False`` to signal failure (no effects applied; the BT
        may retry / replan). Any other return type is rejected with a
        warning and treated as failure — there's exactly one way to
        pick a branch, matching ``eff()``'s "always a dict" rule.

        Simulation vs real hardware is the **workspace SDK's** job —
        ``core.robot_api`` is ``SimulationAPI`` in sim mode and
        ``Dorna()`` in real mode. Recipes called from ``execute`` go
        through that abstraction transparently; the framework doesn't
        intervene.
        """
        # Default — the base class's default eff() returns
        # {"none": None}; matching that for the no-op case.
        return "none"

    def param_iter(self, state: State) -> Iterable[Tuple[Any, ...]]:
        """Yield candidate parameter tuples for the planner.

        Default: read ``ctx.meta["objects"][param_name]`` for each
        declared param and yield the Cartesian product. Most projects
        just set ``ctx.meta["objects"]["tube"] = range(batch_size)``
        and never override this. Override for filtering or per-state
        dynamic enumeration.
        """
        objects = self._ctx_objects()
        if not self.params:
            yield ()
            return
        pools = [list(objects.get(p, [])) for p in self.params]
        # Cartesian product.
        from itertools import product
        for combo in product(*pools):
            yield combo

    def _ctx_items(self) -> List[Any]:
        """The batch's items still IN THE RUN — every item of the
        windowed dimension (``slice_dim``) that is not ``removed``, read
        from the state this pre/eff is evaluated against. What a gate
        over the whole batch loops over (Park: "every item through the
        last phase"), never ``_ctx_all_objects()`` — a removed item never
        reaches the last phase, and a gate over it would hold forever
        (bt-framework-guide §8.5)."""
        ctx = getattr(self, "ctx", None)
        meta = (getattr(ctx, "meta", None) or {}) if ctx is not None else {}
        pools = meta.get("all_objects") or {}
        dim = meta.get("slice_dim") or (next(iter(pools)) if len(pools) == 1 else None)
        if dim is None:
            if not pools:
                return []
            raise ValueError(
                f"{type(self).__name__}: _ctx_items() needs the item dimension — "
                f"objects has {list(pools)}; set slice_dim in launch.yaml")
        pool = list(pools.get(dim, []))
        facts = getattr(self, "state", None)
        if facts is None and ctx is not None:
            facts = state_to_frozen(ctx.state)
        from workspace.bt.remove import open_items
        return open_items(facts or frozenset(), pool)

    def _ctx_removed(self, item: Any) -> Optional[Dict[str, Any]]:
        """How ``item`` left the run — ``{"by", "outcome", "phase",
        "because_of"}`` — or ``None``: what an audit status reads."""
        ctx = getattr(self, "ctx", None)
        if ctx is None:
            return None
        from workspace.bt.remove import info
        return info(ctx, item)

    # ── Internal — accessed by ActionRegistry / leaf factory ────────────
    def _ctx_objects(self) -> Dict[str, Iterable[Any]]:
        """Object pools the planner enumerates over **for the current
        slice**. When slicing is active, the framework narrows
        ``ctx.meta["objects"][slice_dim]`` to the current window each
        replan. Most pre/eff bodies want this — they iterate over only
        the items the planner is currently thinking about.
        """
        ctx = getattr(self, "ctx", None)
        if ctx is None:
            return {}
        return (ctx.meta or {}).get("objects", {})

    def _ctx_all_objects(self) -> Dict[str, Iterable[Any]]:
        """Object pools across the **entire batch**, not narrowed by
        slicing. Read this when an action's effect must touch every
        item regardless of which slice the planner is currently on —
        e.g. a ``Start`` action that seeds initial facts for all tubes
        once, at the head of the protocol. Reading the sliced view via
        :meth:`_ctx_objects` would leave later slices stranded without
        their initial facts.
        """
        ctx = getattr(self, "ctx", None)
        if ctx is None:
            return {}
        return (ctx.meta or {}).get("all_objects", {})


# ── Action registry — the source of truth for one project's actions ────────


class ActionRegistry:
    """Every :class:`Action` subclass defined in the process, by name.

    The route (``workspace.bt.protocol.Protocol``) says what runs; this
    table says what exists — it resolves ``trigger = "park"`` classes,
    which are outside the route, and names for the GUI. By default one
    global registry collects all declarations; tests or projects that
    want isolation push a fresh one via :meth:`use` (context manager).
    """

    _stack: List["ActionRegistry"] = []

    def __init__(self):
        self._actions: Dict[str, Type[Action]] = {}

    # ── Class-method API ───────────────────────────────────────────────
    @classmethod
    def current(cls) -> "ActionRegistry":
        if not cls._stack:
            cls._stack.append(ActionRegistry())
        return cls._stack[-1]

    def use(self) -> "_RegistryCtx":
        """Push this registry as ``current`` for the duration of a
        with-block. Useful for isolating tests."""
        return _RegistryCtx(self)

    # ── Registration & lookup ──────────────────────────────────────────
    def register(self, name: str, cls: Type[Action]) -> None:
        if name in self._actions and self._actions[name] is not cls:
            log.warning(
                "ActionRegistry: re-registering %r (was %s, now %s)",
                name, self._actions[name].__name__, cls.__name__,
            )
        self._actions[name] = cls

    def get(self, name: str) -> Optional[Type[Action]]:
        return self._actions.get(name)

    def names(self) -> List[str]:
        return list(self._actions.keys())

class _RegistryCtx:
    """Push/pop ActionRegistry on the class-level stack."""

    def __init__(self, registry: ActionRegistry):
        self._registry = registry

    def __enter__(self) -> ActionRegistry:
        ActionRegistry._stack.append(self._registry)
        return self._registry

    def __exit__(self, *exc) -> None:
        ActionRegistry._stack.pop()


# ── BT leaf wrapping a DSL Action ──────────────────────────────────────────


class _DSLActionLeaf(RecipeAction):
    """RecipeAction created on-the-fly from a registered :class:`Action`.

    Honors the full pace_or-style vocabulary (project-guide.md §5):

      * ``pre_check`` runs before tool-swap and execute; on False, the
        whole action is skipped (success status — moving on).
      * Tool-swap (if ``Action.tool`` differs from currently-held tool)
        is performed by the framework; recipes ``rcp["<tool>"].pick()`` /
        ``rcp["<old_tool>"].place()`` from the recipes dict. Skipped
        when the tool's recipe isn't loaded (sim with empty recipes).
      * ``execute()`` runs the Action body (or sleeps for ``duration``
        in sim mode).
      * ``post_check`` runs after execute; on False the leaf reports
        FAILURE so the BT can retry/recover.
      * ``apply_effects()`` mirrors the declared ``eff()`` facts onto
        ``ctx.state["facts"]``.
    """

    def __init__(
        self,
        ctx: WorkspaceContext,
        action_cls: Type[Action],
        item_index: int,
    ):
        name = _to_snake(action_cls.__name__) + f"(t{item_index})"
        super().__init__(name=name, ctx=ctx)
        self._cls = action_cls
        self._item = item_index
        # Instantiate once; reused across run() and apply_effects().
        self._instance = action_cls()
        self._instance.ctx = ctx  # type: ignore[attr-defined]
        # For non-deterministic eff (dict): execute() returns a branch
        # name; apply_effects looks it up here. ``None`` = use default.
        self._branch_choice: Optional[str] = None
        # A robot stop ends this action now (recovery.ends): only while
        # execute() runs — not its tool swap or its checks.
        self.stop_ends = False
        self._stopped = None            # the Stop it ended on
        self._error: Optional[str] = None       # what it raised

    def cancel(self) -> bool:
        """Forward to the action's own ``cancel(*params)`` when it has
        one — a graceful stop of its device loop; see Action."""
        fn = getattr(self._instance, "cancel", None)
        if not callable(fn):
            return False
        fn(*self._params())
        return True

    @property
    def recovery(self):
        """The action's own (Action.recovery)."""
        return self._instance.recovery

    def uses_robot(self) -> bool:
        """From the action's declared ``resource``, normalised the way
        the launcher does for the scheduler: unset means the robot."""
        from workspace.planner.plan_scheduler import _resources
        return "robot" in (_resources(getattr(self._cls, "resource", None)) or ("robot",))

    def _params(self) -> Tuple[Any, ...]:
        # Convention: single-param actions use the item index directly.
        # Zero-param actions (e.g. global cleanup, per-resource hardware
        # cycles) pass nothing. Multi-param actions need a project-
        # specific override.
        if not self._cls.params:
            return ()
        return (self._item,)

    def episode_args(self) -> Dict[str, Any]:
        return dict(zip(self._cls.params, self._params()))

    def episode_outcome(self) -> Dict[str, Any]:
        """The leaf's, plus ``skipped`` (its pre_check said so) and the
        ``branch`` of eff() it ended with."""
        if self._error is not None:
            return {"result": "error", "error": self._error}
        out = super().episode_outcome()
        if out["result"] == "ok":
            out = {"result": "skipped"} if self._skipped else {**out, "branch": self._branch_choice}
        return out

    # ── pre/post check helpers ─────────────────────────────────────────

    def _run_checks(self, names) -> bool:
        """Run one or more named checks from the project's Checks
        instance (``ctx.meta['checks']``).

        A check callable may return either:
          * ``bool`` — pass/fail directly.
          * ``(bool, message)`` — pace_or convention. The message is
            logged on failure and otherwise ignored.

        Returns True iff every named check passes.
        """
        if not names:
            return True
        if isinstance(names, str):
            names = [names]
        checks = (self.ctx.meta or {}).get("checks") or {}
        for cname in names:
            fn = checks.get(cname)
            if fn is None:
                self.log.warning("check %r is not registered — treating as pass", cname)
                continue
            try:
                rv = fn(self._item)
            except Exception as ex:
                self.log.warning("check %r raised: %s — treating as fail", cname, ex)
                return False
            # Accept bool or (bool, message) — pace_or returns tuples.
            if isinstance(rv, tuple) and len(rv) >= 1:
                ok = bool(rv[0])
                msg = rv[1] if len(rv) > 1 else ""
            else:
                ok = bool(rv)
                msg = ""
            if not ok:
                self.log.info("check %r failed: %s", cname, msg)
                return False
        return True

    # ── tool-swap helper ───────────────────────────────────────────────

    def _ensure_tool(self) -> None:
        """Inline tool-swap fallback for projects that don't drive
        swaps via :class:`SwapLeaf`. If the scheduler emits SwapLeaf
        nodes, ``current_tool`` is already correct by the time the
        action ticks and this method is a no-op.

        Any action that declared a ``tool`` opinion (string name or
        explicit ``None`` for "drop") goes through the swap,
        regardless of which resource it claims. This makes the
        attribute mean what it says — declare ``tool=X``, get X on
        the changer — without a hidden resource filter.

        Thread-safe via the ctx-wide lock so concurrent leaves don't
        race on ``ctx.meta["current_tool"]``.
        """
        wanted = self._cls.tool
        # Sentinel: "keep whatever's currently held" — do nothing.
        if wanted is Action._TOOL_UNSET:
            return
        meta = self.ctx.meta if isinstance(self.ctx.meta, dict) else {}
        lock = _ctx_lock(meta)
        with lock:
            current = meta.get("current_tool")
            if current == wanted:
                return
            rcp = self.ctx.recipes or {}
            # Drop the old tool first (if held).
            if current is not None:
                old = rcp.get(current)
                if old is not None:
                    try:
                        old.place()
                    except Exception as ex:
                        self.log.warning("tool place(%r) raised: %s", current, ex)
            # Pick up the new tool (if any).
            if wanted is not None:
                new = rcp.get(wanted)
                if new is not None:
                    try:
                        new.pick()
                    except Exception as ex:
                        self.log.warning("tool pick(%r) raised: %s", wanted, ex)
            # Track current tool whether or not the recipe existed —
            # subsequent actions need to know what's nominally held.
            meta["current_tool"] = wanted

    # ── BT lifecycle ────────────────────────────────────────────────────

    def _publish(self, event: Dict[str, Any]) -> None:
        """Emit a leaf-lifecycle event to ``ctx.meta["event_publisher"]``.

        Used by the schedule-visualisation websocket to track actual
        wall-clock starts/ends per action (the predicted durations in
        ActionMeta are estimates only). No-op when no publisher wired.

        Stamps the event with the current ``replan_id`` (the slice
        index) so consumers can distinguish between slices that share
        a leaf name — e.g. a parameterless ``ShakerOne`` action runs
        once per slice with the same ``self.name``, and the schedule
        modal needs the ``replan_id`` to place each occurrence in the
        right slice column.
        """
        meta = self.ctx.meta if isinstance(self.ctx.meta, dict) else None
        pub = (meta or {}).get("event_publisher")
        if pub is None:
            return
        event = {
            **event,
            "replan_id": (meta or {}).get("current_replan_id", 0),
        }
        try:
            pub(event)
        except Exception:
            # A buggy publisher must NEVER break the runtime.
            log.exception("event_publisher raised — ignoring")

    def execute(self) -> bool:
        # Reset branch selection — leaves can be re-ticked across
        # replans, so per-tick state needs fresh init.
        self._branch_choice = None
        self._skipped = False
        self._stopped = None
        self._error = None

        log.info("BT leaf START: %s", self.name)
        import time as _time
        self._publish({
            "type": "action_start", "name": self.name,
            "wall_ts": _time.time(),
        })

        try:
            return self._execute_body()
        finally:
            self._publish({
                "type": "action_end", "name": self.name,
                "wall_ts": _time.time(),
                "branch": self._branch_choice,
                "skipped": getattr(self, "_skipped", False),
            })

    def _execute_body(self) -> bool:
        """The leaf's work, and the one rule for an exception out of it.

        A raise — out of ``pre()``, the tool swap, a check, or
        ``execute()`` itself — means something is BROKEN: a link that
        is dead, a device that refused, a bug. Replanning cannot help:
        the facts have not moved, so the plan comes out identical and
        the same action runs into the same error — on the bna bench
        (2026-09-24) that was 8-14 replans a second, as fast as the plan
        could be rebuilt, until the no-progress cap ended the run
        INVALID, with nothing on the operator's screen. So the run PAUSES with the error on the timeline
        (``rt.step(level="error")``: an error message, beep) and nothing is
        retried. Resume: the leaf's failure is seen on the next tick and
        the engine replans from observed state — the action runs again
        on a world the operator has fixed. Or Park / Kill.

        ``return False`` keeps its meaning (this attempt failed —
        replan, no pause: bt-framework-guide "execute() returns False");
        ``RecipeUnavailable`` stays fatal; ``KillRequested`` and
        ``ActionCancelled`` are control flow and pass through.

        A robot command that did not finish never gets here: it is
        recovered on the line where it stopped (``Action.recovery``), or
        the action ends with its ``on_stop`` branch (``_run``).
        """
        try:
            return self._execute_steps()
        except RecipeUnavailable as ex:
            # FATAL, NOT REPLANNABLE — see RecipeUnavailable. Same exit
            # as a "killed" return: stop the run and state the cause,
            # instead of replanning into the identical plan until the
            # no-progress cap.
            log.error("BT leaf FATAL: %s — %s", self.name, ex)
            self._kill_runtime(f"{self.name}: {ex}")
            self._settle_motion_tail()
            return False
        except Exception as ex:
            # exc_info=True attaches the traceback so we can see WHICH
            # line raised — without it the operator only sees the
            # message and has to guess.
            log.warning(
                "BT leaf RAISE: %s — %s: %s",
                self.name, type(ex).__name__, ex,
                exc_info=True,
            )
            # A settled robot first (the held exit, if any), then the
            # pause: the operator finds the robot at a normal stop.
            self._error = f"{type(ex).__name__}: {ex}"
            self._settle_motion_tail()
            self._pause_on_raise(ex)
            return False

    def _execute_steps(self) -> bool:
        # 0. The declared pre() against the live facts. The schedule is
        #    derived from the plan and must never run a step ahead of
        #    what the facts allow; if it does, that is a scheduling
        #    fault to SEE — named here, then a replan from the observed
        #    state — never a motion to make on a world the model does
        #    not describe.
        #    A trigger="park" leaf is NOT a scheduled step: the operator
        #    asked for it, at whatever point the run is. Its pre() is
        #    the planned Park's (OperatorPark(Park) keeps the shape, no
        #    override), which says "every item through the last phase"
        #    — false by definition mid-run. Gating it here refused the
        #    cleanup and the engine exited with the robot standing
        #    where the last leaf left it (bna bench, 2026-09-22).
        facts = state_to_frozen(self.ctx.state)
        self._instance.state = facts
        expr = True if _is_park_trigger(self._cls) else self._instance.pre(*self._params())
        ok = expr if isinstance(expr, bool) else (
            expr.as_tuple() in facts if isinstance(expr, Fact) else expr.evaluate(facts))
        if not ok:
            pos, neg = _extract_pre_facts(expr)
            miss = [f"{f[0]}{f[1:]}" for f in sorted(pos, key=repr) if f not in facts]
            miss += [f"not {f[0]}{f[1:]}" for f in sorted(neg, key=repr) if f in facts]
            log.warning("BT leaf HOLD : %s — its pre() is false in the live facts (needs %s); "
                        "the schedule ran ahead of the facts — replanning",
                        self.name, ", ".join(miss) or "a computed condition")
            return False

        # 1. pre_check — runs BEFORE tool swap. False = skip the whole
        #    action (treated as success so the BT moves on without
        #    failing the parent sequence; matches pace_or semantics).
        if not self._run_checks(self._cls.pre_check):
            log.info("BT leaf SKIP : %s (pre_check failed)", self.name)
            self._skipped = True
            return True

        # 2. Tool swap (if needed).
        self._ensure_tool()

        # 3. Run the action's execute(). The workspace SDK's core
        #    handles sim vs. real internally (SimulationAPI vs Dorna)
        #    — the framework doesn't need to second-guess.
        #    Recipes are expected to BLOCK until the hardware finishes;
        #    long async ops (shake, incubate, …) implement that wait
        #    themselves. The framework runs execute() in a worker
        #    thread (see RecipeAction.initialise) so a blocking
        #    execute() doesn't freeze the engine tick loop.
        rv = self._run()

        # execute() must return:
        #   * str          — name of the chosen eff branch (the
        #                    common case, including deterministic
        #                    actions which return their only key)
        #   * "killed"     — RESERVED: fatal, no-motion abort. The
        #                    runtime is killed (engine exits before its
        #                    next tick, run ends INVALID / KILLED) and
        #                    the leaf fails. Never declare "killed" as
        #                    an eff branch — it is an exit, not an
        #                    effect. Any action may return it.
        #   * False        — action failed (no effects applied);
        #                    planner replans from observed state
        #
        # Anything else (None, True, ints, ...) is rejected as a
        # programmer error — keeps the contract consistent with
        # eff()'s "always a dict" rule: one way to pick a branch.
        if rv is False:
            log.warning("BT leaf FAIL : %s (execute returned False)", self.name)
            self._settle_motion_tail()
            return False
        if rv == "killed":
            log.warning('BT leaf KILL : %s (execute returned "killed")', self.name)
            self._kill_runtime(f"{self.name} ended the run (its execute returned \"killed\")")
            self._settle_motion_tail()
            return False
        if not isinstance(rv, str):
            effs = self._call_eff()
            keys = list(effs.keys()) if isinstance(effs, dict) else []
            log.warning(
                "BT leaf FAIL : %s.execute returned %r — expected one of %r",
                self._cls.__name__, rv, keys,
            )
            self._settle_motion_tail()
            return False
        self._branch_choice = rv

        # 4. post_check — runs AFTER execute. False = action FAILED.
        #    Not after a robot stop: the branch already says what it is.
        if self._stopped is None and not self._run_checks(self._cls.post_check):
            log.warning("BT leaf FAIL : %s (post_check failed)", self.name)
            self._settle_motion_tail()
            return False

        log.info("BT leaf DONE : %s (branch=%s)", self.name, rv)
        return True

    def _run(self):
        """``execute()``; with ``on_stop``, a robot stop in it ends it
        with that branch. Its held exit is finished inside, so a stop
        there is this action's too. Not in the step that recovers a stop:
        there the platform's Resume / Clear applies."""
        self._instance.stop = self.ctx.meta.get("stop")
        if self._cls.on_stop is None or self._instance.stop is not None:
            return self._instance.execute(*self._params())
        self.stop_ends = True
        try:
            rv = self._instance.execute(*self._params())
            self.ctx.workspace.components["core"].tail_flush(reason=f"{self.name} ends on a stop")
            return rv
        except ActionStopped as ex:
            stop = self._stopped = ex.stop
            stop.action, stop.item = self._cls.__name__, (self._item if self._cls.params else None)
            self.ctx.runtime.step(f"{stop.title}: {self.name} ends as {self._cls.on_stop!r}", level="error")
            log.warning("BT leaf STOP : %s — %s", self.name, stop.title)
            return self._cls.on_stop
        finally:
            self.stop_ends = False

    def _kill_runtime(self, reason: str) -> None:
        """Fatal, no-motion abort — the run ends INVALID / KILLED, saying
        ``reason`` (Runtime.kill)."""
        rt = getattr(self.ctx, "runtime", None)
        kill = getattr(rt, "kill", None)
        if callable(kill):
            kill(reason)

    def _settle_motion_tail(self) -> None:
        """Continuous-motion window, phase 2 (motion-guide §12): a
        SUCCESSFUL leaf leaves the held tail armed — the next robot
        action's fold fuses it. Every FAILURE path calls this instead:
        a killed runtime DROPS the tail (no motion after a kill — the
        operator may move the robot before the next command, and core
        drops a drifted tail anyway), anything else flushes it to its
        normal stop so replanning sees a settled robot."""
        try:
            core = self.ctx.workspace.components.get("core")
            if core is None:
                return
            rt = getattr(self.ctx, "runtime", None)
            if getattr(rt, "killed", False):
                core.tail_consume()   # drop — never move after a kill
            else:
                core.tail_flush(reason="action failed")
        except Exception:
            log.warning("BT leaf: motion-tail settle failed", exc_info=True)

    def _call_eff(self, state_snapshot: Optional[FrozenSet[Tuple[Any, ...]]] = None) -> Dict[str, Any]:
        """Call the action's eff(); state-aware effs receive a snapshot.

        At runtime we snapshot ``ctx.state["facts"]`` immediately before
        applying — same convention the planner uses (eff observes the
        state it's about to mutate, not the post-mutation state).
        """
        if state_snapshot is None:
            state_snapshot = frozenset(_facts_from_state(self.ctx.state))
        # ``self.state`` is the runtime equivalent of the planner's
        # state argument — state-aware eff bodies read it; static ones
        # ignore it.
        self._instance.state = state_snapshot
        raw = self._instance.eff(*self._params())
        return raw  # type: ignore[return-value]

    def apply_effects(self, state: Dict[str, Any]) -> None:
        # If pre_check skipped us, effects are NOT applied (the world
        # state remains as the planner left it; replanner can re-derive
        # the path from there). Matches pace_or's "skip the state" intent.
        if getattr(self, "_skipped", False):
            return

        # State-aware effs see a snapshot taken BEFORE mutations are
        # applied (matches the planner's contract).
        snapshot = frozenset(_facts_from_state(state))
        effs = _normalise_eff(self._call_eff(snapshot), self._cls.__name__)
        default = _default_branch(effs)
        chosen = self._branch_choice or default
        if chosen not in effs:
            self.log.warning(
                "%s.execute returned unknown branch %r — using default %r",
                self._cls.__name__, chosen, default,
            )
            chosen = default

        facts = _facts_from_state(state)
        from workspace.bt import remove as _remove
        added = [f.as_tuple() for f in effs[chosen] if f.polarity]
        removed = [f.as_tuple() for f in effs[chosen] if not f.polarity]
        # The stop to recover: open from the action it ended until the
        # step that recovers it is done (launcher: that step runs next).
        if self._stopped is not None:
            self._stopped.facts = tuple(added)
            self.ctx.meta["stop"] = self._stopped
        elif self._instance.stop is not None:
            self.ctx.meta["stop"] = None
        newly_removed = [t[1] for t in added if t[0] == _remove.REMOVED and t not in facts]
        for t in added:
            facts.add(t)
        for t in removed:
            facts.discard(t)
        # Capacity held per item — what a removal releases (bt/remove.py).
        _remove.note_effects(self.ctx, self._item if self._cls.params else None, removed, added)
        if newly_removed:
            gone = _remove.apply(self.ctx, facts, newly_removed,
                                 by=self._cls.__name__, outcome=chosen)
            self._publish({"type": "items_removed", "items": list(gone),
                           "by": self._cls.__name__, "outcome": chosen})
        episode = getattr(self.ctx.runtime, "episode", None)
        if episode is not None:
            episode.facts(self._action_no, snapshot, facts, by=self.name)

        # Effects are now in state — if a non-default branch fired, or
        # an item left the run, tell the engine to rebuild the tree so
        # downstream actions re-evaluate against the observed state.
        if chosen != default or newly_removed:
            # Replanning re-derives everything from OBSERVED state —
            # settle the robot first: a held motion tail executes to
            # its normal stop before the tree is rebuilt.
            try:
                _core = self.ctx.workspace.components.get("core")
                if _core is not None:
                    _core.tail_flush(reason="replanning")
            except Exception:
                log.warning("motion-tail flush before replan failed", exc_info=True)
            # Local import to avoid circular dependency at module load.
            from workspace.bt.engine import ReplanRequested
            raise ReplanRequested(
                f"{self._cls.__name__}({self._item}): removed {newly_removed}"
                if newly_removed else
                f"{self._cls.__name__}({self._item}): observed branch "
                f"{chosen!r} differs from planner's default {default!r}"
            )


# ── Convenience: bind ctx to auto-conditions when used in a tree ───────────
#
# Project tree code does e.g. ``has_cap.condition(tube_3)`` to get a BT
# condition. The returned _AutoCondition has ctx=None until wired into
# a tree. The framework's tree-construction path that uses these will
# call ``bind_conditions(root, ctx)`` to inject ctx where needed.


def bind_conditions(
    root: py_trees.behaviour.Behaviour,
    ctx: WorkspaceContext,
) -> None:
    """Walk a tree and inject ``ctx`` into every _AutoCondition leaf."""

    def _walk(node: py_trees.behaviour.Behaviour) -> None:
        if isinstance(node, _AutoCondition):
            node.ctx = ctx
        for child in getattr(node, "children", []) or []:
            _walk(child)

    _walk(root)


__all__ = [
    "Action",
    "ActionRegistry",
    "Expr",
    "Fact",
    "Predicate",
    "bind_conditions",
    "build_ordering",
    "build_precedence",
    "make_predicate_condition",
    "predicate",
    "state_to_frozen",
]
