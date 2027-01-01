import time as _time

from copy import deepcopy
from mergedeep import merge
from workspace.recipes.recipe import Recipe
from workspace import recovery, simclock
from workspace.runtime import RobotFault
from workspace.components.barcode_reader.ds457_driver import ALL_SYMBOLOGIES


"""Barcode-reader recipe — present the held item to the scanner, then read.

Same shape as ``Inspector`` (workspace/recipes/inspector.py): a thin
``Recipe`` over a fixed bench station the robot presents a tube to. The
robot motion (``present()``) always runs; only the device read
(``scan()`` / ``code()``) returns canned values in simulation, so workflow
timing is identical with or without hardware.

The component is the ``BarcodeReaderZebraVertical144mm`` device component;
the read is sim-agnostic (the station hides sim vs real). Wire it as
``rcp["barcode_reader"]`` in recipes.j2.
"""


class BarcodeReader(Recipe):
    DEFAULTS = dict(
        base_distance=200,
        # ref joint
        target_anchor="place",
    )

    def __init__(self, workspace, core, component, **kwargs):
        # prm
        prm = deepcopy(Recipe.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, kwargs)

        super().__init__(
            workspace=workspace,
            core=core,
            component=component,
            **prm,
        )

    def present(self, approach=True, padding=50, soft_approach=False, load_anchor="center", **kwargs):
        """Position the held item in front of the scanner's window
        ("place" anchor). Robot motion runs whether or not we're in
        simulation — only ``detect()`` / ``code()`` returns canned values
        when the reader is offline."""
        self._wire_verb("present")
        return self.place(
            anchor="place",
            solid_name="body",
            approach=approach,
            exit=False,
            attachment=False,
            trigger_io=False,
            padding=padding,
            gap=2,
            soft_approach=soft_approach,
            load_anchor=load_anchor,
            gravity_offset=0,
            **kwargs,
        )

    def detect(self, allowed=ALL_SYMBOLOGIES, timeout: float = 10.0, sim_return=None):
        """Trigger one on-demand detect via the component's device link —
        returns a ``Scan`` (status + data + symbology); a scanner that is
        down raises ``DeviceDown``. The scanner stays quiet until this is
        called. ``allowed`` restricts which symbologies count (default:
        all). ``sim_return`` (device-guide §17): pass a ``Scan`` to inject
        the sim reading; omit it to use the component's canned default."""
        kw = {} if sim_return is None else {"sim_return": sim_return}
        return self.component.detect(allowed=allowed, timeout=timeout, **kw)

    def code(self, allowed=ALL_SYMBOLOGIES, timeout: float = 10.0, sim_return=None):
        """Convenience: trigger a detect and return just the decoded
        barcode string (None: no code read). ``allowed`` restricts symbologies.
        ``sim_return`` (device-guide §17): pass a ``str`` to inject the sim
        barcode; omit it to use the component's canned default."""
        kw = {} if sim_return is None else {"sim_return": sim_return}
        return self.component.code(allowed=allowed, timeout=timeout, **kw)

    def rotate(self, rotation=90, **kwargs):
        """Rotate j5 — used to flip the presentation angle."""
        return super().rotate(rotation=rotation, joint="j5", **kwargs)

    def code_rotate(self, angles=4, rotation=90, allowed=ALL_SYMBOLOGIES,
                    timeout: float = 2.5, sim_return=None,
                    continuous=True, sweep=360,
                    sweep_vaj=[90, 500, 3000], trigger_timeout: float = 0.6,
                    stop_j5=[]):
        """Rotate-until-read. Call it with the item already presented
        (``present()``); returns the decoded string, or ``None`` when
        nothing read — the caller decides how loud that is.

        ``continuous=True`` (default, needs the infinite wrist): ONE
        non-blocking j5 turn of ``sweep`` degrees (``timeout=0`` — the
        command returns while the robot is still moving) while the
        scanner live-triggers in short ``trigger_timeout`` windows; the
        FIRST read halts the robot on the spot. Typically sub-second on
        hardware instead of stop-and-shoot. ``sweep_vaj`` paces the
        turn (default 90 deg/s: ~8 trigger windows per revolution).
        In simulation the turn runs to completion first (the sim
        executes motions serially), then the canned code returns —
        same call sequence, deterministic timing.

        ``continuous=False`` — or a limited wrist, automatically:
        stepped mode — up to ``angles`` presentations, ``rotation``
        degrees between misses, one ``timeout`` read each.

        ``stop_j5`` — where j5 rests after the read, read or not, in
        every mode. ``[]`` (default): where the read stopped it. A list
        of angles, e.g. ``[-90, 90]``: j5 turns the SHORTER way to the
        nearest of them (on the infinite wrist compared mod 360, so the
        travel is at most 180°; the counter's full turns ride along
        untouched), at ``sweep_vaj``; on a tie the first listed wins.
        So the wrist always leaves the reader in a known state."""
        code = self._code_rotate(angles, rotation, allowed, timeout, sim_return,
                                 continuous, sweep, sweep_vaj, trigger_timeout)
        self._j5_to_nearest(stop_j5, sweep_vaj)
        return code

    def _j5_to_nearest(self, stops, vaj):
        """Turn j5 the shorter way to the nearest of ``stops`` (see
        ``code_rotate`` ``stop_j5``). No stops: nothing moves."""
        if not stops:
            return
        j5 = float(self._cur_joints()[5])   # where it was sent, not the encoder reading
        infinite = getattr(self.core, "j5_infinite", False)

        def travel(t):
            d = float(t) - j5
            return ((d + 180.0) % 360.0) - 180.0 if infinite else d

        d = min((travel(t) for t in stops), key=abs)    # min keeps the first on a tie
        if abs(d) > 1e-6:
            self.rotate(d, vaj=vaj)

    def _code_rotate(self, angles, rotation, allowed, timeout, sim_return,
                     continuous, sweep, sweep_vaj, trigger_timeout):
        if continuous and getattr(self.core, "j5_infinite", False):
            rt = self.rt
            rt.checkpoint()
            if getattr(self.core, "_simulation_mode", False):
                # Sim: full blocking turn, then the canned read — the
                # halt below finds nothing moving.
                self.rotate(sweep, vaj=sweep_vaj)
                code = self.code(allowed=allowed, timeout=timeout,
                                 sim_return=sim_return)
                rt.halt()
                return code
            while True:
                start = [float(v) for v in self._cur_joints()]   # where it was sent, not the encoder reading
                tgt = start[:]
                tgt[5] += float(sweep)
                try:
                    with rt.raising(), rt.one_command():
                        return self._sweep_read(tgt, sweep, sweep_vaj, allowed, trigger_timeout, sim_return)
                except RobotFault as fault:
                    # the wrist turns on the spot: after Resume a whole
                    # new sweep (a part of one could miss the code)
                    recovery.recover(self._stop(
                        fault, "turn", motion="jmove", free=start, cleared=recovery.AGAIN))
        for attempt in range(max(1, int(angles))):
            if attempt:
                self.rotate(rotation)
            code = self.code(allowed=allowed, timeout=timeout,
                             sim_return=sim_return)
            if code:
                return code
        return None

    def _sweep_read(self, tgt, sweep, sweep_vaj, allowed, trigger_timeout, sim_return):
        """One non-blocking turn to ``tgt`` with the scanner triggering:
        the code, or None. The move returns before it ends, so a fault on
        the way has no reply of its own: the controller's alarm is asked
        for after the turn, and raises like any motion's (RobotFault)."""
        rt = self.rt
        # Launch the turn and return immediately (dorna2 play
        # timeout=0); the read loop below owns the clock.
        halts = rt._halts
        rt.jmove(joint=tgt, vel=sweep_vaj[0], accel=sweep_vaj[1],
                 jerk=sweep_vaj[2], timeout=0)
        deadline = simclock.now() + abs(sweep) / max(sweep_vaj[0], 1) + 3.0
        code = None
        try:
            while simclock.now() < deadline and rt._halts == halts:
                code = self.code(allowed=allowed,
                                 timeout=trigger_timeout,
                                 sim_return=sim_return)
                if code:
                    break
        finally:
            # Stop where we are (first read), or acknowledge the
            # already-finished turn — either way the queue is clean
            # and the next verb starts from live joints.
            self.core.robot_api.halt()
            rt.delay(0.1)
        if rt._halts != halts and not code:        # a watcher halted the turn
            raise rt._fault(-600, "jmove", True)
        alarm = self.core.robot_api.get_alarm()
        if not isinstance(alarm, bool) and isinstance(alarm, (int, float)) and alarm:
            rt.call(lambda: -abs(int(alarm)), checkpoint=False)    # as the turn's own reply
        return code
