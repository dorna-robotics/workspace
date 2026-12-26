# workspace/recovery.py
"""What happens after the robot stopped in the middle of a motion — an
err halt (it hit something) or an alarm.

THE RULE: the action waits on the line where the robot stopped. Clear
takes the robot out of the station, Resume finishes that same line, and
the rest of the action runs. The action never starts over, and nothing
moves before the operator presses a button.

The recipe layer only says WHAT stopped (``Stop``: the kind of motion,
the way out, the way on). The behaviour is this class, on the action:

    class PickTube(Action):
        recovery = FaultRecovery()        # the default, every action's

An action that needs another behaviour sets its own subclass — the
messages, the hand-move tolerance, or ``recover`` as a whole.

The kinds of motion:

    travel    between stations. Resume flies the rest of the same path.
              Clear is offered where the robot is still inside a station
              (the exit of the last one, the approach of the next).
    approach  into a station. Clear: back out along the path it came in
              on, then the approach again. Resume: on in, slowly.
    exit      out of a station. Clear and Resume: on out along its path.
    dive      a single move into a vessel. Clear: back up, then again.
    lift      a single move out. Clear and Resume: finish the lift.
    turn      on the spot (a spin at the scanner, a shake): no Clear,
              Resume finishes it.
    twist     a cap screw: held by the gripper AND the chuck, so there is
              no way out — no Clear, and the arm must not be moved.

The arm moved by hand during the pause: the robot plans a collision-free
way to the end of the motion that is OUTSIDE the station (never back
into a vessel); no free way -> it asks the operator to move it further.
"""
from __future__ import annotations

import threading

from workspace.runtime import ErrTrip, RobotFault

# recover()'s answers to the recipe
REST = "rest"      # finish the interrupted motion from where the robot stands
AGAIN = "again"    # the robot is outside: do the motion again from there
DONE = "done"      # the robot stands where the motion was to end


class NoPath(Exception):
    """No collision-free way from where the robot stands."""


class Stop:
    """One interrupted motion, as the recipe layer describes it.

    ``out``      waypoints that take the robot out from where it stopped,
                 in order; [] = it is not inside anything, None = there
                 is no way out (a twist).
    ``free``     the joints outside the station a robot moved by hand is
                 planned to; None = nothing to go to (the motion is
                 planned again from where the robot stands).
    ``cleared``  the answer once the robot is out: AGAIN or DONE.
    ``on``       waypoints that finish the motion, driven slowly; None =
                 the recipe finishes it itself (REST).
    ``drive(points)`` / ``plan_to(joints)`` move the robot; both raise
    RobotFault, plan_to raises NoPath."""

    def __init__(self, recipe, fault, kind, *, out=(), free=None, cleared=AGAIN, on=None,
                 drive=None, plan_to=None):
        self.recipe, self.fault, self.kind = recipe, fault, kind
        self.out = None if out is None else [list(p) for p in out]
        self.free = None if free is None else list(free)
        self.cleared = cleared
        # an exit's way out IS its way on: one list, a point reached is off both
        self.on = None if on is None else self.out if on is out else [list(p) for p in on]
        self.drive, self.plan_to = drive, plan_to
        self.where = getattr(getattr(recipe, "component", None), "name", None) or type(recipe).__name__

    def joints(self):
        return [float(v) for v in self.recipe.rt.joint()]


class FaultRecovery:
    """The platform's behaviour after a robot fault (module docstring)."""

    # The arm counts as moved by hand when a joint differs by more than
    # this from where it stopped, degrees / millimetres (an alarm cuts
    # the motors: the arm sags a little without anyone touching it).
    MOVED_TOL = 0.5

    def recover(self, stop: Stop) -> str:
        """Wait for the operator, move the robot as they decide ->
        REST / AGAIN / DONE. Park pressed instead: the step is finished
        as on Resume, then the run parks. Kill leaves by KillRequested.

        ``mode``, what the robot is in the middle of: stopped (in the
        motion), clearing (on its way out), clear (out), away (moved by
        hand, on its way back to ``free``), no_way (away, no path). A
        second fault keeps the mode: the next Resume goes on with it."""
        fault, mode = stop.fault, "stopped"
        while True:
            here = stop.joints()
            answer = self.ask(stop, fault, mode, clear=mode == "stopped" and bool(stop.out))
            moved = self.moved(stop, here, stop.joints())
            if stop.kind == "twist":
                if mode == "stopped" and not moved:
                    return REST
                mode = "twist_moved"
                continue
            try:
                if moved or mode in ("away", "no_way"):
                    if stop.free is None:
                        return AGAIN
                    mode = "away"
                    stop.plan_to(stop.free)
                    return stop.cleared
                if mode == "clear":
                    return stop.cleared
                if answer == "clear" or mode == "clearing":
                    mode = "clearing"
                    while stop.out:
                        stop.drive(stop.out[0])
                        stop.out.pop(0)
                    mode = "clear"
                    continue
                if stop.on is None:
                    return REST
                while stop.on:
                    stop.drive(stop.on[0])
                    p = stop.on.pop(0)
                    if stop.kind == "approach":
                        stop.out.insert(0, p)       # further in: one more point on the way back
                return DONE
            except RobotFault as again:
                fault = again
            except NoPath:
                mode = "no_way"

    def no_way(self, stop: Stop) -> None:
        """The way on from where the robot stands could not be planned
        (a travel planned again): ask the operator to move it further
        into the open; the recipe then plans again."""
        self.ask(stop, stop.fault, "no_way", clear=False)

    def moved(self, stop, before, after) -> bool:
        """Did someone move the arm during the pause? A twist does not
        look at the wrist: the cap's own torque springs it back."""
        skip = (5,) if stop.kind == "twist" else ()
        return any(abs(a - b) > self.MOVED_TOL
                   for k, (a, b) in enumerate(zip(before, after)) if k not in skip)

    # ── what the operator reads ──────────────────────────────────────
    INSIDE = {
        "travel": "Clear takes the robot out of the station first.",
        "approach": "Clear backs the robot out along the path it came in on; the approach then runs again.",
        "exit": "Clear takes the robot on out of the station.",
        "dive": "Clear lifts the robot back out; the dip then runs again.",
        "lift": "Clear takes the robot on out.",
    }
    REST_TEXT = {
        "travel": "Resume: the robot flies the rest of its path.",
        "approach": "Resume: the robot goes on in, slowly.",
        "exit": "Resume: the robot goes on out and the step carries on.",
        "dive": "Resume: the robot goes on down.",
        "lift": "Resume: the robot goes on out and the step carries on.",
        "turn": "Resume: the robot finishes the turn.",
        "twist": "Resume: the robot finishes the twist.",
    }

    OUT_TEXT = {
        "travel": "the robot travels on",
        "approach": "the approach runs again",
        "exit": "the step carries on",
        "dive": "the dip runs again",
        "lift": "the step carries on",
    }

    def ask(self, stop, fault, mode, clear) -> str:
        """The card and the pause -> "resume" | "clear"."""
        title, lines = self.card(stop, fault, mode, clear)
        text = "\n".join(f"{n}. {line}" for n, line in enumerate(lines, 1))
        return stop.recipe.rt.ask_operator(title, text, clear=clear)

    def card(self, stop, fault, mode, clear):
        """(title, numbered lines) for one question."""
        where = f"{stop.where}, {stop.kind}"
        if mode == "clear":
            return (f"The robot is out — {where}",
                    ["Check the station and the item.",
                     f"Press Resume: {self.OUT_TEXT[stop.kind]}."])
        if mode == "no_way":
            return (f"No free way from here — {where}",
                    ["The robot found no free path from where it stands.",
                     "Hold the arm, press Disable Motors (Operator Controls) and move it further up into the open.",
                     "Press Resume."])
        if mode == "twist_moved":
            return (f"The arm was moved during a twist — {where}",
                    ["This step cannot be finished: the cap is part-way on its thread.",
                     "Take the tube and the cap out by hand.",
                     "Press Kill, then Launch to run again."])
        if isinstance(fault, ErrTrip):
            title, lines = f"The robot hit something — {where}", ["Clear what it hit."]
        else:
            title = f"Robot alarm (code {fault.code}) — {where}"
            lines = ["Look at the robot and fix the cause.",
                     "Press Disable Alarm (Operator Controls)."]
        if clear:
            lines.append(self.INSIDE[stop.kind])
        if stop.kind == "twist":
            lines.append("Do not move the arm: the gripper and the chuck both hold the cap.")
        lines.append({"clearing": "Resume: the robot carries on moving out.",
                      "away": "Resume: the robot goes on by a free path."}.get(mode, self.REST_TEXT[stop.kind]))
        return title, lines


DEFAULT = FaultRecovery()


def current() -> FaultRecovery:
    """The recovery of the action running on this thread; the default
    outside an action (a tool swap, a script, a notebook)."""
    leaf = getattr(threading.current_thread(), "_bt_leaf", None)
    return getattr(leaf, "recovery", None) or DEFAULT
