"""pipetting example — Start → [PickTip → Aspirate → Dispense → EjectTip] × N → Park.

Each transfer t:
  PickTip    fresh tip from tip_rack[A{t+1}]
  Aspirate   into the source tube (A1), draw, out
  Dispense   into the destination tube (A{t+2}), push out, out
  EjectTip   the used tip into the waste bin

Source is fixed (A1). Destinations walk A2, A3, A4, A5.

Each is its own action, so a pipettor that refuses (``return False``) or
goes down (``DeviceDown``: the run pauses) has only that step done again:
the tip that is on stays on, no second one is picked onto it
(project-guide §8). The tip comes out of the tube in a ``finally``, so
neither way leaves it there.
"""

from __future__ import annotations

from workspace.bt import Action, predicate


started     = predicate("started")
parked      = predicate("parked")
tip_on      = predicate("tip_on")        # this transfer's tip is on the pipettor
drawn       = predicate("drawn")         # the liquid is in the tip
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
    """Monotonic progress over the four steps of every transfer."""
    transfers = action._ctx_all_objects().get("transfer", [])
    total = (len(transfers) or 1) * 4
    ctx_state = getattr(action.ctx, "state", None) or {}
    facts = ctx_state.get("facts") or set()
    done = sum((f.name, t) in facts for t in transfers
               for f in (tip_on, drawn, dispensed, transferred)) + 1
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


class Aspirate(_Step):
    """Draw from the source tube, the rack's first slot."""
    duration = 7

    def pre(self, transfer):
        return tip_on(transfer) & ~drawn(transfer)

    def eff(self, transfer):
        return {"drawn": (+drawn(transfer),)}

    def execute(self, transfer):
        slot = self.slot(FALCON_RACK, 0)
        self.say(transfer, f"{VOL_UL} uL from {slot}")
        if not self.dip(slot, self.ctx.recipes["falcon_pipette"].aspirate):
            self.say(transfer, "the pipettor refused to aspirate", level="warning")
            return False
        return "drawn"


class Dispense(_Step):
    """Push out into the destination tube; they walk the rest of the rack."""
    duration = 7

    def pre(self, transfer):
        return drawn(transfer) & ~dispensed(transfer)

    def eff(self, transfer):
        return {"dispensed": (+dispensed(transfer),)}

    def execute(self, transfer):
        slot = self.slot(FALCON_RACK, transfer + 1)
        self.say(transfer, f"{VOL_UL} uL into {slot}")
        if not self.dip(slot, self.ctx.recipes["falcon_pipette"].dispense):
            self.say(transfer, "the pipettor refused to dispense", level="warning")
            return False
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
ROUTE = [Start, PickTip, Aspirate, Dispense, EjectTip, Park]
