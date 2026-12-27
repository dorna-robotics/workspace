"""feeder example — Start → FeedCap(c) × cap_count → Park.

``cap_count`` operator kwarg controls how many caps the run
transfers. Slots A1..A10 are used as destinations; extend
``CAP_HOLDER_SLOTS`` for larger runs.
"""

from __future__ import annotations

from workspace.bt import Action, predicate


started   = predicate("started")
parked    = predicate("parked")
cap_fed   = predicate("cap_fed")


CAP_HOLDER = "capholder_autosampler_2ml_5x10_1"


def setup(**kwargs):
    cap_count = int(kwargs.get("cap_count", 1))
    caps = list(range(cap_count))

    facts: set = set()

    def item_done(state, cap):
        return (cap_fed.name, cap) in state

    def goal(state):
        return (
            (started.name,) in state
            and (parked.name,) in state
        )


    return {
        "initial_facts": frozenset(facts),
        "goal":          goal,
        "item_done":     item_done,
        "objects":       {"cap": caps},
    }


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


class FeedCap(Action):
    """Transfer one cap from the feeder to the cap holder.

    Same pattern as ``sample_prep/actions.py:CapFed``:
    above → present_cap → pick → place.
    """

    params    = ["cap"]
    duration  = 10
    resource  = "robot"
    tool      = "cap_tool"
    PLACE_PRM = dict(gravity_offset=-15)

    def pre(self, cap):
        return started() & ~cap_fed(cap)

    def eff(self, cap):
        return {"placed": (+cap_fed(cap),)}

    def execute(self, cap):
        rt  = self.ctx.runtime
        rcp = self.ctx.recipes

        holder = self.ctx.workspace.components[CAP_HOLDER]
        slot = holder.slot["body"][cap]
        total = len(self._ctx_all_objects().get("cap", [])) or 1

        rt.step(f"cap {cap + 1}: feeder → cap_holder[{slot}]")
        rt.step(int((cap + 1) / total * 100), level="progress")

        rcp["feeder"].above(anchor="plate_center")
        rcp["feeder"].present_cap(rcp["inspector"])
        rcp["feeder"].pick(approach=False)
        rcp["cap_holder"].place(slot, **self.PLACE_PRM)

        return "placed"


class Park(Action):
    """Final park — planned by PDDL after every cap is fed.

    Subclass and set ``trigger = "park"`` to reuse the same motion
    as an operator-initiated cleanup (see ``OperatorPark``).
    """
    params      = []
    duration    = 5
    resource    = "robot"
    tool        = None
    PARK_JOINTS = [0, 90, 0, 0, 0, 0, 100]

    def pre(self):
        caps = self._ctx_items()
        if not caps:
            return ~parked()
        expr = ~parked()
        for c in caps:
            expr = expr & cap_fed(c)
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
ROUTE = [Start, FeedCap, Park]
