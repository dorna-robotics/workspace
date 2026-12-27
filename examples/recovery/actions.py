"""recovery example — Start → Take(t) → Place(t) → Cap(t) × N → Park,
and the project's own way back when the robot stops in Place.

A robot stop is an alarm, or the arm hitting something. ``Place`` names
the branch it ends with then (``on_stop``); nothing moves, and the next
step is ``RecoverPlace``, an ordinary action class: it asks the operator
on the project's own screen (``rt.ask(screen=…)``, hmi/recover.js), takes
the robot out of the decapper, and ends in what became of the tube.
"""

from __future__ import annotations

from workspace.bt import Action, predicate, removed


started       = predicate("started")
parked        = predicate("parked")
held          = predicate("held")            # the tube is in the gripper
seated        = predicate("seated")          # … in the decapper
capped        = predicate("capped")          # … capped, back in the rack
place_failed  = predicate("place_failed")    # the robot stopped placing it
hand_empty    = predicate("hand_empty", capacity=True)
decapper_free = predicate("decapper_free", capacity=True)


TUBE_RACK = "rack_autosampler_2ml_1"
DECAPPER  = "decapper_1"


def slot_of(workspace, tube: int) -> str:
    """The tube's rack slot, A1 … F8."""
    return workspace.components[TUBE_RACK].slot["body"][tube]


def setup(**kwargs):
    tubes = list(range(int(kwargs.get("tube_count", 1))))

    def item_done(state, tube):
        return (capped.name, tube) in state

    def goal(state):
        return (started.name,) in state and (parked.name,) in state

    def item_components(workspace, tube):
        slot = slot_of(workspace, tube)
        return [f"cap_autosampler_2ml_{slot}", f"tube_autosampler_2ml_{slot}"]

    return {
        "initial_facts":   frozenset({(hand_empty.name,), (decapper_free.name,)}),
        "goal":            goal,
        "item_done":       item_done,
        "item_components": item_components,
        "objects":         {"tube": tubes},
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
        core = self.ctx.workspace.components["core"]
        rt.motor(1)
        # Home the rail before any move that assumes a homed axis; a
        # failure is FATAL ("killed") — examples/capping has the why.
        if core.has_rail:
            rt.step("homing rail")
            if not rcp["robot"].set_axis_with_stop(core.rail_cfg):
                rt.step(f"Homing the rail failed — robot {core.dorna.state}: {core.dorna.msg or 'no message'}. "
                        "Release the E-stop and clear the robot (Disable alarm), then Kill and Launch.",
                        level="error")
                return "killed"
        rcp["robot"].park(joint=self.START_JOINTS)
        return "started"


class Take(Action):
    """The tube, from the rack into the gripper."""

    params   = ["tube"]
    duration = 8
    resource = "robot"
    tool     = "gripper"

    def pre(self, tube):
        return (started() & hand_empty() & decapper_free()
                & ~held(tube) & ~seated(tube) & ~capped(tube))

    def eff(self, tube):
        return {"held": (+held(tube), -hand_empty())}

    def execute(self, tube):
        slot = slot_of(self.ctx.workspace, tube)
        self.ctx.runtime.step(f"tube {slot}: out of the rack")
        self.ctx.recipes["tube_rack"].pick(slot)
        return "held"


class Place(Action):
    """The tube, from the gripper into the decapper. A robot stop in here
    ends it as ``place_failed``: RecoverPlace is next."""

    params   = ["tube"]
    duration = 6
    resource = "robot"
    tool     = "gripper"
    on_stop  = "place_failed"

    def pre(self, tube):
        return held(tube) & decapper_free() & ~place_failed(tube)

    def eff(self, tube):
        return {
            "seated":       (+seated(tube), -held(tube), +hand_empty(), -decapper_free()),
            "place_failed": (+place_failed(tube),),
        }

    def execute(self, tube):
        self.ctx.runtime.step(f"tube {slot_of(self.ctx.workspace, tube)}: into the decapper")
        self.ctx.recipes["decapper"].place()
        return "seated"


class RecoverPlace(Action):
    """The robot stopped in Place. Two questions, both on the project's
    screen: out of the decapper first, then what became of the tube.

      retry    it is straight in the gripper again: Place runs again
      seated   the robot had let go of it, and it sits well: on to Cap
      removed  it leaves the run; the other tubes go on

    No ``tool`` declared: it takes over with whatever the robot holds."""

    params   = ["tube"]
    duration = 60
    resource = "robot"

    def pre(self, tube):
        return place_failed(tube)

    def eff(self, tube):
        in_decapper = (-place_failed(tube), -held(tube), +hand_empty())
        return {
            "retry":   (-place_failed(tube),),
            "seated":  (+seated(tube), -decapper_free(), *in_decapper),
            "removed": (+removed(tube), *in_decapper),
        }

    def execute(self, tube):
        rt, ws, stop = self.ctx.runtime, self.ctx.workspace, self.stop
        slot = slot_of(ws, tube)
        info = {"tube": slot, "hit": stop.hit, "holding": stop.holding, "steps": stop.steps}

        rt.ask("The robot hit something" if stop.hit else "The robot stopped with an alarm",
               f"Placing tube {slot} in the decapper",
               {"out": "Move out"}, screen="stopped", info=info)
        stop.go_out()

        if stop.holding:
            answer = rt.ask("Fix the tube, then choose",
                            f"Tube {slot} is in the gripper, above the decapper",
                            {"retry": "Try again", "removed": "Take the tube out"},
                            screen="in_gripper", info=info)
        else:
            answer = rt.ask("Look at the tube, then choose",
                            f"Tube {slot} is in the decapper",
                            {"seated": "Go on", "removed": "Take the tube out"},
                            screen="in_decapper", info=info)

        if answer == "removed":
            # Whoever holds it lets go into the operator's hand.
            holder = ws.components["core"].current_tool() if stop.holding else ws.components[DECAPPER]
            holder.disable()
            ws.remove_component(f"tube_autosampler_2ml_{slot}")
        return answer


class Cap(Action):
    """Screw the cap on, and the tube back to its slot."""

    params   = ["tube"]
    duration = 20
    resource = "robot"
    tool     = "gripper"
    PLACE_PRM = dict(gravity_offset=4, soft_approach=True)
    REGRIP_PRM = dict(approach=False, tool_tcp_z_offset=-2)   # the capped tube, 2 mm deeper: capping pushed it down

    def pre(self, tube):
        return seated(tube) & hand_empty()

    def eff(self, tube):
        return {"capped": (+capped(tube), -seated(tube), +decapper_free())}

    def execute(self, tube):
        rcp  = self.ctx.recipes
        slot = slot_of(self.ctx.workspace, tube)
        self.ctx.runtime.step(f"tube {slot}: cap on, back to the rack")
        rcp["cap_holder"].pick(slot)
        rcp["decapper"].cap(exit=False, release=True)
        rcp["decapper"].pick(**self.REGRIP_PRM)
        rcp["tube_rack"].place(slot, **self.PLACE_PRM)
        return "capped"


class Park(Action):
    """Final park, once every tube still in the run is capped."""
    params      = []
    duration    = 5
    resource    = "robot"
    tool        = None
    PARK_JOINTS = [0, 90, 0, 0, 0, 0, 100]

    def pre(self):
        expr = ~parked()
        for t in self._ctx_items():
            expr = expr & capped(t)
        return expr

    def eff(self):
        return {"parked": (+parked(),)}

    def execute(self):
        self.ctx.recipes["robot"].park(joint=self.PARK_JOINTS)
        return "parked"


class OperatorPark(Park):
    """Operator-initiated park — fires on the Park button, outside the plan."""
    trigger = "park"


# The route — the order an item meets the actions (workspace.bt.protocol).
# RecoverPlace stands after the step it recovers.
ROUTE = [Start, Take, Place, RecoverPlace, Cap, Park]
