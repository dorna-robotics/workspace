"""The Calibration page's runner — subprocess tool, like rail.py.

Run BY the GUI server (never imported into it), one process per run:

    python3 run.py <path/to/main.py>

It builds the project's bench as ``main.py`` builds it (``Bench``): the
robot real or simulated as the scene says (the page's robot switch), and
takes the page's steps one at a time — the same sequence a project's
calibration notebook runs, for any project, from its calibration plan
(gui/calibration/plan.py):

    {"op": "open", "clear": [component, ...]}   bench up; the selected
                                                stations' contents out of the model
    {"op": "home"}                              the rail homed (skipped if it is)
    {"op": "mount", "probe": type}              a probe mounted BY HAND: whatever
                                                tool the model had on the changer
                                                comes off, the probe goes on
    {"op": "unmount"}                           the probe off the robot (model)
    {"op": "point", "h": handle, "clb": anchor, "mode": "simple"|"precise"}
                                                ProbeCalibration on that point,
                                                then lifted clear of the station
    {"op": "lift", "h": handle, "clb": anchor}  lifted clear again
    {"op": "jog", "axis": x|y|z|j0|j6, "dir": 1|-1} one step: JOG_MM of the tool
                                                in a straight line along the robot's
                                                x / y / z (orientation kept), JOG_DEG
                                                of the base (j0), or JOG_MM of the
                                                rail (j6) — to reach screws
    {"op": "rail", "dir": 1|-1}                 the rail moving while the page holds
                                                its button: to the rail's end unless
                                                halted; "rail_keep" every RAIL_KEEP_S
                                                or the runner halts it
These answer at once, beside a step that runs (the step then fails, for the
page's Retry):
    {"op": "halt"}                              the robot stopped where it is
    {"op": "motor", "on": 0|1}                  the motors off (halting first) or on
    {"op": "rail_keep"}                         the rail's button still held

Every request may carry an "id": its answer carries it back.

Each request gets one JSON line on stdout: {"ok": true, ...} or
{"ok": false, "error"}. Everything the platform prints goes to stderr —
the page's log — and so does a status line every STATUS_S:

    @@S {"joints": [...], "probe_in": 0|1|null, "tool": name|null, "sim": bool}

A simulated run probes the simulated robot and saves nothing: its
calibration file is a scratch copy. A real run saves each point into the
project's core/calibrate.json as it is measured.
"""
import importlib
import json
import os
import pkgutil
import shutil
import sys
import tempfile
import threading
import time
import traceback

VIEW_PORT = 5996        # the bench's Display has nowhere to stream here; any free port
STATUS_S = 0.25
TOUCH_S = 0.005              # the probe touch watcher's look at the inputs
LIFT_MM = 150.0
# A tall station worked with a long probe can put the full lift out of reach:
# then the highest of these that the arm reaches (the next move is planned).
LIFT_FALLBACK_MM = (100.0, 60.0, 30.0, 20.0)
JOG_MM = 10.0                # one jog step from the page (x / y / z / rail)
JOG_DEG = 5.0                # one jog step of the base (j0)
RAIL_VEL = 50.0              # mm/s: the rail held from the page
RAIL_KEEP_S = 0.6            # no word from the held button for this long: the rail halts
HALT_EVERY_S = 0.02          # a halt is repeated this often until the step it stopped has ended
# A tool rack's jig is in its tool seat: up off the jig, then out of the rack's open front.
RACK_LIFT = [[0, 0, 20], [0.0, 130.0, 40]]
# A tool rack is probed at this many probe angles (veracyte's calibration notebook).
RACK_YAWS = 4


class Runner:
    def __init__(self, project_dir):
        self.project_dir = project_dir
        self.bench = None
        self.scratch = None
        self.busy = None            # the step running now (its op), or None
        self.halting = False        # halted: every motion of the running step is stopped
        self.rail_keep = 0.0        # the held rail button's last word
        self.step_halted = False    # the running step was halted: it fails, whatever it says
        self.step_no = 0            # the steps so far: a halt holds only the one it stopped

    # ── stop, motors ─────────────────────────────────────────────────
    def halt(self, why="halted from the page"):
        """The robot stopped where it is. While the step that was moving
        still runs (it may try another way: a lift's lower fallback), its
        every new motion is halted too, until it has ended."""
        api = self.core.robot_api
        self.halting = True
        if self.busy is not None:
            self.step_halted = True
        api.halt()
        print(why)
        if self.busy is None:
            self.halting = False
            return {}

        step = self.step_no

        def hold():
            while self.busy is not None and self.step_no == step:
                try:
                    api.halt()
                except Exception:       # noqa: BLE001 — keep halting
                    pass
                time.sleep(HALT_EVERY_S)
            if self.step_no == step:
                self.halting = False
        threading.Thread(target=hold, daemon=True).start()
        return {}

    def motor(self, on):
        api = self.core.robot_api
        if on:
            if self.busy is not None:
                raise RuntimeError("a step is running: halt it first")
            rc = api.motor(1)
            if isinstance(rc, (int, float)) and not isinstance(rc, bool) and rc < 0:
                raise RuntimeError(f"the motors didn't come on (code {int(rc)}): clear the robot's alarm")
            time.sleep(0.5)             # the drives settle
            print("motors on")
        else:
            if self.busy is not None:
                self.halt("halted: motors off")
            api.motor(0)
            print("motors off: the arm can be moved by hand")
        self.core.update_pose()
        return {"motor": 1 if on else 0}

    def rail(self, direction):
        """The rail moving while the page holds its button: toward its end,
        stopped by a halt (the button let go) or by the watchdog when the
        page stops saying it's held."""
        core = self.core
        if direction not in (1, -1):
            raise ValueError("rail: dir 1 or -1")
        if not getattr(core, "has_rail", False):
            raise RuntimeError("this robot has no rail")
        core.update_pose()
        live = [float(v) for v in core._live_joints()]
        if len(live) < 7:
            raise RuntimeError("this robot has no rail (j6)")
        end = float(core.rail_max if direction > 0 else core.rail_min)
        if (end - live[6]) * direction <= 0.5:
            raise RuntimeError("the rail is at its end")
        J = list(live)
        J[6] = end
        self.rail_keep = time.time()

        def watch():
            while self.busy == "rail" and not self.halting:
                if time.time() - self.rail_keep > RAIL_KEEP_S:
                    self.halt("the rail halted: the page stopped holding its button")
                    return
                time.sleep(0.05)
        threading.Thread(target=watch, daemon=True).start()
        try:
            stat = self.rt.jmove(joint=J, vel=RAIL_VEL, accel=300, jerk=1000)
        except Exception:
            if not self.halting:
                raise
            stat = 0
        if isinstance(stat, (int, float)) and stat < 0 and not self.halting:
            raise RuntimeError(f"the rail stopped (code {int(stat)})")
        core.update_pose()
        print(f"rail at {float(core._live_joints()[6]):.1f} mm")
        return {}

    # ── the bench ────────────────────────────────────────────────────
    def open(self, clear=()):
        sys.path.insert(0, self.project_dir)
        comp_dir = os.path.join(self.project_dir, "components")
        if os.path.isdir(comp_dir):                  # the project's own parts, as main.py
            for m in pkgutil.walk_packages([comp_dir], prefix="components."):
                importlib.import_module(m.name)
        from workspace.bt import Bench
        self.bench = Bench(self.project_dir, port=VIEW_PORT)
        core = self.core
        if self.sim:
            # Nothing a simulated run measures is kept: its points go to a copy.
            cal = core.calibration
            fd, tmp = tempfile.mkstemp(prefix="calibration_sim_", suffix=".json")
            os.close(fd)
            if cal.file_path.is_file():
                shutil.copyfile(cal.file_path, tmp)
            self.scratch = tmp
            from pathlib import Path
            cal.file_path = Path(tmp)
        else:
            self.rt.motor(1)
            threading.Thread(target=self._watch_touches, daemon=True).start()
        # Never a station itself: a part some recipe calibrates against keeps
        # its place in the model (its clb anchors are what the probe goes to).
        stations = {getattr(getattr(r, "component", None), "name", None) for r in self.rcp.values()}
        gone, kept = [], []
        for name in clear:
            if name in stations:
                kept.append(name)
                continue
            gone += self.remove_tree(name)
        if kept:
            print(f"kept in the model (a calibrated station, taken off by hand only): {', '.join(kept)}")
        print(f"calibration bench up: {'SIMULATION' if self.sim else 'THE REAL SYSTEM'}; "
              f"taken off the model: {', '.join(gone) or 'nothing'}")
        return {"sim": self.sim, "tool": self.tool_name(), "removed": gone}

    touches = 0                     # probe touches seen since the bench came up (real robot)

    def _watch_touches(self):
        """Count every probe touch on the real robot. A touch is a blip (the
        arm stops and backs off at once), shorter than the status line's
        STATUS_S, so the page's lamp missed some when it only saw the input
        at each status line. This reads the controller's last reported
        inputs (a local copy, no request) every TOUCH_S and counts each
        change to the trigger value; the status line carries the count."""
        last = None
        while self.bench is not None:
            time.sleep(TOUCH_S)
            try:
                tool = self.core.current_tool()
                idx = getattr(tool, "probe_input_index", None) if tool is not None else None
                if idx is None:
                    last = None
                    continue
                hit = self.core.dorna.val(f"in{int(idx)}") == getattr(tool, "probe_trigger_value", 1)
            except Exception:
                continue
            if hit and last is False:
                self.touches += 1
            last = hit

    @property
    def core(self):
        return self.bench.core

    @property
    def rt(self):
        return self.bench.rt

    @property
    def rcp(self):
        return self.bench.rcp

    @property
    def ws(self):
        return self.bench.workspace

    @property
    def sim(self):
        return bool(getattr(self.core, "_simulation_mode", True))

    def tool_name(self):
        t = self.core.current_tool()
        return getattr(t, "type", None) if t is not None else None

    # ── the model: what stands on what ───────────────────────────────
    def kids(self, name):
        """The components standing on ``name`` (one level)."""
        out = []
        for solid in (getattr(self.ws.components.get(name), "assembly", None) or {}).values():
            for ks in (getattr(solid, "children", None) or {}).values():
                out += [k["child_solid"].component for k in ks if k.get("child_solid") is not None]
        return [k for k in dict.fromkeys(out) if k != name]

    def remove_tree(self, name):
        """``name`` and everything on it, out of the model, leaves first."""
        gone = []
        for k in self.kids(name):
            gone += self.remove_tree(k)
        if name in self.ws.components:
            self.ws.remove_component(name)
            gone.append(name)
        return gone

    # ── steps ────────────────────────────────────────────────────────
    def home(self):
        core = self.core
        if not getattr(core, "has_rail", False):
            return {"homed": True, "note": "no rail"}
        homed = bool(core.home_axis_with_stop(core.rail_cfg))
        core.update_pose()
        return {"homed": homed}

    def mount(self, probe):
        """The operator locked ``probe`` onto the tool changer by hand: the
        model's tool comes off the changer, the probe goes on."""
        core = self.core
        if not core.has_tool_changer:
            raise RuntimeError("this robot has no tool changer to mount a probe on")
        self.unmount()
        name = next(f"{probe}_cal{i}" for i in range(1, 100) if f"{probe}_cal{i}" not in self.ws.components)
        self.ws.add_component(name, {
            "type": probe, "has_tool_changer": True,
            "attach": {"parent_name": core.name, "parent_solid": "tool_changer_robot_side",
                       "parent_anchor": "tool_changer_connection",
                       "child_solid": "tool_changer_tool_side", "child_anchor": "tool_changer_connection",
                       "offset": [0, 0, 0, 0, 0, 0]}})
        core.update_pose()
        if self.tool_name() != probe:
            raise RuntimeError(f"{probe} didn't attach to the robot's tool changer")
        print(f"on the robot: {probe}")
        return {"tool": probe}

    def unmount(self):
        """The tool off the changer in the model: detached first — the
        workspace won't remove a tool still mounted on the robot."""
        core = self.core
        t = core.current_tool()
        if t is None:
            return {"tool": None, "removed": []}
        for child in list(core.tool_changer_robot_side.children.get("tool_changer_connection", [])):
            self.ws._detach_solid(child["child_solid"])
        gone = self.remove_tree(t.name)
        core.update_pose()
        return {"tool": None, "removed": gone}

    def _station(self, h, clb=None):
        """(recipe, the solid that carries ``clb``, probe, probe solid). The
        clb anchors can sit on a sub-solid (shaker_4slot's on ``rotating``),
        as ProbeCalibration._solid_for finds them."""
        r = self.rcp[h]
        sol = r.component.assembly.get(getattr(r, "target_solid_name", "body")) or r.component.assembly["body"]
        if clb is not None and clb not in sol.anchors:
            sol = next((s for s in r.component.assembly.values() if clb in s.anchors), sol)
        tool = self.core.current_tool()
        if tool is None:
            raise RuntimeError("no probe mounted")
        return r, sol, tool, tool.assembly[next(iter(tool.assembly))]

    def _ik(self, r, sol, clb, tb, tool_anchor, offset):
        return self.core.IK(target_solid=sol, target_anchor=clb, target_offset=list(offset),
                            tool_solid=tb, tool_anchor=tool_anchor, tool_offset=[0, 0, 0, 0, 0, 0],
                            base_distance=r.base_distance, rail_step=r.rail_step, rail_span=r.rail_span,
                            ref_joints=r.ref_joints, left_approach=r.left_approach)

    def _latch_j5(self, r, sol):
        """A tool rack: the wrist (j5) the tool changer latches at (its robot
        side's tool_changer_connection on the rack's ``place``, as
        ToolRack.pick drives it). NOT ref_joints[5]: that is the bare flange
        at clb_0, 90 deg away."""
        core = self.core
        J, C = core.IK(target_solid=sol, target_anchor="place", target_offset=[0, 0, 0, 0, 0, 0],
                       tool_solid=core.tool_changer_robot_side, tool_anchor="tool_changer_connection",
                       tool_offset=[0, 0, 0, 0, 0, 0], base_distance=r.base_distance,
                       rail_step=r.rail_step, rail_span=r.rail_span, ref_joints=r.ref_joints,
                       left_approach=r.left_approach)
        return float(J[5]) if C == 2 else None

    def wrist(self, h, clb):
        """The mounted probe's tcp_<deg> that works ``clb`` at the station's
        own wrist angle: the one whose j5 there is nearest the wrist the
        station is worked at — a tool rack's latch, else the station
        recipe's ref_joints (the branch its gripper works it at)."""
        r, sol, tool, tb = self._station(h, clb)
        ref = self._latch_j5(r, sol) if self.is_rack(h) else None
        if ref is None:
            ref = float(r.ref_joints[5])
        best = None
        for a in sorted(k for k in tb.anchors if k.startswith("tcp_")):
            J, C = self._ik(r, sol, clb, tb, a, [0, 0, 0, 0, 0, 0])
            if C == 2:
                d = abs((J[5] - ref + 180) % 360 - 180)
                if best is None or d < best[0]:
                    best = (d, a)
        if best is None:
            raise RuntimeError(f"no tcp_<deg> of {tool.type} reaches {h} {clb}")
        return best[1]

    def _move(self, kind, J, vel, accel, jerk):
        """One motion of a step. An operator's call returns a stopped or
        refused motion's code: raised here, so the step fails there."""
        stat = getattr(self.rt, kind)(joint=J, vel=vel, accel=accel, jerk=jerk)
        if isinstance(stat, (int, float)) and not isinstance(stat, bool) and stat < 0:
            raise RuntimeError(f"the robot stopped (code {int(stat)})"
                               + ("" if int(stat) == -600 else ": clear its alarm"))
        return stat

    def is_rack(self, h):
        return type(self.rcp[h]).__name__ == "ToolRack"

    def lift(self, h, clb, tool_anchor=None):
        """Unplanned retreat from ``clb`` so the next planned move can start:
        straight up (along the anchor's axis) from where the probe IS — never
        back over the anchor first — LIFT_MM, or for a tool rack 20 mm up
        and then out of its open front."""
        from dorna2 import pose as dorna_pose
        r, sol, tool, tb = self._station(h, clb)
        tool_anchor = tool_anchor or self.wrist(h, clb)
        self.core.update_pose()
        here = dorna_pose.transform_pose(list(tb.pose(anchor=tool_anchor)), from_frame=[0, 0, 0, 0, 0, 0],
                                         to_frame=list(sol.pose(anchor=clb)))[:3]
        if self.is_rack(h):
            path = [[here[0], here[1], here[2] + RACK_LIFT[0][2]], *RACK_LIFT[1:]]
        else:
            path = [[here[0], here[1], here[2] + LIFT_MM]]
        for k, off in enumerate(path):
            # the rail stays where it is (base_distance None) and the joints
            # nearest the arm's own (ref None): a short local move, never a
            # sweep to the station's working branch (near the rail's end
            # that branch can be a whole other arm configuration)
            tries = [off]
            if not self.is_rack(h):         # out of reach: lift as high as it does reach
                tries += [[here[0], here[1], here[2] + mm] for mm in LIFT_FALLBACK_MM]
            for off in tries:
                J, C = self.core.IK(target_solid=sol, target_anchor=clb, target_offset=list(off) + [0, 0, 0],
                                    tool_solid=tb, tool_anchor=tool_anchor, tool_offset=[0, 0, 0, 0, 0, 0],
                                    base_distance=None, ref_joints=None, left_approach=r.left_approach)
                if C == 2:
                    break
            if C != 2:
                raise RuntimeError(f"no way clear of {h} {clb} (IK {C})")
            core = self.core
            if getattr(core, "j5_infinite", False):        # a local move: the wrist's nearest equivalent, never a turn
                live = float(core._live_joints()[5])
                J = [float(v) for v in J]
                J[5] = live + ((J[5] - live + 180.0) % 360.0 - 180.0)
            if k == 0:      # the first leg leaves the part: a straight line up
                self._move("lmove", J, 100, 500, 2000)
            else:
                self._move("jmove", J, 100, 500, 2000)
            self.core.update_pose()
        print(f"clear of {h} {clb}")
        return {}

    def jog(self, axis, direction):
        """One JOG_MM step, by hand from the page (to get at a screw): along
        the robot's x / y / z in a straight line, the tool's orientation and
        the rail kept, or the rail (j6) alone, the arm kept."""
        if axis not in ("x", "y", "z", "j0", "j6") or direction not in (1, -1):
            raise ValueError("jog: axis x, y, z, j0 or j6 and dir 1 or -1")
        core = self.core
        core.update_pose()
        live = [float(v) for v in core._live_joints()]
        step = JOG_MM * direction
        if axis == "j0":
            J = list(live)
            J[0] += JOG_DEG * direction
            self._move("jmove", J, 20, 200, 1000)
            core.update_pose()
            print(f"jog j0 {'+' if direction > 0 else '-'}{JOG_DEG:g} deg")
            return {}
        if axis == "j6":
            if len(live) < 7:
                raise RuntimeError("this robot has no rail (j6)")
            J = list(live)
            J[6] += step
            self._move("jmove", J, 50, 300, 1000)
        else:
            kin = core.dorna.kinematic
            kin.set_tcp_xyzabc([0, 0, 0, 0, 0, 0])
            xyz = [float(v) for v in kin.fw(live[:6])]
            xyz["xyz".index(axis)] += step
            sols = kin.inv(xyz, live[:6], False)
            if sols is None or len(sols) == 0:
                raise RuntimeError(f"the arm can't reach {JOG_MM:g} mm further in {axis}")
            J = [float(v) for v in sols[0]] + live[6:]
            if max(abs(a - b) for a, b in zip(J[:6], live[:6])) > 30:
                raise RuntimeError(f"{JOG_MM:g} mm in {axis} needs the arm to turn over; move it another way")
            self._move("lmove", J, 50, 300, 1000)
        core.update_pose()
        print(f"jog {axis} {'+' if direction > 0 else '-'}{JOG_MM:g} mm")
        return {}

    def point(self, h, clb, mode):
        from workspace.components.probe_calibration import ProbeCalibration
        r = self.rcp[h]
        a = self.wrist(h, clb)
        print(f"{h} {clb}: {mode} with {self.tool_name()} at {a}")
        kw = {}
        if mode == "precise" and self.is_rack(h):
            # a tool rack: RACK_YAWS probe angles — the position plus the wrist
            # (j5) correction the tool changer mates with — leaving through the
            # rack's open front before each turn of the wrist
            kw = dict(yaws=RACK_YAWS, retreat=RACK_LIFT)
        res = ProbeCalibration(r, tool_anchor=a, mode=mode, **kw).calibrate_clb_anchor(clb)
        d = [round(float(c) - float(w), 3) for c, w in zip(res["corrected"][:3], res["raw"][:3])]
        if not kw.get("retreat"):
            # a multi-angle rack probe already left through the rack's front
            # after its last angle: lifting again went back into the seat
            self.lift(h, clb, a)
        return {"d": d, "j5": res.get("j5"), "yaws": res.get("yaws"),
                "saved": not self.sim, "stored_as": r.calibration_name}

    # ── the status line ──────────────────────────────────────────────
    def status(self):
        core = self.core
        try:
            joints = [float(j) for j in core.robot_api.joint()]
        except Exception:
            joints = None
        tool, probe_in = core.current_tool(), None
        idx = getattr(tool, "probe_input_index", None) if tool is not None else None
        if idx is not None and not self.sim:
            try:
                probe_in = core.dorna.val(f"in{int(idx)}")
            except Exception:
                probe_in = None
        return {"joints": joints, "probe_in": probe_in, "probe_input": idx, "touches": self.touches,
                "probe_trigger": getattr(tool, "probe_trigger_value", None) if tool is not None else None,
                "tool": getattr(tool, "type", None), "sim": self.sim}


def main(main_py):
    proto, sys.stdout = sys.stdout, sys.stderr          # stdout is the protocol; prints are the log
    project_dir = os.path.dirname(os.path.abspath(main_py))
    os.chdir(project_dir)
    run = Runner(project_dir)
    lock = threading.Lock()                             # one writer of stderr's status line at a time

    def beat():
        while True:
            time.sleep(STATUS_S)
            if run.bench is None:
                continue
            try:
                line = "@@S " + json.dumps(run.status())
            except Exception:
                continue
            with lock:
                print(line, file=sys.stderr, flush=True)
    threading.Thread(target=beat, daemon=True).start()

    ops = {
        "open": lambda q: run.open(q.get("clear") or []),
        "home": lambda q: run.home(),
        "mount": lambda q: run.mount(q["probe"]),
        "unmount": lambda q: run.unmount(),
        "point": lambda q: run.point(q["h"], q["clb"], q.get("mode") or "simple"),
        "lift": lambda q: run.lift(q["h"], q["clb"]),
        "jog": lambda q: run.jog(q.get("axis"), int(q.get("dir") or 0)),
    }
    ops["rail"] = lambda q: run.rail(int(q.get("dir") or 0))
    quick = {                                           # answered at once, beside a running step
        "halt": lambda q: run.halt(),
        "motor": lambda q: run.motor(bool(q.get("on"))),
        "rail_keep": lambda q: setattr(run, "rail_keep", time.time()) or {},
    }

    def answer(q, fn):
        try:
            if q.get("op") != "open" and run.bench is None:
                raise RuntimeError("the bench isn't open")
            out = {"ok": True, **(fn(q) or {})}
            if run.step_halted and q.get("op") not in quick and q.get("op") != "rail":
                out = {"ok": False, "error": "Halted.", "halted": True}
        except Exception as e:                           # noqa: BLE001 — the page shows why
            if not (run.halting and q.get("op") == "rail"):
                traceback.print_exc()
            out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if run.halting and q.get("op") not in quick:
                out["error"] = "Halted: " + out["error"]
                out["halted"] = True
        if run.bench is not None:
            out["tool"] = run.tool_name()
        if "id" in q:
            out["id"] = q["id"]
        with lock:
            print(json.dumps(out), file=proto, flush=True)

    import queue
    steps = queue.Queue()

    def work():
        while True:
            q = steps.get()
            if q is None:
                return
            run.step_no += 1
            run.busy, run.step_halted, run.halting = q.get("op"), False, False
            try:
                if run.bench is not None:
                    # an operator's call: a halted or refused motion returns its
                    # code here, not the workflow's pause-for-recovery
                    with run.rt.operator_call():
                        answer(q, ops[q["op"]])
                else:
                    answer(q, ops[q["op"]])
            finally:
                run.busy = None
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            q = json.loads(line)
        except ValueError as e:
            answer({}, lambda q, e=e: (_ for _ in ()).throw(e))
            continue
        op = q.get("op")
        if op in quick:
            answer(q, quick[op])
        elif op in ops:
            if run.busy is not None or not steps.empty():
                answer(q, lambda q: (_ for _ in ()).throw(RuntimeError("a step is still running")))
            else:
                run.busy = op                           # taken before the worker picks it up
                steps.put(q)
        else:
            answer(q, lambda q: (_ for _ in ()).throw(KeyError(f"unknown op {op!r}")))
    steps.put(None)
    worker.join()
    if run.scratch:
        try:
            os.unlink(run.scratch)
        except OSError:
            pass
    os._exit(0)                                          # the bench's threads (Display, bus) don't hold the process


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(json.dumps({"ok": False, "error": "usage: run.py <main.py>"}))
        sys.exit(2)
    main(sys.argv[1])
