"""pipetting example — Start → [PickTip → Transfer → EjectTip] × N → Park.

Each transfer t:
  PickTip    fresh tip from tip_rack[A{t+1}]
  Transfer   into the source tube (A1), draw, out; into the destination
             tube (A{t+2}), push out, out
  EjectTip   the used tip into the waste bin

Source is fixed (A1). Destinations walk A2, A3, A4, A5.

A pipettor that refuses (``RecipeError``) or goes down (``DeviceDown``)
pauses the run; after Resume only that step is done again (device-guide
§5):

  - The tip is its own step: the one that is on stays on, no second one
    is picked onto it.
  - Draw and dispense are ONE step. Recover homes the plunger, so the
    tip is empty afterwards: a dispense tried again alone would push out
    nothing and call it done.
  - The tip comes out of the tube in a ``finally``, whatever happened.
"""

from __future__ import annotations

from workspace.bt import Action, predicate
from workspace.devices import DeviceDown
from workspace.recipes.recipe import RecipeError


started     = predicate("started")
parked      = predicate("parked")
tip_on      = predicate("tip_on")        # this transfer's tip is on the pipettor
dispensed   = predicate("dispensed")     # the liquid is in its tube
transferred = predicate("transferred")   # and the used tip in the waste

# One pipettor, one tip: taken by PickTip, given back by EjectTip.
tip_free    = predicate("tip_free", capacity=True)


# Component names — actions look up slot lists on these at runtime
# instead of hardcoding anchor lists. Each rack class populates
# ``slot["body"]`` with its row × col grid in iteration order.
FALCON_RACK    = "rack_falcon"
TIP_RACK       = "rack_tip"

VOL_UL = 400   # microliters


def setup(**kwargs):
    transfer_count = int(kwargs.get("transfer_count", 1))
    transfers = list(range(transfer_count))

    facts: set = set()

    def item_done(state, t):
        return (transferred.name, t) in state

    def goal(state):
        return (
            (started.name,) in state
            and (parked.name,) in state
        )


    return {
        "initial_facts": frozenset(facts),
        "goal":          goal,
        "item_done":     item_done,
        "objects":       {"transfer": transfers},
    }


def _progress_pct(action) -> int:
    """Monotonic progress over the three steps of every transfer."""
    transfers = action._ctx_all_objects().get("transfer", [])
    total = (len(transfers) or 1) * 3
    ctx_state = getattr(action.ctx, "state", None) or {}
    facts = ctx_state.get("facts") or set()
    done = sum((f.name, t) in facts for t in transfers
               for f in (tip_on, dispensed, transferred)) + 1
    return int(done / total * 100)


class Start(Action):
    params   = []
    duration = 5
    resource = "robot"
    START_JOINTS = [0, 45, -90, 0, -45, 0, 100]

    def pre(self):
        return ~started()

    def eff(self):
        return {"started": (+started(), +tip_free())}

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


class _Step(Action):
    """One step of a transfer, with the pipettor in hand."""
    params   = ["transfer"]
    resource = "robot"
    tool     = "gripper"
    IMMERSE_MM = 20     # below the tube top
    RETRACT_MM = 50     # back out

    def slot(self, rack, i):
        """Slot ``i`` of a rack, read from its component."""
        return self.ctx.workspace.components[rack].slot["body"][i]

    def dip(self, anchor, pump_call):
        """Into the tube, the pump call, and out again whatever it did."""
        site = self.ctx.recipes["falcon_pipette"]
        site.above(anchor=anchor)
        site.immerse(dist=self.IMMERSE_MM, anchor=anchor)
        try:
            return pump_call(vol=VOL_UL)
        finally:                       # also when the pipettor goes down
            site.retract(dist=self.RETRACT_MM, anchor=anchor)

    def say(self, transfer, text, level="info"):
        self.ctx.runtime.step(f"transfer {transfer + 1}: {text}", level=level)
        self.ctx.runtime.step(_progress_pct(self), level="progress")


class PickTip(_Step):
    """A fresh tip onto the pipettor: the next free slot of the tip rack."""
    duration = 6

    def pre(self, transfer):
        return started() & tip_free() & ~tip_on(transfer)

    def eff(self, transfer):
        return {"tip_on": (+tip_on(transfer), -tip_free())}

    def execute(self, transfer):
        slot = self.slot(TIP_RACK, transfer)
        self.say(transfer, f"tip {slot}")
        self.ctx.recipes["tip_rack"].pick_tip(slot)
        return "tip_on"


class Transfer(_Step):
    """Draw from the source tube, push out into the destination tube. One
    step: a tip that lost its pipettor in between is empty after Recover."""
    duration = 14

    def pre(self, transfer):
        return tip_on(transfer) & ~dispensed(transfer)

    def eff(self, transfer):
        return {"dispensed": (+dispensed(transfer),)}

    def execute(self, transfer):
        site = self.ctx.recipes["falcon_pipette"]
        src = self.slot(FALCON_RACK, 0)                 # the rack's first slot
        dst = self.slot(FALCON_RACK, transfer + 1)      # they walk the rest
        self.say(transfer, f"{VOL_UL} uL, {src} -> {dst}")
        if not self.dip(src, site.aspirate):
            raise RecipeError("the pipettor refused to aspirate")
        try:
            ok = self.dip(dst, site.dispense)
        except DeviceDown:
            self.say(transfer, f"check {dst}: it may hold part of its dose. Recover empties the tip where "
                               "the arm stands, hold a cup under it. Resume gives a whole new dose", level="warning")
            raise
        if not ok:
            raise RecipeError("the pipettor refused to dispense and its tip is still full. Hold a cup under "
                              "the tip and press Home Pump on its card: Resume draws a whole new dose")
        return "dispensed"


class EjectTip(_Step):
    """The used tip into the waste bin."""
    duration = 5

    def pre(self, transfer):
        return dispensed(transfer) & ~transferred(transfer)

    def eff(self, transfer):
        return {"transferred": (+transferred(transfer), +tip_free())}

    def execute(self, transfer):
        self.say(transfer, "tip into the waste")
        self.ctx.recipes["waste_bin"].eject_tip()
        return "transferred"


class Park(Action):
    """Final park — planned by PDDL after every transfer is done.

    Subclass and set ``trigger = "park"`` to reuse the same motion
    as an operator-initiated cleanup (see ``OperatorPark``).
    """
    params      = []
    duration    = 5
    resource    = "robot"
    tool        = None
    PARK_JOINTS = [0, 90, 0, 0, 0, 0, 100]

    def pre(self):
        transfers = self._ctx_items()
        if not transfers:
            return ~parked()
        expr = ~parked()
        for t in transfers:
            expr = expr & transferred(t)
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
ROUTE = [Start, PickTip, Transfer, EjectTip, Park]
