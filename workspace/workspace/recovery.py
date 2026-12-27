# workspace/recovery.py
"""What happens after the robot stopped in the middle of a motion — an
err halt (it hit something), an alarm, or a watcher's halt
(workspace.bt.watcher).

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

AN ACTION THAT ENDS ON A STOP (``Action.on_stop``): the project decides
what comes next, in an action class of its own.

    class PlaceTube(Action):
        on_stop = "place_failed"            # a branch of eff()

Nobody is asked and nothing moves: the action ends where the robot
stands, with that branch. The next step the run takes is the ROUTE's step
whose ``pre`` asks for a fact that branch asserted — before any other
step — with ``self.stop`` (Stop) to read and ``self.stop.go_out()`` to
leave the station. A stop inside THAT step is the platform's Resume /
Clear, so a recovery never recovers itself. A watcher's halt does not end
an action: the step did not fail.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

from workspace.runtime import ErrTrip, RobotFault, WatcherHalt

# recover()'s answers to the recipe
REST = "rest"      # finish the interrupted motion from where the robot stands
AGAIN = "again"    # the robot is outside: do the motion again from there
DONE = "done"      # the robot stands where the motion was to end


def stopped_at(rt) -> list:
    """The joints where the robot stopped. Not rt.joint(), which waits
    while the run is paused: after a watcher's halt it already is, and the
    operator needs the question before they can answer it."""
    return [float(v) for v in rt.robot_api.robot_api.joint()]


class NoPath(Exception):
    """No collision-free way from where the robot stands."""


class ActionStopped(BaseException):
    """The robot stopped in an action that ends on it (``on_stop``):
    unwinds execute() to the leaf. BaseException, like RobotFault: a
    recipe's or a project's ``except Exception`` must not swallow it."""

    def __init__(self, stop):
        self.stop = stop
        super().__init__(stop)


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
    RobotFault, plan_to raises NoPath.

    What a project's recovery class reads (``self.stop``):

    ``kind``, ``where``  the motion and the station
    ``hit``              True: it hit something; False: an alarm
    ``title``, ``steps`` what happened and what the operator must fix
                         first — for the class's own question (rt.ask)
    ``holding``          an item was in the tool, as the model has it
    ``tool_on``          the tool's last output: 1 on (closed), 0 off,
                         None unknown
    ``action``, ``item`` the action that stopped, and its item
    ``facts``            the facts its ``on_stop`` branch asserted"""

    def __init__(self, recipe, fault, kind, *, out=(), free=None, cleared=AGAIN, on=None,
                 drive=None, plan_to=None, rt=None):
        self.recipe, self.fault, self.kind = recipe, fault, kind
        self.rt = rt or recipe.rt
        self.leaf = owner()             # whose motion it was
        self.action = self.item = None
        self.facts = ()
        self.out = None if out is None else [list(p) for p in out]
        self.free = None if free is None else list(free)
        self.cleared = cleared
        # an exit's way out IS its way on: one list, a point reached is off both
        self.on = None if on is None else self.out if on is out else [list(p) for p in on]
        self.drive, self.plan_to = drive, plan_to
        self.where = (fault.cmd if recipe is None else
                      getattr(getattr(recipe, "component", None), "name", None) or type(recipe).__name__)
        core = self.rt.robot_api
        tool = core.current_tool()
        self.holding = core.tool_holds_load()
        self.tool_on = tool.output_state() if hasattr(tool, "output_state") else None
        self.at = None                  # where the robot was left (_end, go_out)

    def joints(self):
        return stopped_at(self.rt)

    @property
    def hit(self) -> bool:
        return isinstance(self.fault, ErrTrip)

    @property
    def title(self) -> str:
        if isinstance(self.fault, WatcherHalt):
            return self.fault.title
        what = "The robot hit something" if self.hit else f"Robot alarm (code {self.fault.code})"
        return f"{what} — {self.where}, {self.kind}"

    @property
    def steps(self) -> list:
        """What the operator does before the robot can move again."""
        if isinstance(self.fault, WatcherHalt):
            return [self.fault.text]
        return ["Clear what it hit."] if self.hit else \
            ["Look at the robot and fix the cause.", "Press Disable Alarm (Operator Controls)."]

    def go_out(self, released: bool = False) -> None:
        """Take the robot out of the station — Clear's motion, for a
        project's recovery class. Returns with the robot outside; a stop
        on the way asks the operator, Resume carries on out. Moved by
        hand since the stop: a collision-free way to the point outside.

        ``released``: a twist has no way out while the tool and the chuck
        both hold the cap. Let go with one of them first, then pass True:
        straight up by the recipe's padding."""
        if self.out is None:
            if self.kind != "twist":
                raise RuntimeError(f"{self.where}: a direct robot command has no way out the platform "
                                   "knows — move the robot out in the action")
            if not released:
                raise RuntimeError(f"{self.where}: the robot stopped in a twist, the tool and the chuck both hold "
                                   "the cap — let go with one of them, then go_out(released=True)")
            self.out = [self.recipe._straight_up()]
            self.free = self.out[-1]
        DEFAULT.go_out(self)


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

    def go_out(self, stop: Stop) -> None:
        """``Stop.go_out``: as Clear in ``recover``, asking only when it
        cannot go on (another stop, no free way)."""
        here, away, fault = stop.at, False, stop.fault
        while True:
            away = away or self.moved(stop, here, stop.joints())
            try:
                if away:
                    if stop.free is not None:
                        stop.plan_to(stop.free)
                else:
                    while stop.out:
                        stop.drive(stop.out[0])
                        stop.out.pop(0)
                stop.at = stop.joints()
                return
            except RobotFault as again:
                fault, mode = again, "away" if away else "clearing"
            except NoPath:
                mode = "no_way"
            here = stop.joints()
            self.ask(stop, fault, mode, clear=False)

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
        return stop.recipe.rt.ask_operator(title, text, clear=clear, img=getattr(fault, "img", None))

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
        stop.fault = fault
        title, lines = stop.title, stop.steps
        if clear:
            lines.append(self.INSIDE[stop.kind])
        if stop.kind == "twist":
            lines.append("Do not move the arm: the gripper and the chuck both hold the cap.")
        lines.append({"clearing": "Resume: the robot carries on moving out.",
                      "away": "Resume: the robot goes on by a free path."}.get(mode, self.REST_TEXT[stop.kind]))
        return title, lines


DEFAULT = FaultRecovery()


# ── whose motion it is ───────────────────────────────────────────────
# The action running on this thread — but a held exit (continuous motion)
# runs inside the NEXT action, and stays the motion of the one that held
# it: its tail carries the leaf (core.tail_deposit).

def owner():
    """The leaf the robot moves for on this thread; None outside an
    action (a script, a notebook)."""
    t = threading.current_thread()
    return getattr(t, "_stop_owner", None) or getattr(t, "_bt_leaf", None)


@contextmanager
def owned_by(leaf):
    """The motions inside are ``leaf``'s (a held exit that runs now)."""
    t = threading.current_thread()
    prev = getattr(t, "_stop_owner", None)
    t._stop_owner = leaf
    try:
        yield
    finally:
        t._stop_owner = prev


def of(leaf) -> FaultRecovery:
    """The leaf's recovery; the default outside an action and for a tool
    swap."""
    return getattr(leaf, "recovery", None) or DEFAULT


def current() -> FaultRecovery:
    """The recovery of the action the robot moves for."""
    return of(owner())


def ends(leaf) -> bool:
    """Does a stop end this leaf's action now (``Action.on_stop``)?"""
    return getattr(leaf, "stop_ends", False)


def recover(stop: Stop) -> str:
    """What every recipe calls when a motion stopped -> REST / AGAIN /
    DONE, or the action ends here (ActionStopped)."""
    if ends(stop.leaf) and not isinstance(stop.fault, WatcherHalt):
        _end(stop)
    return of(stop.leaf).recover(stop)


def command_stopped(rt, fault) -> None:
    """A direct robot command (a project's own rt.lmove, an output) came
    back negative: ends the action when a stop does; returns otherwise."""
    if ends(owner()) and not isinstance(fault, WatcherHalt):
        _end(Stop(None, fault, "command", out=None, rt=rt))


def _end(stop: Stop) -> None:
    if stop.recipe is not None:
        stop.recipe._land()             # the outputs of an exit it carried
        stop.at = stop.joints()
    raise ActionStopped(stop)
