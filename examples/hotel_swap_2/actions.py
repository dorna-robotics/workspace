"""hotel_swap_2 example — Start → Move(step) × N → Park.

One SBS plate starts on hotel A's top shelf and walks through every
level of both hotels, back to where it started:

    A4 → B4 → B3 → B2 → B1 → A1 → A2 → A3 → A4

Each ``Move(step)`` is one pick + one place; step k waits for step k-1
(the plate has to be there before it can leave).
"""

from __future__ import annotations

from workspace.bt import Action, predicate


started = predicate("started")
parked  = predicate("parked")
moved   = predicate("moved")

# The walk: step k moves the plate from WALK[k] to WALK[k+1].
# (recipe, level) — levels count from 0, so 3 is the top shelf.
WALK = [("hotel_a", 3), ("hotel_b", 3), ("hotel_b", 2), ("hotel_b", 1), ("hotel_b", 0),
        ("hotel_a", 0), ("hotel_a", 1), ("hotel_a", 2), ("hotel_a", 3)]


def setup(**kwargs):
    step_count = int(kwargs.get("step_count", len(WALK) - 1))
    steps = list(range(step_count))

    facts: set = set()

    def item_done(state, step):
        return (moved.name, step) in state

    def goal(state):
        return (
            (started.name,) in state
            and (parked.name,) in state
        )

    return {
        "initial_facts": frozenset(facts),
        "goal":          goal,
        "item_done":     item_done,
        "objects":       {"step": steps},
    }


def _progress_pct(action) -> int:
    """Monotonic progress: count steps where moved(step) is in state."""
    steps = action._ctx_all_objects().get("step", [])
    total = len(steps) or 1
    ctx_state = getattr(action.ctx, "state", None) or {}
    facts = ctx_state.get("facts") or set()
    done = sum(1 for s in steps if (moved.name, s) in facts)
    # This action's eff hasn't applied yet; count +1 for it.
    done += 1
    return int(done / total * 100)


class Start(Action):
    params   = []
    duration = 5
    resource = "robot"
    START_JOINTS = [0, 45, -90, 0, -45, 0, 100]

    def pre(self):
        return ~started()

    def eff(self):
        return {"started": (+started(),)}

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


class Move(Action):
    """Move the plate one shelf along the walk: pick at WALK[step], place at WALK[step + 1]."""

    params    = ["step"]
    duration  = 20
    resource  = "robot"
    tool      = "gripper"

    def pre(self, step):
        expr = started() & ~moved(step)
        if step > 0:
            expr = expr & moved(step - 1)
        return expr

    def eff(self, step):
        return {"moved": (+moved(step),)}

    def execute(self, step):
        rt  = self.ctx.runtime
        rcp = self.ctx.recipes
        (src, src_level), (dst, dst_level) = WALK[step], WALK[step + 1]

        rt.step(f"move {step + 1}: {src} level {src_level + 1} → {dst} level {dst_level + 1}")
        rt.step(_progress_pct(self), level="progress")

        rcp[src].pick(level=src_level)
        rcp[dst].place(level=dst_level)
        return "moved"


class Park(Action):
    """Final park — planned by PDDL after every step of the walk.

    Subclass and set ``trigger = "park"`` to reuse the same motion
    as an operator-initiated cleanup (see ``OperatorPark``).
    """
    params      = []
    duration    = 5
    resource    = "robot"
    tool        = None
    PARK_JOINTS = [0, 90, 0, 0, 0, 0, 100]

    def pre(self):
        steps = self._ctx_items()
        if not steps:
            return ~parked()
        expr = ~parked()
        for s in steps:
            expr = expr & moved(s)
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
ROUTE = [Start, Move, Park]
