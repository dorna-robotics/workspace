"""shaker example — Start → [Load(t) ×2 → Shake → Unload(t) ×2] → Park.

Pick 40 ml amber tubes from the rack, load them onto the 4-slot
shaker, shake, and return them — split into separate BT actions so
the planner's resource management is visible on the Gantt:

  Load(t):   rack slot → shaker slot            (resource: robot)
  Shake:     one mechanical cycle — shakes BOTH  (resource: shaker —
             loaded tubes at once                 NOT the robot; the
                                                  robot lane is free
                                                  while the shaker runs)
  Unload(t): shaker slot → back to rack slot    (resource: robot)

``batch_size`` operator kwarg sets how many tubes to run. The shaker
holds two tubes: tube ``t`` uses slot A1/A2 by ``t % 2``, and each
slot is a capacity fact (``slot_free``) — a tube waits for its slot,
so the next pair loads only as the last one is unloaded. A shake
couples a pair (``t // 2``): its ``pre`` spans the pair, so it waits
until both are seated (same shape as the phased example's shaker).
"""

from __future__ import annotations

from workspace.bt import Action, predicate


started   = predicate("started")
parked    = predicate("parked")
in_rack   = predicate("in_rack")     # tube waiting in the amber rack
in_shaker = predicate("in_shaker")   # tube sitting in a shaker slot
shaken    = predicate("shaken")      # tube has been shaken
done      = predicate("done")        # tube back in its rack slot

# Transient shaker slots — tube t passes through slot t % 2. A slot is a
# resource like the robot's hand: a capacity fact, taken by Load and
# given back by Unload.
SHAKER_SLOTS = ["A1", "A2"]
slot_free = {i: predicate(f"slot_free_{i}", capacity=True) for i in range(len(SHAKER_SLOTS))}


TUBE_RACK = "rack_amber_40ml_2x4_1"

SHAKE_DURATION = 10   # seconds per mechanical shake cycle


def _pair(action, tube):
    """The tubes that share a shake with ``tube``: its pair ``tube // 2``,
    those of them in the batch."""
    k = tube // len(SHAKER_SLOTS)
    tubes = action._ctx_all_objects().get("tube", [])
    return [t for t in tubes if t // len(SHAKER_SLOTS) == k] or [tube]


def _progress_pct(action) -> int:
    """Monotonic progress: 2 steps per tube (shaken, done)."""
    tubes = action._ctx_all_objects().get("tube", [])
    total = (len(tubes) or 1) * 2
    ctx_state = getattr(action.ctx, "state", None) or {}
    facts = ctx_state.get("facts") or set()
    n = sum(1 for t in tubes for p in (shaken, done) if (p.name, t) in facts)
    return int((n + 1) / total * 100)


def setup(**kwargs):
    """kwargs: batch_size (1..8 — the amber rack has 2×4 slots)."""
    batch_size = int(kwargs.get("batch_size", 1))
    tubes = list(range(batch_size))

    # ``Start.eff`` seeds ``in_rack(t)`` for every tube, which gates the
    # whole plan behind Start without adding ``& started`` to every
    # per-tube pre. The shaker's slots start free.
    facts = {(slot_free[i].name,) for i in slot_free}

    def item_done(state, tube):
        return (done.name, tube) in state

    def goal(state):
        return (
            (started.name,) in state
            and (parked.name,) in state
        )

    return {
        "initial_facts": frozenset(facts),
        "goal":          goal,
        "item_done":     item_done,
        "objects":       {"tube": tubes},
    }


class Start(Action):
    params   = []
    duration = 5
    resource = "robot"
    START_JOINTS = [0, 45, -90, 0, -45, 0, 100]

    def pre(self):
        return ~started()

    def eff(self):
        tubes = self._ctx_all_objects().get("tube", [])
        seeds = [+started()]
        for t in tubes:
            seeds.append(+in_rack(t))
        return {"started": tuple(seeds)}

    def execute(self):
        rt  = self.ctx.runtime
        rcp = self.ctx.recipes
        ws  = self.ctx.workspace
        core = ws.components["core"]
        rt.motor(1)
        # Home the rail before any move that assumes a homed axis:
        # set_axis_with_stop configures the axis + PID and homes against
        # the hard stop — already-homed axes (and sim) short-circuit to
        # True, so calling it every Start is cheap. A homing failure is
        # FATAL: return the reserved "killed" outcome — the runtime is
        # killed on the spot, nothing else runs, no motion ever happens
        # on the unhomed rail. The step says why, in the robot's own
        # words (its device state after the homing), and what to do;
        # the platform then says the run is killed. The operator must
        # Kill and Launch.
        if core.has_rail:
            rt.step("homing rail")
            if not rcp["robot"].set_axis_with_stop(core.rail_cfg):
                rt.step(f"Homing the rail failed — robot {core.dorna.state}: {core.dorna.msg or 'no message'}. "
                        "Release the E-stop and clear the robot (Disable alarm), then Kill and Launch.",
                        level="error")
                return "killed"
        rcp["robot"].park(joint=self.START_JOINTS)
        return "started"


class Load(Action):
    """Pick tube t from the rack and set it into shaker slot t % 2 —
    once that slot is free."""

    params    = ["tube"]
    duration  = 20
    resource  = "robot"
    tool      = "gripper"
    PLACE_PRM = dict(gravity_offset=4)

    def pre(self, tube):
        return in_rack(tube) & slot_free[tube % len(SHAKER_SLOTS)]()

    def eff(self, tube):
        return {"loaded": (-in_rack(tube), +in_shaker(tube), -slot_free[tube % len(SHAKER_SLOTS)]())}

    def execute(self, tube):
        rt  = self.ctx.runtime
        rcp = self.ctx.recipes

        slot = self.ctx.workspace.components[TUBE_RACK].slot["body"][tube]
        shaker_slot = SHAKER_SLOTS[tube % len(SHAKER_SLOTS)]

        rt.step(f"load {tube + 1}: rack {slot} → shaker {shaker_slot}")

        rcp["tube_rack"].pick(slot, soft_approach=True)
        rcp["shaker"].place(shaker_slot, **self.PLACE_PRM)

        return "loaded"


class Shake(Action):
    """One mechanical shake — shakes both tubes of a pair at once.

    The device shakes both slots in one cycle, so the shake couples the
    pair: parameterised by a tube (two identical params-free shakes
    cannot be told apart), its ``pre`` spans the tube's pair — every
    tube of it seated and unshaken — and its ``eff`` marks the pair
    shaken. The pair is static (``tube // 2``), so planner and replay
    agree whatever the order.

    ``resource = "shaker"`` (not the robot!) is the point of this
    example: on the Gantt the shake occupies the shaker lane while the
    robot lane is free for the scheduler.
    """

    params   = ["tube"]
    duration = SHAKE_DURATION
    resource = "shaker"

    def pre(self, tube):
        expr = ~shaken(tube)
        for t in _pair(self, tube):
            expr = expr & in_shaker(t)
        return expr

    def eff(self, tube):
        return {"shaken": tuple(+shaken(t) for t in _pair(self, tube))}

    def execute(self, tube):
        rt = self.ctx.runtime
        rt.step(f"shake {len(_pair(self, tube))} tube(s): {SHAKE_DURATION} s cycle")
        rt.step(_progress_pct(self), level="progress")
        self.ctx.recipes["shaker"].shake(duration=SHAKE_DURATION)
        return "shaken"


class Unload(Action):
    """Pick the shaken tube off the shaker and return it to its rack
    slot — its shaker slot is free for the next pair."""

    params    = ["tube"]
    duration  = 20
    resource  = "robot"
    tool      = "gripper"
    PLACE_PRM = dict(gravity_offset=4, soft_approach=True)

    def pre(self, tube):
        return in_shaker(tube) & shaken(tube)

    def eff(self, tube):
        return {"unloaded": (-in_shaker(tube), +slot_free[tube % len(SHAKER_SLOTS)](), +done(tube))}

    def execute(self, tube):
        rt  = self.ctx.runtime
        rcp = self.ctx.recipes

        slot = self.ctx.workspace.components[TUBE_RACK].slot["body"][tube]
        shaker_slot = SHAKER_SLOTS[tube % len(SHAKER_SLOTS)]

        rt.step(f"unload {tube + 1}: shaker {shaker_slot} → rack {slot}")
        rt.step(_progress_pct(self), level="progress")

        rcp["shaker"].pick(shaker_slot)
        rcp["tube_rack"].place(slot, **self.PLACE_PRM)

        return "unloaded"


class Park(Action):
    """Final park — planned by PDDL after every tube is back in the rack.

    Subclass and set ``trigger = "park"`` to reuse the same motion
    as an operator-initiated cleanup (see ``OperatorPark``).
    """
    params      = []
    duration    = 5
    resource    = "robot"
    tool        = None
    PARK_JOINTS = [0, 90, 0, 0, 0, 0, 100]

    def pre(self):
        tubes = self._ctx_items()
        if not tubes:
            return ~parked()
        expr = ~parked()
        for t in tubes:
            expr = expr & done(t)
        return expr

    def eff(self):
        return {"parked": (+parked(),)}

    def execute(self):
        rcp = self.ctx.recipes
        rcp["robot"].park(joint=self.PARK_JOINTS)
        return "parked"


class OperatorPark(Park):
    """Operator-initiated park — fires on the Park button, outside the plan."""
    trigger = "park"


# The route — the order an item meets the actions (workspace.bt.protocol).
# Being listed here is what makes an action part of the run.
ROUTE = [Start, Load, Shake, Unload, Park]
