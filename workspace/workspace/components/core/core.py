# workspace/components/core.py
from copy import deepcopy
import logging
from mergedeep import merge
import hashlib
import json
import math
import os
from pathlib import Path
import numpy as np
import yaml

from dorna2 import Solid, Dorna
import dorna2.pose
from workspace import recovery, simclock
from workspace.components.factory import register
from path_planning import Planner

log = logging.getLogger(__name__)
from workspace.components.calibration import Calibration
from workspace.components.core.robot_station import RobotStation
from workspace.journal import (Journal, ROBOT_LOG_BYTES, ROBOT_ERRORS_BYTES,
                               FUSION_LOG_BYTES, RUN_ROBOT_BYTES)
from workspace.devices import AutoRecover, attach_device


import threading
import time
from contextlib import contextmanager, nullcontext


class TmoveOffPath(RuntimeError):
    """tmove_rest: the robot stands too far from the interrupted
    trajectory to finish it — plan the travel again."""


class SplinePath:
    """Natural cubic spline through a list of points in joint space."""
    def __init__(self, points):
        """
        points : list of lists/arrays, each of length d (joint space dimension)
        """
        if len(points) < 2:
            raise ValueError("Need at least two points to build a spline.")
        self.points = points
        self.n = len(points)
        self.d = len(points[0])

        # 1. Chord‑length parameter s (cumulative Euclidean distance)
        self.s = [0.0]
        for i in range(1, self.n):
            diff = [points[i][j] - points[i-1][j] for j in range(self.d)]
            dist = math.sqrt(sum(dj * dj for dj in diff))
            self.s.append(self.s[-1] + dist)
        self.total_len = self.s[-1]

        # Number of segments = n-1
        n_seg = self.n - 1

        # Pre‑allocate coefficient storage: one list per segment, each of length d
        self.coeffs = [ [None] * self.d for _ in range(n_seg) ]

        # Work arrays (tridiagonal solve)
        h = [self.s[i+1] - self.s[i] for i in range(n_seg)]

        for dim in range(self.d):
            y = [p[dim] for p in points]

            # Tridiagonal system for c (natural spline: c[0]=c[n-1]=0)
            alpha = [0.0] * self.n
            l = [0.0] * self.n
            mu = [0.0] * self.n
            z = [0.0] * self.n
            c_arr = [0.0] * self.n   # c at knots

            l[0] = 1.0
            mu[0] = 0.0
            z[0] = 0.0

            for i in range(1, self.n-1):
                alpha[i] = (3.0/h[i])*(y[i+1]-y[i]) - (3.0/h[i-1])*(y[i]-y[i-1])
                l[i] = 2.0*(self.s[i+1] - self.s[i-1]) - h[i-1]*mu[i-1]
                mu[i] = h[i]/l[i]
                z[i] = (alpha[i] - h[i-1]*z[i-1])/l[i]

            l[self.n-1] = 1.0
            z[self.n-1] = 0.0
            c_arr[self.n-1] = 0.0

            # Back substitution and coefficient computation
            for i in range(self.n-2, -1, -1):
                c_arr[i] = z[i] - mu[i]*c_arr[i+1]

                a = y[i]
                b = (y[i+1]-y[i])/h[i] - h[i]*(c_arr[i+1] + 2.0*c_arr[i])/3.0
                c = c_arr[i]
                if h[i] < 1e-12:
                    d_coeff = 0
                else:
                    d_coeff = (c_arr[i+1] - c_arr[i])/(3.0*h[i])
                # Store at the correct segment index i
                self.coeffs[i][dim] = (a, b, c, d_coeff)

    def get_curve_data(self, s):
        """
        Return (position, velocity, acceleration) at arc length s.
        Each is a list of length self.d.
        """
        if s <= 0.0:
            s = 0.0
        # Locate segment
        if s >= self.total_len:
            i = self.n - 2
            ds = self.total_len - self.s[i]
        else:
            low, high = 0, self.n - 2
            while low <= high:
                mid = (low + high) // 2
                if s < self.s[mid]:
                    high = mid - 1
                elif s >= self.s[mid+1]:
                    low = mid + 1
                else:
                    i = mid
                    break
            ds = s - self.s[i]

        pos = [0.0] * self.d
        vel = [0.0] * self.d
        acc = [0.0] * self.d
        for j in range(self.d):
            a, b, c, d_coeff = self.coeffs[i][j]
            # position
            pos[j] = ((d_coeff * ds + c) * ds + b) * ds + a
            # velocity (first derivative w.r.t. s)
            vel[j] = (3.0 * d_coeff * ds + 2.0 * c) * ds + b
            # acceleration (second derivative w.r.t. s)
            acc[j] = 6.0 * d_coeff * ds + 2.0 * c
        return pos, vel, acc

    def positions(self, s):
        """``get_curve_data``'s position for an array of arc lengths at
        once: (k,) -> (k, d). The same operations in the same order, so
        the same numbers to the last bit (tests/certify.py)."""
        s = np.maximum(s, 0.0)
        knots = np.array(self.s)
        i = np.searchsorted(knots, s, side="right") - 1
        end = s >= self.total_len
        i[end] = self.n - 2
        ds = (np.where(end, self.total_len, s) - knots[i])[:, None]
        a, b, c, d_coeff = np.moveaxis(np.array(self.coeffs, dtype=float)[i], 2, 0)
        return ((d_coeff * ds + c) * ds + b) * ds + a

    def get_curve_point(self, s):
        """Return only position at arc length s."""
        pos, _, _ = self.get_curve_data(s)
        return pos

@register("core")
class Core:
    """
    Core component: robot (A0..A5), rail (base + carriage), and plates (plate_0..plate_5).
    Internal attachments are determined by the preset (e.g., 'core500').
    """
    DEFAULTS = dict(
        simulation = True,
        ip = "",
        has_rail = True,
        rail_cfg = {"type": "rail_hd_500mm", "axis": 6, "offset": 0, "usem":1, "pprm":4000, "tprm":75, "usee":1, "ppre":4000, "tpre":75, "p":0.01, "i":0.0001, "d":0, "duration":10000 , "threshold":200},
        has_tool_changer = True,
        # I/O signals fired on attach/detach. Each list-of-lists is a
        # sequence of [output_port, value, delay_s] rows played in order.
        tool_changer_cfg = {
            "output_attach": [[1, 0, 0], [0, 1, 0], [2, 0, 0.25]],
            "output_detach": [[1, 0, 0], [0, 1, 0], [2, 1, 0.25]],
        },
        has_motion_plan = False, # enable or disable path planing
        # Whether this robot's j5 rotates without the ±180° travel
        # limit (the infinite-wrist variant). When True, every j5
        # target the workspace commands is unwrapped to the nearest
        # 360°-equivalent of the live j5 (see ``unwrap_j5``), so the
        # wrist never winds back to reach a canonical angle, and the
        # decapper runs its screw in ONE shot with no gripper re-bites.
        # The firmware speaks absolute counter values and is never
        # touched — no set_joint, ever.
        j5_infinite = False,
    )


    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # License check — must pass before anything else
        from workspace.license import verify
        verify()

        # prm
        prm = deepcopy(self.DEFAULTS) # default
        merge(prm, cfg) # config
        merge(prm, kwargs) # kwargs
        
        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))

        # init
        self.name = name
        self.workspace = workspace
        self.type = prm["type"]

        # assembly
        self.assembly = {}

        # -------- j5 travel
        self.j5_infinite = bool(prm["j5_infinite"])

        # -------- rail
        self.has_rail = prm["has_rail"]
        self.rail_cfg = prm["rail_cfg"]
        if self.rail_cfg["type"] == "rail_hd_500mm":
            self.rail_min = -159
            self.rail_max = 316.0
        elif self.rail_cfg["type"] == "rail_hd_1000mm":
            self.rail_min = -215.0
            self.rail_max = 775.0
        elif self.rail_cfg["type"] == "rail_hd_2000mm":
            self.rail_min = -280.0
            self.rail_max = 1720.0
        else:
            raise ValueError(f"Unsupported rail type: {self.rail_cfg['type']}")
        
        # -------- robot
        self.robot_ip = prm["ip"]

        # -------- calibration
        core_dir = self._core_dir()
        self.calibration = Calibration(
            self.name,
            file_path=(core_dir / "calibrate.json") if core_dir else None,
        )

        # -------- tool_changer
        self.has_tool_changer = prm["has_tool_changer"]
        self.tool_changer_cfg = prm["tool_changer_cfg"]

        # planner
        self.planner = Planner()

        self.planner.update(
            aux_dir=[[1, 0, 0], [0, 0, 0]],
            aux_limit=[[self.rail_min, self.rail_max], [-1,1]],
        )

        # --- the joints the tree was last posed at
        self._last_joints = None
        self._tree_pinned = False    # tree_at_reference holds the tree: update_pose leaves it

        # Always create a RobotStation — its underlying dorna2.Dorna is
        # needed for offline kinematic math (``self.dorna.kinematic.inv``)
        # whether or not we're driving real hardware. Empty IP / sim mode
        # just skip the connect, so the kinematic side keeps working.
        # In real mode RobotStation also implements the Device protocol,
        # so the robot shows up in the Devices panel alongside the camera
        # and self-heals connection drops via AutoRecover.
        # Authored simulation intent. Failures must NOT flip this — the
        # operator either authored sim mode or didn't, and an unreachable
        # robot is a fault to surface (red dot + auto-pause), not a
        # reason to silently switch to a fake api.
        self._simulation_mode = prm["simulation"]
        # RobotStation gets the authored sim flag but always attempts
        # the real connect — device-guide §16: bus state reflects
        # hardware reachability regardless of sim. The flag is used
        # by ``set_simulation`` for runtime toggle and by Core for api
        # routing; AutoRecover is suspended in sim via the
        # attachment's ``set_sim`` so a fake/unreachable IP in sim
        # shows red dot + SIM pill without retry storms.
        # Wire journal: commands sent and not answered yet, by cid
        # (robot_journal → robot_result).
        self._wire_open = {}
        self.dorna = RobotStation(
            ip=self.robot_ip or "",
            label=self.name,
            simulation=self._simulation_mode,
        )
        # The controller's alarm broadcast (which motor tripped:
        # err0..err7) — into the wire journal next to the command it
        # stopped, and into the errors journal.
        self.dorna.on_alarm(self._robot_alarm)
        self._robot_attachment = None

        # Always attach the robot to the device bus when an IP exists,
        # regardless of sim mode and regardless of whether the initial
        # connect succeeded. ``attach_device`` publishes the robot's
        # info+state retained, and only wires AutoRecover in real mode.
        # Sim → green dot + SIM badge. Real + unreachable → red dot,
        # AutoRecover retries, runtime auto-pauses.
        if self.robot_ip:
            def _make_recover() -> AutoRecover:
                return AutoRecover(
                    recover_fn=self.dorna.recover,
                    set_status=self.dorna._set_state,
                    log_label=f"dorna:{self.robot_ip}",
                )

            try:
                self._robot_attachment = attach_device(
                    self.dorna,
                    kind="dorna",
                    sim=self._simulation_mode,
                    critical=True,
                    meta={"ip": self.robot_ip, "model": prm.get("model", "dorna_ta"),
                          "j5_infinite": self.j5_infinite},
                    recover_factory=_make_recover,
                    # AutoRecover ONLY on the robot's own link-lost
                    # events (TCP drop / host unreachable): an alarm is
                    # also down, but a reconnect cannot clear it — it
                    # stays down until the operator's Disable Alarm.
                    reports_link_loss=True,
                )
            except Exception:
                # Adapter / recovery wiring must NOT take down Core —
                # the robot is still usable for kinematic math.
                import logging
                logging.getLogger(__name__).exception(
                    "Core[%s]: attach_device failed for robot",
                    self.name,
                )

        # Robot api selection follows the authored sim flag verbatim.
        # On an infinite wrist the api is wrapped in J5WindingGuard —
        # a non-blocking tripwire for the turn-carry invariant (no
        # commanded j5 more than one turn from live).
        if not self._simulation_mode:
            print(f"🟡 {self.name} simulation api disabled")
            self.robot_api = self._guard_api(self.dorna)
        else:
            self.robot_api = self._guard_api(SimulationAPI())
            print(f"🔵 {self.name} simulation api enabled")



        # --------- motion_planning
        self.has_motion_plan = prm["has_motion_plan"]

        # --------- IK solution cache (core_ik.json in the project folder)
        # Lazy-loaded on the first IK() call; see _ik_cache_init. Every
        # failure mode (no project folder, missing/corrupt file,
        # read-only filesystem) degrades to in-memory-only or straight
        # solving — the cache must never take down a run.
        self._ik_cache = None          # {key: {"arm": [j0..j5], "rail": r|None}}
        # Chain-certification cache (core/traj.json): chain_prm is a
        # deterministic function of (points, vaj, corner cap, padding,
        # tool boxes) — and it is the WARM-RUN cost (seconds of
        # verify iterations per chain on the Pi). Same contract as
        # path.json: validated at creation, replayed on hit.
        self._chain_cache = None
        self._chain_cache_path = None
        # tmove trajectories (core/tmove.json) — see tmove_plan.
        self._tmove_cache = None
        self._tmove_cache_path = None
        self._ik_cache_path = None

        # --------- motion book (core/motion_book.json)
        # Replay fusion (docs/internal/replay-fusion-plan.md): a seam
        # (a verb's would-be deferred tail) is HELD only when a
        # previous classic run recorded that the next motion merges
        # there. _book maps seam key -> the expected next motion's
        # signature; _book_pending is the seam armed for recording
        # while its classic execution waits to see what comes next.
        # Recording clears on any barrier (tail_flush) and on any
        # non-merge motion crossing the robot-api gate, so only seams
        # whose IMMEDIATE next motion is a clean merge ever enter the
        # book — and a held tail that flushes instead of merging drops
        # its record, so the book converges to seams that merge on
        # every single run.
        self._book = None
        self._book_path = None
        self._book_pending = None
        self._book_pending_points = None
        self._book_candidates = {}
        self._book_written = set()


        # --------- planned-path cache (core/path.json in the project folder)
        # --------- background IO channel (one ordered lane)
        # Every async IO chain (approach overlap, deferred exit IO)
        # waits for its predecessor: submission order IS execution
        # order, so two chains can never race on shared pins — the
        # bench-measured failure mode of independent workers.
        # _io_expected tracks the LATEST commanded value per pin, in
        # submission order; join barriers verify against it, so an
        # ordered successor legitimately overwriting a shared pin does
        # not fail its predecessor's verification.
        self._io_prev_done = None
        self._io_expected = {}

        # --------- deferred motion tail (continuous motion, phase 1)
        # docs/motion-guide.md §12. Holds at most ONE verb's last exit
        # group, deposited by the recipe layer instead of executed;
        # consumed by the next fold or flushed by any barrier.
        self._motion_tail = None
        # The tail is the ROBOT's. Every read-modify of it goes through
        # this lock, and a fold that has peeked it holds a CLAIM until
        # it consumes or flushes it, so a flush from another thread (a
        # station's gate) can never run the same exit the fold is
        # splicing (bna bench 2026-09-21: the shaker's toggle flushed a
        # Rack exit while the decapper fold merged it — two threads
        # drove the robot, the arm hit an obstacle).
        self._tail_lock = threading.Condition(threading.RLock())
        self._tail_claim = None            # ident of the thread that peeked

        # Same lifecycle as the IK cache: lazy on the first motion_plan(),
        # every failure mode degrades to planning from scratch.
        self._path_cache = None        # {key: [[j0..jN], ...]}
        self._path_cache_path = None

        # --------- fold cache (core/fold.json)
        # The verb kickstart cache: stores the FINISHED fold product
        # (the post-pin, post-splice, post-blend point list) keyed on
        # the fold REQUEST — see fold_cache_get. Lazy like the others;
        # every failure mode degrades to the classic fold pipeline.
        self._fold_cache = None        # {request key: [row, ...]}
        self._fold_cache_path = None

        # --------- rail carriage (shared across all rail sizes)
        rail_hd_carriage_anchors = {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "hole_0": [-50.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_1": [50.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_2": [50.0, -50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_3": [-50.0, -50.0, 0.0, 0.0, 0.0, 0.0],
        }

        # next we add the rail base depending on the type of the rail
        if self.has_rail:
            if self.rail_cfg["type"] == "rail_hd_500mm":
                rail_base_anchors = {
                    "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    "carriage": [0.0, 0.0, 82.0, 0.0, 0.0, 0.0],
                    "hole_0": [0.0, 25/2, 0.0, 0.0, 0.0, 0.0],
                    "hole_1": [400.0, 25/2, 0.0, 0.0, 0.0, 0.0],
                    "hole_2": [400.0, -25/2, 0.0, 0.0, 0.0, 0.0],
                    "hole_3": [0.0, -25/2, 0.0, 0.0, 0.0, 0.0],
                }
                # Same treatment as the 1000mm below. Measured from
                # rail_hd_500mm_base.glb: the beam spans x -295..466 and
                # centres at 85.5 (offset was -84), and the motor reaches
                # y=168.4 — shallower than the 1000mm's 179.4, so it gets
                # its own depth rather than a shared constant. Both long
                # boxes stop at y=125, the fixture plate edge.
                rail_collision_boxes = {"rail_base": [
                    {"pose": [170.0-84.5, 36.125, 40.0, 0.0, 0.0, 0.0], "scale": [761.0, 177.75, 82]},
                    {"pose": [-176.105-84.5, 111.3, 40.0, 0.0, 0.0, 0.0], "scale": [68.6, 115.0, 82]},
                    {"pose": [170.0-84.5, 92.25, 41.0, 0.0, 0.0, 0.0], "scale": [761.0, 65.5, 82]}
                ]}
                self.rail_base = Solid(name="rail_base", type="rail_hd_500mm_base", anchors=rail_base_anchors, component=self.name, collision_box=rail_collision_boxes)

            elif self.rail_cfg["type"] == "rail_hd_1000mm":
                rail_base_anchors = {
                    "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    "carriage": [0.0, 0.0, 82.0, 0.0, 0.0, 0.0],
                    "hole_0": [0.0, 12.5, 0.0, 0.0, 0.0, 0.0],
                    "hole_1": [800.0, 12.5, 0.0, 0.0, 0.0, 0.0],
                    "hole_2": [800.0, -12.5, 0.0, 0.0, 0.0, 0.0],
                    "hole_3": [0.0, -12.5, 0.0, 0.0, 0.0, 0.0],
                }
                # x offset was -119; the mesh centres at 280.5, not 301
                # (rail_hd_1000mm_base.glb spans x -350..911), so the
                # boxes sat 20.5 down the rail from the rail itself.
                # Both long boxes stop at y=125, the fixture plate edge —
                # past that they claim air over the next plate's row.
                rail_collision_boxes = {"rail_base": [
                    {"pose": [420.0-139.5, 36.125, 40.0, 0.0, 0.0, 0.0], "scale": [1261.0, 177.75, 82]},
                    {"pose": [-176.105-139.5, 116.7, 40.0, 0.0, 0.0, 0.0], "scale": [68.6, 126.0, 82]},
                    {"pose": [420.0-139.5, 92.25, 41.0, 0.0, 0.0, 0.0], "scale": [1261.0, 65.5, 82]}
                ]}
                self.rail_base = Solid(name="rail_base", type="rail_hd_1000mm_base", anchors=rail_base_anchors, component=self.name, collision_box=rail_collision_boxes)

            elif self.rail_cfg["type"] == "rail_hd_2000mm":
                rail_base_anchors = {
                    "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    "carriage": [0.0, 0.0, 82.0, 0.0, 0.0, 0.0],
                    "hole_0": [0.0, 12.5, 0.0, 0.0, 0.0, 0.0],
                    "hole_1": [1600.0, 12.5, 0.0, 0.0, 0.0, 0.0],
                    "hole_2": [1600.0, -12.5, 0.0, 0.0, 0.0, 0.0],
                    "hole_3": [0.0, -12.5, 0.0, 0.0, 0.0, 0.0],
                }
                # Same treatment again. rail_hd_2000mm_base.glb: beam
                # x -550..1711 centres at 580.5, and the motor matches the
                # 1000mm's (y 54.1..179.4). Both long boxes stop at y=125,
                # the fixture plate edge.
                rail_collision_boxes = {"rail_base": [
                    {"pose": [920.0-339.5, 36.125, 40.0, 0.0, 0.0, 0.0], "scale": [2261.0, 177.75, 82]},
                    {"pose": [-176.105-339.5, 116.7, 40.0, 0.0, 0.0, 0.0], "scale": [68.6, 126.0, 82]},
                    {"pose": [920.0-339.5, 92.25, 41.0, 0.0, 0.0, 0.0], "scale": [2261.0, 65.5, 82]}
                ]}
                self.rail_base = Solid(name="rail_base", type="rail_hd_2000mm_base", anchors=rail_base_anchors, component=self.name, collision_box=rail_collision_boxes)

            else:
                raise ValueError(f"Unsupported rail type: {self.rail_cfg['type']}")

            self.assembly["rail_base"] = self.rail_base
            self.rail_carriage = Solid(name="rail_carriage", type="rail_hd_carriage", anchors=rail_hd_carriage_anchors, component=self.name)
            self.assembly["rail_carriage"] = self.rail_carriage


        robot_A0_anchors = {
            "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "output": [0.0, 0.0, 131.0, 0.0, 0.0, 90.0],
            "hole_0": [35.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_1": [35.0, -50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_2": [-15.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_3": [-15.0, -50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_4": [-65.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_5": [-65.0, -50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_6": [-115.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "hole_7": [-115.0, -50.0, 0.0, 0.0, 0.0, 0.0],
        }
        robot_A1_anchors = {
            "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "output": [36.0, -80.0, 99.01829,0, -90.0, 0.0],
        }
        robot_A2_anchors = {
            "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "output": [0, -210, 4.8, 0.0, 0.0, 0.0],
        }
        robot_A3_anchors = {
            "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "output": [0.0, -29, 73.0, 90.0, 0, 0.0],
        }
        robot_A4_anchors = {
            "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "output": [0, -29, 146.0, 90.0, 0, 0.0],
        }
        robot_A5_anchors = {
            "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "output": [0, 29, 60.0, -90, 0, 0.0],
            "hole_0": [10, -24, 21, -69.282032, 69.282032, 69.282032],
            "hole_1": [-10, -24, 21, -69.282032, 69.282032, 69.282032],
        }
        robot_flange_anchors = {
            "input": [0.0, 0.0, -6.0, 0.0, 0.0, 0.0],
            "output": [0, 0.0, 0.0, 0.0, 0, 0.0],
        }


        self.robot_A0 = Solid(name="robot_A0", type="robot_A0", anchors=robot_A0_anchors, component=self.name)
        self.robot_A1 = Solid(name="robot_A1", type="robot_A1", anchors=robot_A1_anchors, component=self.name)
        self.robot_A2 = Solid(name="robot_A2", type="robot_A2", anchors=robot_A2_anchors, component=self.name)
        self.robot_A3 = Solid(name="robot_A3", type="robot_A3", anchors=robot_A3_anchors, component=self.name)
        self.robot_A4 = Solid(name="robot_A4", type="robot_A4", anchors=robot_A4_anchors, component=self.name)
        self.robot_A5 = Solid(name="robot_A5", type="robot_A5", anchors=robot_A5_anchors, component=self.name)
        self.robot_flange = Solid(name="robot_flange", type="robot_flange", anchors=robot_flange_anchors, component=self.name)


        self.assembly["robot_A0"] = self.robot_A0
        self.assembly["robot_A1"] = self.robot_A1
        self.assembly["robot_A2"] = self.robot_A2
        self.assembly["robot_A3"] = self.robot_A3
        self.assembly["robot_A4"] = self.robot_A4
        self.assembly["robot_A5"] = self.robot_A5
        self.assembly["robot_flange"] = self.robot_flange

        # we check if there is tool changer
        if self.has_tool_changer:
            tool_changer_robot_side_anchors = {
                "input": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                "output": [0.0, 0.0, 22.0, 0.0, 0.0, 0.0],
                "tool_changer_connection": [0.0, 0.0, 22.0, 0.0, 0.0, 0.0],
                "top": [0.0, 0.0, 34.0, 0.0, 0.0, 0.0]
            }
            tool_changer_collision_boxes = {"tool_changer_robot_side": [
                {"pose": [0.0, 0.0, 18.5-3, 0.0, 0.0, 0.0], "scale": [48, 48, 37]}
            ]}
            self.tool_changer_robot_side = Solid(name="tool_changer_robot_side", type="tool_changer_robot_side", anchors=tool_changer_robot_side_anchors, component=self.name, collision_box=tool_changer_collision_boxes)
            self.assembly["tool_changer_robot_side"] = self.tool_changer_robot_side
            self.tool_changer_robot_side.attach_to(parent=self.robot_flange, parent_anchor="output", child_anchor="input", offset=[0, 0, 0, 0, 0, 0])


        # now we just need to attach robot_A0 to the rail carriage
        if self.has_rail:
            att = cfg.get("robot_attach")
            if att:
                self.robot_A0.attach_to(parent=self.rail_carriage, parent_anchor=att.get("rail_carriage_anchor","hole_1"), child_anchor=att.get("robot_A0_anchor","hole_0"), offset=att.get("offset",[0, 0, 0, 0, 0, 0]))
            else:
                self.robot_A0.attach_to(parent=self.rail_carriage, parent_anchor="hole_1", child_anchor="hole_0", offset=[0, 0, 0, 0, 0, 0])



    # -------------------------------------------------------------------------
    # live joint update
    # -------------------------------------------------------------------------
    # -------------------------------------------------------------------------
    # live joint update
    # -------------------------------------------------------------------------
    
    def update_pose(self):
        """
        If a robot API connection exists, update link poses ONLY when joints change.
        """

        if self.robot_api is None:
            return
        if self._tree_pinned:
            # tree_at_reference holds the tree at the reference pose for
            # its block (IK calls update_pose on the way in) — and holds
            # the scene lock, so no other thread gets here meanwhile.
            return

        # Read joints (expect 8 floats, but we just treat as sequence)
        joints_raw = self.robot_api.joint()
        try:
            joints = list(joints_raw)
        except TypeError:
            joints = joints_raw

        if not joints:
            return

        # --- Detect if anything actually moved ---
        moved = False
        if self._last_joints is None:
            moved = True
        else:
            # you can tighten epsilon if you want
            eps = 1e-4
            for a, b in zip(joints, self._last_joints):
                if abs(a - b) > eps:
                    moved = True
                    break

        if not moved:
            # Joints unchanged -> no geometry change -> don't touch scene
            return

        self.set_tree_joints(joints)

    def set_tree_joints(self, joints):
        """Pose the kinematic tree at ``joints`` (j0..j5 + rail axis) —
        forward kinematics on the scene itself. ``update_pose`` calls it
        with the live joints; the probe calibration calls it with the
        joints the controller latched at a probe trigger, then
        ``update_pose`` puts the tree back on the live robot. Under the
        workspace's scene lock, so a tree pass on another thread (the
        viewer) never reads half of one pose and half of the next."""
        with self.workspace._scene_lock:
            self._pose_tree(joints)

    def _pose_tree(self, joints):
        """set_tree_joints' body; the caller holds the scene lock."""
        joints = list(joints)

        # Update cached joints
        self._last_joints = joints

        if self.has_rail:
            self.rail_carriage.attach_to(
                parent=self.rail_base,
                parent_anchor="carriage",
                child_anchor="center",
                offset=[joints[self.rail_cfg["axis"]], 0, 0, 0, 0, 0],
            )

        self.robot_A1.attach_to(
            parent=self.robot_A0,
            parent_anchor="output",
            child_anchor="input",
            offset=[0, 0, 0, 0, 0, joints[0]],
        )
        self.robot_A2.attach_to(
            parent=self.robot_A1,
            parent_anchor="output",
            child_anchor="input",
            offset=[0, 0, 0, 0, 0, joints[1]],
        )
        self.robot_A3.attach_to(
            parent=self.robot_A2,
            parent_anchor="output",
            child_anchor="input",
            offset=[0, 0, 0, 0, 0, joints[2]],
        )
        self.robot_A4.attach_to(
            parent=self.robot_A3,
            parent_anchor="output",
            child_anchor="input",
            offset=[0, 0, 0, 0, 0, joints[3]],
        )
        self.robot_A5.attach_to(
            parent=self.robot_A4,
            parent_anchor="output",
            child_anchor="input",
            offset=[0, 0, 0, 0, 0, -joints[4]],
        )
        self.robot_flange.attach_to(
            parent=self.robot_A5,
            parent_anchor="output",
            child_anchor="input",
            offset=[0, 0, 0, 0, 0, joints[5]],
        )



    # ── Operator-callable primitives ──────────────────────────────────
    # Atomic ops on the robot itself. Designed for both recipe use and
    # operator-button use via ``operator_actions``. All go through
    # ``workspace.rt`` so sim mode is respected.

    def current_tool(self):
        """Return the tool component currently mounted on the robot, or
        None if nothing is attached.

        Walks the dorna2 Solid kinematic chain — either the tool
        changer's ``tool_changer_connection`` anchor (when present) or
        the flange's ``output`` anchor — and resolves to the workspace
        component. Single source of truth for "what tool is on the
        robot right now"; recipes delegate to this instead of
        duplicating the walk.
        """
        try:
            if self.has_tool_changer:
                for child in self.tool_changer_robot_side.children["tool_changer_connection"]:
                    return self.workspace.components[child["child_solid"].component]
            else:
                for child in self.robot_flange.children["output"]:
                    return self.workspace.components[child["child_solid"].component]
        except (KeyError, AttributeError):
            return None
        return None

    def tool_holds_load(self) -> bool:
        """True if the mounted tool is currently holding a picked item —
        a solid attached at its ``tcp`` anchor (e.g. a tube in the
        gripper). Used to defer a graceful Park until the robot's hand
        is empty, so a held item is never stranded mid-air. Returns
        False when nothing is mounted or the hand is empty."""
        tool = self.current_tool()
        if tool is None:
            return False
        try:
            body = tool.assembly[next(iter(tool.assembly))]
            for _ in body.children["tcp"]:
                return True
        except (KeyError, AttributeError, StopIteration, TypeError):
            pass
        return False

    def arm_clear(self, padding: float = 10.0) -> bool:
        """True when the arm stands OUTSIDE every collision box — the
        start the motion planner accepts. False when a step left it
        inside a station on purpose (a place with ``exit=False`` handing
        over to the next action: the gripper on a vial's cap in the
        decapper's jaws) — the condition ``motion_plan`` reports as
        "START is inside the collision envelope". The same check, the
        same scene, the same padding, so the two never disagree.

        Used by a graceful Park (bt/engine.py, bt/behaviours.py): the
        cleanup plans the arm out, so it starts only once the robot is
        free — hand empty AND arm clear. One pose check, not a plan.
        Without a motion planner there is nothing to ask: True."""
        if getattr(self, "planner", None) is None:
            return True
        try:
            scene, tool, link_boxes = [], [], []
            if hasattr(self.workspace, "compute_collision_boxes"):
                world_boxes, tool_boxes, link_boxes = self.workspace.compute_collision_boxes(padding)
                scene = self._boxes_to_cubes(world_boxes)
                tool = self._boxes_to_cubes(tool_boxes)
            base_in_world = self._planner_base()
            start = list(self._live_joints())
            if len(start) > 5:                      # the planner's canonical j5
                start[5] = self._wrap180(start[5])
            self.planner.update(scene=scene, gripper=tool, base_in_world=base_in_world,
                                link_boxes=self._link_boxes_to_cubes(link_boxes, base_in_world))
            return bool(self.planner.check([start, start], rail_weight=0.004,
                                           joint_weights=self.JOINT_WEIGHTS))
        except Exception:
            # An unanswerable check never blocks Park (it behaves as
            # before: the hand alone decides) — and says so.
            import logging
            logging.getLogger(__name__).warning("Core.arm_clear: check failed — treated as clear",
                                                exc_info=True)
            return True

    def motor_enable(self):
        self.workspace.rt.motor(1)

    def motor_disable(self):
        self.workspace.rt.motor(0)

    def alarm_enable(self):
        """Raise the controller's alarm flag (``alarm(1)``)."""
        self.workspace.rt.alarm(1)

    def alarm_disable(self):
        """Clear the controller's alarm flag (``alarm(0)``) — the panel
        affordance for the alarm a paused workflow is waiting on, so the
        operator can clear it here instead of at the robot before
        clicking Resume."""
        self.workspace.rt.alarm(0)

    def tool_attach(self):
        """Fire the tool-changer engage IO. Operator caution: safe only
        when the robot is at a tool-rack position; firing elsewhere can
        mis-grip or do nothing useful."""
        if not self.has_tool_changer:
            raise RuntimeError("This robot has no tool changer")
        self.workspace.rt.output(config=self.tool_changer_cfg["output_attach"])

    def tool_detach(self):
        """Fire the tool-changer release IO. Operator caution: with a
        tool held away from a rack position, this drops it on the
        floor."""
        if not self.has_tool_changer:
            raise RuntimeError("This robot has no tool changer")
        self.workspace.rt.output(config=self.tool_changer_cfg["output_detach"])

    def tool_enable(self):
        """Enable whatever tool is currently on the flange.

        Looks up the mounted tool via ``current_tool`` and calls its
        ``enable`` method. Raises with a clear, operator-friendly
        message if no tool is mounted or the mounted tool doesn't
        implement enable — the orchestrator surfaces the message as a
        toast on the failed button click.
        """
        tool = self.current_tool()
        if tool is None:
            raise RuntimeError("No tool currently attached to the robot")
        fn = getattr(tool, "enable", None)
        if not callable(fn):
            raise RuntimeError(f"Tool '{getattr(tool, 'name', tool)}' has no enable() method")
        return fn()

    def tool_disable(self):
        """Disable whatever tool is currently on the flange. See
        ``tool_enable`` for the failure-mode contract."""
        tool = self.current_tool()
        if tool is None:
            raise RuntimeError("No tool currently attached to the robot")
        fn = getattr(tool, "disable", None)
        if not callable(fn):
            raise RuntimeError(f"Tool '{getattr(tool, 'name', tool)}' has no disable() method")
        return fn()

    # ── Axis homing against a hard stop (the rail) ─────────────────────

    def home_axis_with_stop(self, axis_cfg, dir=-1, force=False):
        """Init an axis and home it against its hard stop (rail-style) — the
        robot's own atomic op: Start runs it through
        Recipe.set_axis_with_stop, the operator through Home Rail
        (:meth:`home_rail`). ``axis_cfg`` is ``rail_cfg``'s shape: axis,
        offset, usem, usee, pprm, tprm, ppre, tpre, p, i, d, duration,
        threshold.

        Returns True iff the axis reports homed afterwards — a caller that
        moves on a homed axis gates on it. Already homed returns True at
        once, unless ``force``.

        THE PID. The SDK homes on a soft PID (home_with_stop: the rail
        stalls on the stop rather than pushing through what it hits) and
        puts back the PID it read before — but not when it raises (a dead
        link) or when the controller refuses the restore (still in alarm).
        So whatever happens, ``axis_cfg``'s PID is set again afterwards and
        read back: a rail left on the homing PID RAISES, it never moves on
        silently.

        The homing runs inside the station's ``expect_alarms`` window:
        hard-stop homing stalls the motor into the stop, so the alarm (and
        any comms hiccup while the controller is in the fault) is part of
        the procedure; without the window the device layer flags the robot
        down and AutoRecover reconnects mid-homing. The 1 s settles are
        ``rt.delay`` — pause-aware on the workflow, straight through for an
        operator call."""
        api = self.robot_api
        rt = self.workspace.rt
        index = axis_cfg["axis"]
        if not force and rt.is_homed(index=index):
            return True
        guard = getattr(api, "expect_alarms", None)
        window = guard("rail homing (stall)") if callable(guard) else nullcontext()
        try:
            with window:
                rt.delay(1)
                api.set_axis(
                    index=index,
                    usem=axis_cfg["usem"], usee=axis_cfg["usee"],
                    pprm=axis_cfg["pprm"], tprm=axis_cfg["tprm"],
                    ppre=axis_cfg["ppre"], tpre=axis_cfg["tpre"],
                )
                rt.delay(1)
                self._set_axis_pid(axis_cfg)
                rt.delay(1)
                api.home_with_stop(index=index, val=axis_cfg["offset"], dir=dir)
        finally:
            self._restore_axis_pid(axis_cfg)
        # Success = the controller reports the axis homed — ask the
        # hardware, not the command status.
        return bool(rt.is_homed(index=index))

    def _set_axis_pid(self, axis_cfg):
        self.robot_api.set_pid(
            index=axis_cfg["axis"],
            p=axis_cfg["p"], i=axis_cfg["i"], d=axis_cfg["d"],
            duration=axis_cfg["duration"], threshold=axis_cfg["threshold"],
        )

    def _restore_axis_pid(self, axis_cfg):
        """``axis_cfg``'s PID on the controller after a homing — set, then
        read back; a mismatch raises (the controller refused it, or the
        link is gone)."""
        want = [float(axis_cfg[k]) for k in ("p", "i", "d", "threshold", "duration")]
        self._set_axis_pid(axis_cfg)
        got = self.robot_api.get_pid(index=axis_cfg["axis"])
        if (not isinstance(got, (list, tuple)) or len(got) < 5
                or any(abs(float(g) - w) > 1e-6 for g, w in zip(got, want))):
            raise RuntimeError(
                f"axis {axis_cfg['axis']}: PID not restored after homing — the controller "
                f"reports {got}, axis_cfg is {want} (p, i, d, threshold, duration). "
                f"Clear the robot's alarm, then home again")

    def home_rail(self):
        """Home Rail (operator controls): re-home the rail now, homed or not
        — the button for a rail that slipped or was knocked. True iff it
        reports homed after."""
        return self.home_axis_with_stop(self.rail_cfg, force=True)

    def operator_facts(self) -> list[dict]:
        """The Devices tab's glance — what the platform knows without a
        robot round-trip (it is asked every few seconds while on screen)."""
        tool = self.current_tool()
        return [
            {"label": "Tool", "value": getattr(tool, "name", None) or "none"},
            {"label": "Address", "value": self.robot_ip or "—"},
        ]

    def operator_actions(self) -> list[dict]:
        actions = [
            {"label": "Enable Motors",  "method": "motor_enable",  "icon": "power",     "group": "Motors"},
            {"label": "Disable Motors", "method": "motor_disable", "icon": "power-off", "group": "Motors"},
            {"label": "Enable Alarm",   "method": "alarm_enable",  "icon": "bell",      "group": "Alarm"},
            {"label": "Disable Alarm",  "method": "alarm_disable", "icon": "bell-off",  "group": "Alarm"},
            {"label": "Enable Tool",    "method": "tool_enable",   "icon": "zap",       "group": "Tool"},
            {"label": "Disable Tool",   "method": "tool_disable",  "icon": "zap-off",   "group": "Tool"},
        ]
        if self.has_tool_changer:
            actions += [
                {"label": "Attach Tool", "method": "tool_attach", "icon": "link",     "group": "Tool changer"},
                {"label": "Detach Tool", "method": "tool_detach", "icon": "link-off", "group": "Tool changer"},
            ]
        if self.has_rail:
            actions += [{"label": "Home Rail", "method": "home_rail", "icon": "backward", "group": "Rail"}]
        return actions

    def _guard_api(self, api):
        """Wrap a robot api in the motion gate (see ``J5WindingGuard``):
        tail settle for every robot, j5 audit on an infinite wrist."""
        return J5WindingGuard(api, core=self)

    def simulation(self, on: bool = True):
        """Live sim/real flip — parity with ``MultiMeter.simulation``
        (see device-guide.md §16).

        Sim is orthogonal to connection state. Three layers flipped:

          1. Robot api selection — ``self.robot_api`` switches
             between ``SimulationAPI`` (sim) and ``self.dorna``
             (real). This is what makes recipes run on canned data
             without touching hardware.
          2. RobotStation flag — ``set_simulation`` flips
             ``self.dorna.simulation`` (no connection change). The
             TCP stays open; bus state keeps reflecting
             reachability.
          3. Bus attachment — ``set_sim`` republishes ``info.sim``
             so the panel SIM pill flips live and AutoRecover
             suspends or re-arms.
        """
        if self._simulation_mode == bool(on):
            return  # idempotent
        if self._simulation_mode and not on:
            # sim → real: route recipes through the real client
            self._simulation_mode = False
            self.robot_api = self._guard_api(self.dorna)
            simclock.reset()        # real hardware runs at 1x
            print(f"🟡 {self.name} simulation api disabled")
        else:
            # real → sim: route recipes through SimulationAPI
            self._simulation_mode = True
            self.robot_api = self._guard_api(SimulationAPI(joints=self.robot_api.joint()))
            print(f"🔵 {self.name} simulation api enabled")

        self.dorna.set_simulation(self._simulation_mode)

        # Republish the bus sim flag. set_sim on the attachment is
        # idempotent + suspends/re-arms AutoRecover.
        if self._robot_attachment is not None:
            self._robot_attachment.set_sim(self._simulation_mode)



    # ── Per-station core folder ─────────────────────────────────────────
    # ALL station-local state lives in one folder: <project>/core/ by
    # default, overridable per project with ``core_dir:`` in launch.yaml
    # (absolute, or relative to the project folder). Files:
    #   calibrate.json  — station calibration (Calibration)
    #   ik.json         — IK solution cache
    #   path.json       — planned-path cache
    #   fold.json       — fold (verb kickstart) cache
    #   traj.json       — chain-certification cache
    #   motion_book.json / fusion_log.jsonl — replay fusion
    #   robot_log.jsonl — exact wire commands (J5WindingGuard gate)
    #   robot_errors.jsonl — robot errors only (failed commands, alarms)
    # The journals are capped (workspace/journal.py): never more than
    # twice their cap on disk, however long the process runs.
    # Legacy root-level core.json / core_ik.json / core_path.json are
    # MOVED in the first time the folder resolves (one-time migration).
    # The folder is per-station truth — gitignored, never synced.

    _CORE_DIR_LEGACY = {
        "core.json": "calibrate.json",
        "core_ik.json": "ik.json",
        "core_path.json": "path.json",
    }

    def _core_dir(self):
        """Resolve (and create) the station's core folder — every cache
        and log this station reads or writes, calibration included.
        ``None`` when no project folder is resolvable (bare harness).
        Never raises.

        THE PROJECT SAYS WHERE IT IS. ``Workspace(project_dir=...)``
        carries the folder holding the launch.yaml that started the
        run, and that launch.yaml's ``core_dir`` key names the folder
        (relative to the project, or absolute); without the key it is
        ``<project>/core``. Nothing is guessed.

        The fallback below is for a workspace built without the
        declaration (a notebook, a bare harness, a main.py older than
        the argument): it infers "the folder above scene/", which is
        right for a project that owns its scene and WRONG for one that
        borrows a sibling's (``scene: [../scene/...]`` — bna's _bna,
        _tph and root all land on bna/ and share one core folder).
        Declaring the project folder is what separates them."""
        if hasattr(self, "_core_dir_cache"):
            return self._core_dir_cache
        d = None
        try:
            declared = getattr(self.workspace, "project_dir", None)
            if declared:
                proj = Path(declared).resolve()
            else:
                paths = getattr(self.workspace, "config_paths", None) or []
                if not paths:
                    raise ValueError("no scene path")
                proj = Path(paths[0]).resolve().parent
                if proj.name == "scene":
                    proj = proj.parent
            if proj.is_dir():
                d = proj / "core"
                try:
                    launch = proj / "launch.yaml"
                    if launch.is_file():
                        override = (yaml.safe_load(launch.read_text()) or {}).get("core_dir")
                        if override:
                            d = Path(override)
                            if not d.is_absolute():
                                d = proj / d
                except Exception:
                    pass  # unreadable launch.yaml → default location
                d = d.resolve()
                d.mkdir(parents=True, exist_ok=True)
                for old, new in self._CORE_DIR_LEGACY.items():
                    src, dst = proj / old, d / new
                    if src.is_file() and not dst.exists():
                        os.replace(src, dst)
        except Exception:
            d = None
        self._core_dir_cache = d
        return d

    # ── IK solution cache ───────────────────────────────────────────────
    # core/ik.json (see the core-folder block above).
    # Rows are keyed by the full rounded numeric inputs
    # of a solve — target pose in world, tool pose in flange, robot/rail
    # base pose in world, sweep params, ref_joints — so moving a
    # component, recalibrating, or changing recipe params changes the
    # key and simply misses (stale rows can never match; no invalidation
    # logic exists or is needed). On a hit the stored solution is
    # re-validated against the LIVE collision scene before use; if the
    # world changed and it now collides, we fall through to a full solve
    # and the row is overwritten.

    @staticmethod
    def _ik_row_valid(v):
        return (isinstance(v, dict) and isinstance(v.get("arm"), list)
                and len(v["arm"]) == 6
                and isinstance(v.get("tw"), list) and len(v["tw"]) == 6)

    def _ik_tool_match(self, tw, tw0):
        return (len(tw) == len(tw0)
                and all(abs(float(a) - float(b)) <= self.IK_CACHE_TOOL_TOL
                        for a, b in zip(tw, tw0)))

    def _ik_rows_add(self, key, row):
        """Insert a solve under its request key: replace the row whose
        tool pose it matches, else append. Bounded per key."""
        rows = self._ik_cache.setdefault(key, [])
        for i, r in enumerate(rows):
            if self._ik_tool_match(row["tw"], r["tw"]):
                rows[i] = row
                return
        rows.append(row)
        if len(rows) > self.IK_CACHE_MAX_PER_KEY:
            rows.pop(0)

    @staticmethod
    def _cache_trim(d, cap):
        """Drop the oldest entries (dict insertion order) past ``cap``.
        Every core cache is bounded on purpose — an evicted row only
        ever costs a re-solve on the next recording run, never a wrong
        result. A HIT moves its key to the end (``_cache_touch``), so
        the order is least-recently-USED: a row every run needs is
        never the one a full cache drops."""
        while len(d) > cap:
            d.pop(next(iter(d)))

    @staticmethod
    def _cache_touch(d, key):
        """Mark ``key`` as just used (moved to the end of the eviction
        order). Never raises."""
        try:
            d[key] = d.pop(key)
        except KeyError:
            pass

    def _ik_cache_init(self):
        """Resolve the cache path and load it. Never raises.

        On-disk format is JSONL — one ``{"k": key, "v": row}`` per
        line, APPENDED per solve. A full-file rewrite per miss would be
        O(N²) bytes to the SD card while a big cache builds (and ~0.3s
        per miss at tens of thousands of rows); an append is a few
        hundred bytes flat. Duplicate keys are last-wins at load; a
        torn tail line (power cut mid-append) is dropped. Legacy
        whole-dict files migrate transparently, and the file compacts
        at load when overwritten rows pile up."""
        self._ik_cache = {}
        try:
            d = self._core_dir()
            if d is not None:
                self._ik_cache_path = d / "ik.json"
        except Exception:
            self._ik_cache_path = None
        if self._ik_cache_path is None or not self._ik_cache_path.is_file():
            return
        if not self._cache_scene_ok(self._ik_cache_path):
            self._cache_discard_stale(self._ik_cache_path, "ik.json")
            return
        try:
            text = self._ik_cache_path.read_text()
            # Format detection must be parse-based — JSONL lines also
            # start with "{". If the WHOLE text parses as one dict it's
            # either a single JSONL record ({"k":..,"v":..}) or the
            # legacy whole-dict format (migrate it); otherwise parse
            # line-by-line as JSONL.
            try:
                whole = json.loads(text)
            except Exception:
                whole = None
            if isinstance(whole, dict):
                if set(whole.keys()) == {"k", "v"}:
                    if self._ik_row_valid(whole.get("v")):
                        self._ik_rows_add(whole["k"], whole["v"])
                    return
                for k, v in whole.items():          # legacy whole-dict file
                    if self._ik_row_valid(v):
                        self._ik_rows_add(k, v)
                self._ik_cache_rewrite()  # migrate legacy → JSONL
                return
            lines = 0
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                lines += 1
                try:
                    rec = json.loads(line)
                    # A row without its tool pose predates the tolerance
                    # match (keys then carried the pose): dropped, solved
                    # once more, stored in the current shape.
                    if self._ik_row_valid(rec.get("v")):
                        self._ik_rows_add(rec["k"], rec["v"])
                except Exception:
                    continue  # torn/corrupt line — drop it
            self._cache_trim(self._ik_cache, self.CACHE_MAX_ROWS)
            live = sum(len(rows) for rows in self._ik_cache.values())
            # Compact when overwritten/dropped/evicted rows dominate.
            if lines > 100 and lines > 2 * live:
                self._ik_cache_rewrite()
        except Exception:
            self._ik_cache = {}  # unreadable file → start empty

    def _ik_cache_rewrite(self):
        """Atomically rewrite the whole file as compact JSONL."""
        try:
            tmp = self._ik_cache_path.with_suffix(".json.tmp")
            fp = self._scene_fp()
            stamp = (json.dumps({"__scene__": fp}) + "\n") if fp else ""
            tmp.write_text(stamp + "".join(
                json.dumps({"k": k, "v": v}, separators=(",", ":")) + "\n"
                for k, rows in self._ik_cache.items() for v in rows
            ))
            os.replace(tmp, self._ik_cache_path)
        except Exception:
            pass

    # ── scene-fingerprint cache guard ─────────────────────────────────
    # Both caches store solves keyed on world poses; ANY scene-geometry
    # change silently invalidates them. The first JSONL line stamps the
    # workspace's scene fingerprint; a mismatch (or a legacy unstamped
    # file) discards the cache instead of serving stale rows. Old
    # loaders skip the stamp line naturally (no "v" field).

    def _scene_fp(self):
        try:
            return getattr(self.workspace, "scene_fingerprint", None)
        except Exception:
            return None

    def _cache_scene_ok(self, path):
        """True when ``path`` is stamped with THIS scene's fingerprint.
        Unstamped or foreign-stamped files are stale."""
        fp = self._scene_fp()
        if fp is None:
            return True  # no fingerprint available — never discard on doubt
        try:
            for line in path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    return False
                return rec.get("__scene__") == fp
        except Exception:
            return False
        return False  # empty file — restamp

    def _cache_discard_stale(self, path, label):
        try:
            path.unlink()
            print(f"[cache] {label} discarded — scene changed since it was built")
        except Exception:
            pass

    def _cache_stamp(self, f):
        """Write the stamp line into a fresh cache file handle."""
        fp = self._scene_fp()
        if fp is not None:
            f.write(json.dumps({"__scene__": fp}) + "\n")

    def _ik_key(self, target_solid, target_anchor, target_offset, tool_solid,
                tool_anchor, tool_offset, base_distance, rail_step, rail_span,
                ref_joints, left_approach):
        """``(key, tool_pose)`` for one solve, or ``(None, None)`` (=
        don't cache). Only ref_joints-seeded solves are cacheable —
        without a fixed reference the answer depends on live joints.
        The tool's flange pose is NOT in the key: it is matched within
        IK_CACHE_TOOL_TOL against the rows stored under the key
        (_ik_cache_get), because a held item's pose carries the
        grasp's jitter and keyed exactly it never repeated."""
        if ref_joints is None:
            return None, None
        try:
            obj_w = target_solid.pose(anchor=target_anchor, offset=target_offset)
            tool_w = [0, 0, 0, 0, 0, 0]
            if tool_solid and tool_anchor:
                tool_w = tool_solid.pose(anchor=tool_anchor, in_frame=self.robot_flange, offset=tool_offset)
            base_w = (self.rail_base.pose(anchor="carriage") if self.has_rail
                      else self.robot_A0.pose())
            def r3(v):
                # +0.0 collapses -0.0 → 0.0; without it, json renders
                # "-0.0" vs "0.0" and physically identical poses mint
                # duplicate rows.
                return round(float(v), 3) + 0.0
            parts = (
                [r3(v) for v in obj_w]
                + [r3(v) for v in base_w]
                + [r3(v) for v in list(ref_joints)[:6]]
                + [None if base_distance is None else r3(base_distance),
                   r3(rail_step), int(rail_span),
                   bool(left_approach), bool(self.has_rail)]
            )
            return json.dumps(parts, separators=(",", ":")), [r3(v) for v in tool_w]
        except Exception:
            return None, None

    def _ik_cache_get(self, key, tw, cur, aux):
        """Return a full joint list for a validated hit, else None.
        The rows under ``key`` differ by tool pose; the one within
        IK_CACHE_TOOL_TOL of ``tw`` serves (newest first). The row
        stores arm (j0..j5) + rail only; all passthrough joints come
        from the LIVE ``cur`` — identical to what a fresh solve does.
        Validation re-checks the robot against ITSELF only (arm, tool and
        held item) — the same rule the solver uses, see check_collision.
        The bench is left out on purpose: at a station the gripper works
        inside the station's collision box."""
        rows = self._ik_cache.get(key) if self._ik_cache else None
        if not rows:
            return None
        for entry in reversed(rows):
            try:
                if not self._ik_tool_match(tw, entry["tw"]):
                    continue
                J = list(cur)
                for i in range(6):
                    J[i] = float(entry["arm"][i])
                if entry.get("rail") is not None:
                    J[aux] = float(entry["rail"])
                if len(self.check_collision([float(v) for v in J[:6]])) > 0:
                    return None  # hits itself with this tool / item — full solve
                self._cache_touch(self._ik_cache, key)
                return J
            except Exception:
                return None
        return None

    def _ik_cache_put(self, key, tw, J, aux, with_rail):
        """Store a solved row and append it to disk. Never raises.

        One JSONL line per solve — constant cost regardless of cache
        size, and the row is on disk the moment it solved (a kill
        loses nothing). A torn line from a power cut is dropped at the
        next load."""
        try:
            row = {
                "arm": [float(J[i]) for i in range(6)],
                "rail": float(J[aux]) if with_rail else None,
                "tw": [float(v) for v in tw],
            }
            self._ik_rows_add(key, row)
            self._cache_trim(self._ik_cache, self.CACHE_MAX_ROWS)
            if self._ik_cache_path is None:
                return  # no resolvable project folder — in-memory only
            _fresh = not self._ik_cache_path.is_file()
            with open(self._ik_cache_path, "a") as f:
                if _fresh:
                    self._cache_stamp(f)
                f.write(json.dumps({"k": key, "v": row}, separators=(",", ":")) + "\n")
        except Exception:
            pass  # read-only fs / race — keep the in-memory row, move on

    # ── Planned-path cache ──────────────────────────────────────────────
    # core/path.json (see the core-folder block above). NO exact keys
    # anywhere: every numeric input of a hop wobbles run-to-run — starts
    # by encoder flutter (~0.2°), goals by IK seeded from live joints,
    # tool boxes by attach offsets derived from live poses at pick — and
    # any quantization has bucket edges a wobbling value flaps across,
    # minting fresh entries forever. Rows hold GEOMETRY only — start,
    # goal, attached boxes, waypoints — matched by DISTANCE with
    # per-element tolerances, newest row first. A hit REPLAYS verbatim
    # (endpoints snapped to the live start / requested goal) with no
    # re-check: the scene's fixed collision boxes are the project's
    # contract — a path validated once at creation stays truthful as
    # long as the boxes do. Changed the boxes (or the bench)? Delete
    # core/path.json. Validation happens ONCE, at creation: the solve
    # itself, plus the decimation gate on the sparse polyline. The row
    # format is simple on purpose — hand-authored rows (teach a hop its
    # waypoints) are first-class, but note they replay unvalidated.
    # EVERY solved hop is stored — direct-connection segments and OMPL
    # detours alike: one solve pipeline, one record, one replay rule.

    # Per-joint metric weights for the sampling planner (j0..j5).
    # >1 = that joint is EXPENSIVE to move (the optimizer avoids it),
    # <1 = cheap (preferred for dodging). Big links straight, wrist
    # does the work. Part of the path-cache row context — changing
    # these retires every cached path.
    # j4 at parity (was 0.7): a subsidized wrist PITCH let sampling
    # noise survive optimization — visible tool wobble on paths that
    # needed no dodge (bench-observed). j5 roll stays the sole cheap
    # dodger: on the infinite wrist with a symmetric tcp its motion
    # barely moves the payload, so its wiggle is physically free.
    JOINT_WEIGHTS = [1.5, 1.5, 1.2, 1.0, 1.0, 0.5]
    CHAIN_CACHE_PT_TOL = 0.1     # deg / mm per joint: chain-cache fuzzy match
    # A chain's FIRST point is the live pose and its second is the
    # first solved knot. When the arm sits a hair off that knot, the
    # gap survives as a SLIVER first segment: a sub-degree leg with a
    # direction change, which the certifier reads as a tight corner
    # and slows the WHOLE chain for — measured 27% on the bench tool
    # mount (187 -> 136), and it flip-flopped run to run depending on
    # whether the live pose happened to land exactly on the knot.
    # Points closer than this merge before certification. The
    # commanded motion is untouched: callers send points[1:], so this
    # only governs the speed computation.
    # 0.25: a real arm settles up to ~0.1 deg off a commanded knot, so
    # the tolerance must clear that comfortably — while staying well
    # under the smallest LEGITIMATE segment in real chains (measured
    # across bench travel + tool-rack chains: min 1.06 deg, median
    # 3.56, nothing below 0.5). 4x margin on both sides.
    CHAIN_DEDUP_TOL = 0.25       # deg / mm per joint
    PATH_CACHE_START_TOL = 1.0   # deg (arm) / mm (rail) per joint
    PATH_CACHE_GOAL_TOL = 0.5    # deg / mm per joint
    PATH_CACHE_TOOL_TOL = 1.0    # mm / deg per tool-box element
    PATH_CACHE_MAX_ROWS = 10000  # oldest evicted first — sized for
                                 # large projects (thousands of distinct
                                 # slots); eviction only ever costs a
                                 # re-plan on a fold miss, never a wrong
                                 # path. Bounded on purpose: no cache
                                 # file may grow without limit
    # Light rows (~100-300 B: ik solves, traj profiles, book seams) get
    # a deep cap — an apc-scale campaign records ~5.4k book partners
    # alone, and eviction there costs re-learning passes. Fat rows keep
    # the tight cap: a fold row is a full waypoint chain (~2 KB), and a
    # fold miss rebuilds in ~50 ms — eviction is nearly free.
    CACHE_MAX_ROWS = 30000       # ik / traj / book (light rows)
    IK_CACHE_TOOL_TOL = 0.25     # mm / deg per tool-pose element: a held
                                 # item's flange pose carries the grasp's
                                 # jitter (apc bench: 16% of ik rows were
                                 # duplicates 0.05-0.15 mm apart)
    IK_CACHE_MAX_PER_KEY = 8     # tool poses per solve request
    BOOK_KEY_TOL = 0.05          # deg: two seams whose solved targets sit
                                 # this close are one seam (book_check's
                                 # own partner tolerance)
    FOLD_CACHE_MAX_ROWS = 10000  # fold (fat rows)
                                 # caches (keys, oldest evicted first) —
                                 # NOTHING in core/ grows without limit;
                                 # an evicted row only ever costs one
                                 # re-solve on the next recording run
    PATH_DECIMATE_EPS = 4.0      # deg/mm max deviation for waypoint decimation
                                 # (4: spreads travel knots so cont corners
                                 # grow — 2 clustered knots 11-15 apart and
                                 # corner-bound whole chains to ~55; every
                                 # straightened segment is still validated
                                 # against the collision envelope)
    PATH_CHECK_PADDING_MARGIN = 2.0  # mm — check envelope hysteresis vs the plan envelope

    @staticmethod
    def _decimate_path(path, eps, check=None):
        """Corner-aware decimation (Ramer-Douglas-Peucker in joint
        space): drop waypoints where the path runs straight, keep them
        where it bends. smove's spline then flows through sparse points
        in free space while staying pinned exactly where the path
        hugs obstacles — the bends are where the kept points cluster.

        ``check(two_point_segment) -> bool`` (the collision gate) is
        enforced PER SEGMENT: a straightened span must pass on its own,
        and one that fails splits at its max-deviation point so only
        its halves retry. Free-space travel collapses to its endpoints
        while spans that actually hug an obstacle keep dense samples —
        unlike a wholesale gate, one tight span near a station no
        longer condemns the entire hop to the dense polyline. Adjacent
        original points are never checked: they are the planner's own
        validated steps, the worst-case output equals the input."""
        if len(path) <= 2:
            return path
        pts = np.array(path, dtype=float)
        keep = np.zeros(len(pts), dtype=bool)
        keep[0] = keep[-1] = True
        stack = [(0, len(pts) - 1)]
        while stack:
            a, b = stack.pop()
            if b - a < 2:
                continue
            seg = pts[b] - pts[a]
            L2 = float(seg @ seg)
            best_d, best_i = -1.0, -1
            for i in range(a + 1, b):
                v = pts[i] - pts[a]
                t = max(0.0, min(1.0, (float(v @ seg) / L2) if L2 > 0 else 0.0))
                d = float(np.linalg.norm(v - t * seg))
                if d > best_d:
                    best_d, best_i = d, i
            if best_d > eps or (check is not None
                                and not check([[float(v) for v in pts[a]],
                                               [float(v) for v in pts[b]]])):
                keep[best_i] = True
                stack.append((a, best_i))
                stack.append((best_i, b))
        return [[float(v) for v in p] for p in pts[keep]]

    # Row format version of the plan-derived caches (path, fold). Bumped
    # when the rule that shapes a stored path changes, so rows built
    # under the old rule are dropped at load and solved once more
    # instead of replaying the old geometry forever: v2 = the monotone
    # rule (2026-09-23); v3 = the rule judged on the decimated polyline
    # (2026-09-23).
    PLAN_ROW_VERSION = 3

    @staticmethod
    def _path_row_valid(v):
        return (isinstance(v, dict)
                and isinstance(v.get("s"), list) and isinstance(v.get("g"), list)
                and isinstance(v.get("t"), list)
                and isinstance(v.get("p"), list) and len(v["p"]) >= 2
                and all(isinstance(p, list) for p in v["p"])
                and v.get("v") == Core.PLAN_ROW_VERSION)

    @staticmethod
    def _path_near(a, b, tol):
        return (len(a) == len(b)
                and all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b)))

    @staticmethod
    def _path_tool_sig(tool_boxes):
        """Flat numeric signature of the attached geometry, or None
        (= don't cache)."""
        try:
            return [
                [float(v) for v in list(box["pose"])] + [float(v) for v in list(box["scale"])]
                for box in tool_boxes
            ]
        except Exception:
            return None

    def _path_row_match(self, row, start, goal, sig):
        """Geometry-only matching: start, goal, attached boxes. Planner
        style, gravity, rail weight are NOT matched — revalidation runs
        under the QUERY's constraints, so a row that violates them fails
        the check and falls through to a fresh solve. (Consequence:
        after retuning planner knobs, delete core/path.json to stop
        old-style paths from serving.)"""
        try:
            if len(row["t"]) != len(sig) or not all(
                    self._path_near(a, b, self.PATH_CACHE_TOOL_TOL)
                    for a, b in zip(row["t"], sig)):
                return False
            if [round(float(v), 3) for v in row.get("w", [])] != \
                    [round(float(v), 3) for v in self.JOINT_WEIGHTS]:
                return False   # planned under a different metric — retire
            return (self._path_near(self._unheld(row["s"]), self._unheld(start), self.PATH_CACHE_START_TOL)
                    and self._path_near(self._unheld(row["g"]), self._unheld(goal), self.PATH_CACHE_GOAL_TOL))
        except Exception:
            return False

    def _path_rows_add(self, row):
        """Insert a row: replace the row whose full context it matches
        (within tolerances), else append. Bounded — oldest drops first."""
        rows = self._path_cache
        for i, r in enumerate(rows):
            if self._path_row_match(r, row["s"], row["g"], row["t"]):
                rows[i] = row
                return
        rows.append(row)
        if len(rows) > self.PATH_CACHE_MAX_ROWS:
            rows.pop(0)

    def _path_cache_init(self):
        """Resolve + load core/path.json (JSONL). Never raises."""
        self._path_cache = []
        try:
            d = self._core_dir()
            if d is not None:
                self._path_cache_path = d / "path.json"
        except Exception:
            self._path_cache_path = None
        if self._path_cache_path is None or not self._path_cache_path.is_file():
            return
        if not self._cache_scene_ok(self._path_cache_path):
            self._cache_discard_stale(self._path_cache_path, "path.json")
            return
        try:
            lines = 0
            for line in self._path_cache_path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                lines += 1
                try:
                    rec = json.loads(line)
                    if self._path_row_valid(rec.get("v")):
                        self._path_rows_add(rec["v"])
                except Exception:
                    continue  # torn/corrupt/legacy line — drop it
            # Compact when replaced/dropped rows dominate the file.
            if lines > 50 and lines > 2 * len(self._path_cache):
                tmp = self._path_cache_path.with_suffix(".json.tmp")
                fp = self._scene_fp()
                stamp = (json.dumps({"__scene__": fp}) + "\n") if fp else ""
                tmp.write_text(stamp + "".join(
                    json.dumps({"v": row}, separators=(",", ":")) + "\n"
                    for row in self._path_cache
                ))
                os.replace(tmp, self._path_cache_path)
        except Exception:
            self._path_cache = []  # unreadable file → start empty

    def _path_cache_get(self, start, goal, sig):
        """Return a cached path (endpoints snapped to the live start /
        requested goal), else None. Newest rows win. No re-check — see
        the block comment: validation is a creation-time event."""
        for row in reversed(self._path_cache or []):
            try:
                if not self._path_row_match(row, start, goal, sig):
                    continue
                p = self._hold([[float(v) for v in w] for w in row["p"]], start)
                p[0] = [float(v) for v in start]
                p[-1] = [float(v) for v in goal]
                # Least-recently-used: the hit becomes the newest row.
                self._path_cache.remove(row)
                self._path_cache.append(row)
                return p
            except Exception:
                continue
        return None

    def _path_cache_put(self, start, goal, sig, path):
        """Store a solved hop and append it to disk. Never raises."""
        try:
            row = {
                "s": [round(float(v), 3) for v in start],
                "g": [round(float(v), 3) for v in goal],
                "w": [round(float(v), 3) for v in self.JOINT_WEIGHTS],
                "t": [[round(float(v), 3) for v in b] for b in sig],
                "p": [[round(float(v), 3) for v in p] for p in path],
                "v": self.PLAN_ROW_VERSION,
            }
            self._path_rows_add(row)
            if self._path_cache_path is None:
                return  # no resolvable project folder — in-memory only
            _fresh = not self._path_cache_path.is_file()
            with open(self._path_cache_path, "a") as f:
                if _fresh:
                    self._cache_stamp(f)
                f.write(json.dumps({"v": row}, separators=(",", ":")) + "\n")
        except Exception:
            pass

    # ── fold cache (core/fold.json) ─────────────────────────────────
    # The fold pipeline (recipe._move_along_path: first-point IK, path
    # plan, remaining approach solves, j5 pin, tail splice, corner
    # blending — the ~0.2-0.5 s a verb "thinks" before its travel
    # starts) is a deterministic function of its REQUEST: target
    # identity + offsets, tool + tool pose, planner mode and kwargs,
    # blend radius, joint weights, the calibration state and the held
    # tail's identity — plus the live start pose. Same request, same
    # start → the same finished chain. Rows therefore store the FULL
    # fold product (post-pin, post-splice, post-blend) and a hit hands
    # it straight to certify (traj.json) — path.json's contract, one
    # level up: validated ONCE at creation, replayed verbatim with the
    # start snapped to the live pose, no re-check (the scene's fixed
    # collision boxes are the project's contract; the scene stamp
    # retires the file, the calibration signature inside the key
    # retires rows on recalibration, and retuned planner knobs mean
    # delete core/fold.json — same rule as path.json). Starts are
    # matched fuzzily (PATH_CACHE_START_TOL — encoder flutter) with
    # j5 re-carried by whole turns (the traj-cache rule), so a wound
    # wrist replays the same fold. Row invariant: p[-1] is the fold's
    # solved final target — the recipe's book_note/book_check run on it
    # exactly as they would on the fresh solve.
    #
    # DECLARED vs MEASURED — the cache contract, made structural. The
    # key holds DECLARED inputs only (anchors, offsets, settings: the
    # same numbers every run). Every input READ from the robot is a
    # MEASURED value, carries noise, and is never keyed: it travels in
    # the ``measured`` dict, one entry per name in FOLD_MEASURED, and a
    # row serves only when each entry matches within its tolerance.
    # put/get REFUSE a measured dict whose names differ from the table
    # (ValueError): a new noisy input cannot reach the cache without
    # being declared here with its tolerance. Why each entry exists:
    #   tool_pose — a held item sits 0.05-0.15 mm differently in the
    #     gripper every grab (apc bench, 2026-09-23: 1614 keys split);
    #   pin — "keep" pins the wrist at its live reading (bna bench,
    #     2026-09-23: 65.555 vs 65.544, 27 decapper folds re-solved).
    # The live start pose is the third measured input; it stays the
    # row's p[0] (the replay snaps onto it) and is matched with the
    # turn-carry rule above.

    FOLD_CACHE_MAX_PER_KEY = 8   # starts per request (prior stations vary)
    FOLD_MEASURED = {
        # name: (kind, tolerance) — "vec": per element, mm / deg;
        # "angle": one wrist angle or None, compared on the circle, deg.
        "tool_pose": ("vec", 0.25),
        "pin":       ("angle", 0.1),
    }

    @staticmethod
    def _fold_row_valid(v):
        return (isinstance(v, dict) and isinstance(v.get("p"), list)
                and len(v["p"]) >= 2
                and all(isinstance(q, list) and len(q) == len(v["p"][0])
                        for q in v["p"])
                and isinstance(v.get("m"), dict)
                and set(v["m"]) == set(Core.FOLD_MEASURED)
                and v.get("v") == Core.PLAN_ROW_VERSION)

    def _fold_cache_init(self):
        """Resolve + load core/fold.json (JSONL). Never raises."""
        self._fold_cache = {}
        try:
            d = self._core_dir()
            if d is not None:
                self._fold_cache_path = d / "fold.json"
        except Exception:
            self._fold_cache_path = None
        if self._fold_cache_path is None or not self._fold_cache_path.is_file():
            return
        if not self._cache_scene_ok(self._fold_cache_path):
            self._cache_discard_stale(self._fold_cache_path, "fold.json")
            return
        try:
            lines = 0
            live = 0
            for line in self._fold_cache_path.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                lines += 1
                try:
                    rec = json.loads(line)
                    if (isinstance(rec, dict) and isinstance(rec.get("k"), str)
                            and self._fold_row_valid(rec.get("v"))):
                        self._fold_rows_add(rec["k"], rec["v"])
                except Exception:
                    continue  # torn tail line
            live = sum(len(rows) for rows in self._fold_cache.values())
            # Compact when replaced/dropped rows dominate the file.
            if lines > 50 and lines > 2 * live:
                tmp = self._fold_cache_path.with_suffix(".json.tmp")
                fp = self._scene_fp()
                stamp = (json.dumps({"__scene__": fp}) + "\n") if fp else ""
                tmp.write_text(stamp + "".join(
                    json.dumps({"k": k, "v": row}, separators=(",", ":")) + "\n"
                    for k, rows in self._fold_cache.items() for row in rows
                ))
                os.replace(tmp, self._fold_cache_path)
        except Exception:
            self._fold_cache = {}  # unreadable file → start empty

    def _fold_start_shift(self, start, s0):
        """Whole-turn j5 shift that maps a stored start onto the live
        winding (0.0 when j5 is finite)."""
        if self.j5_infinite and len(s0) > 5:
            return 360.0 * round((float(start[5]) - float(s0[5])) / 360.0)
        return 0.0

    def _fold_start_match(self, start, s0, shift):
        return (len(start) == len(s0)
                and all(abs(float(a) - (float(b) + (shift if i == 5 else 0.0)))
                        <= self.PATH_CACHE_START_TOL
                        for i, (a, b) in enumerate(zip(self._unheld(start), self._unheld(s0)))))

    def _fold_measured_norm(self, measured):
        """The measured dict as stored: every declared name present and
        nothing else (ValueError otherwise — see FOLD_MEASURED), vectors
        rounded, angles wrapped to one turn."""
        if set(measured) != set(self.FOLD_MEASURED):
            raise ValueError(f"fold cache: measured inputs {sorted(measured)} != "
                             f"declared {sorted(self.FOLD_MEASURED)}")
        out = {}
        for name, (kind, _tol) in self.FOLD_MEASURED.items():
            v = measured[name]
            if kind == "vec":
                out[name] = [round(float(x), 3) + 0.0 for x in v]
            else:
                out[name] = None if v is None else round(self._wrap180(v), 3) + 0.0
        return out

    def _fold_measured_match(self, m, m0):
        """Every declared measured input within its tolerance."""
        for name, (kind, tol) in self.FOLD_MEASURED.items():
            a, b = m[name], m0[name]
            if kind == "vec":
                if len(a) != len(b) or any(abs(x - y) > tol for x, y in zip(a, b)):
                    return False
            else:
                if a is None or b is None:
                    if not (a is None and b is None):
                        return False
                    continue
                d = abs(a - b) % 360.0
                if min(d, 360.0 - d) > tol:
                    return False
        return True

    def _fold_rows_add(self, key, row):
        """Insert a row under its request key: replace the row whose
        start AND tool pose it matches (the same tolerances the lookup
        uses), else append. Bounded per key — oldest drops first."""
        rows = self._fold_cache.setdefault(key, [])
        s = row["p"][0]
        for i, r in enumerate(rows):
            s0 = r["p"][0]
            if (self._fold_start_match(s, s0, self._fold_start_shift(s, s0))
                    and self._fold_measured_match(row["m"], r["m"])):
                rows[i] = row
                return
        rows.append(row)
        if len(rows) > self.FOLD_CACHE_MAX_PER_KEY:
            rows.pop(0)
        self._cache_trim(self._fold_cache, self.FOLD_CACHE_MAX_ROWS)

    def fold_cache_get(self, key, start, measured):
        """Return the stored fold for this DECLARED request key whose
        live start and MEASURED inputs match (see FOLD_MEASURED) — j5
        re-carried onto the live winding, start snapped to ``start`` —
        or None. Newest rows win. No re-check: validation is a
        creation-time event (see the block comment)."""
        m = self._fold_measured_norm(measured)
        if self._fold_cache is None:
            self._fold_cache_init()
        rows = self._fold_cache.get(key)
        if not rows:
            return None
        start = [float(v) for v in start]
        for row in reversed(rows):
            try:
                p = row["p"]
                if not self._fold_measured_match(m, row["m"]):
                    continue
                shift = self._fold_start_shift(start, p[0])
                if not self._fold_start_match(start, p[0], shift):
                    continue
                out = self._hold([[float(v) for v in q] for q in p], start)
                if shift:
                    for q in out:
                        q[5] += shift
                out[0] = list(start)
                self._cache_touch(self._fold_cache, key)
                return out
            except Exception:
                continue
        return None

    def fold_cache_put(self, key, points, measured):
        """Store a finished fold and append it to disk. Never raises on
        I/O; a measured dict that does not match FOLD_MEASURED raises
        ValueError (a programming error, never swallowed)."""
        m = self._fold_measured_norm(measured)
        try:
            row = {"p": [[round(float(v), 3) for v in q] for q in points], "m": m,
                   "v": self.PLAN_ROW_VERSION}
            if not self._fold_row_valid(row):
                return
            if self._fold_cache is None:
                self._fold_cache_init()
            self._fold_rows_add(key, row)
            if self._fold_cache_path is None:
                return  # no resolvable project folder — in-memory only
            _fresh = not self._fold_cache_path.is_file()
            with open(self._fold_cache_path, "a") as f:
                if _fresh:
                    self._cache_stamp(f)
                f.write(json.dumps({"k": key, "v": row},
                                   separators=(",", ":")) + "\n")
        except Exception:
            pass

    # ── deferred motion tail — cross-verb continuous motion ──────────
    # docs/motion-guide.md §12, phase 1. A verb's LAST exit group can be
    # deposited here instead of executed; the next verb's fold consumes
    # it into one fused chain, and every other motion path flushes it
    # (executes it to today's stop) first. While a tail is held,
    # ``_live_joints`` answers with its endpoint — the FRONTIER — so IK
    # references, j5 unwrapping and motion_plan all reason from where
    # the robot WILL be, never from the stale live pose.

    def _live_joints(self):
        """Where the robot was SENT — the ONE base of every motion
        build: IK references, j5 unwrapping, wrist pins, path starts and
        every target taken relative to "here" (up 30 mm off the tool's
        own pose, a turn of j5, the aux axes left where they are). A held
        tail's endpoint (the frontier — where the robot will be), else
        the controller's commanded position — exact, the same every run —
        when it reports one (firmware 312 and newer, the simulator). A
        controller before 312 cannot: its joint reading is used.

        Not the joint reading: it trails the command and carries encoder
        noise, and every target built off it carries the noise into the
        cache keys. Bench, falcon: the decapper's lift after a cap was
        solved off the reading, moved 0.03 deg / 0.09 mm run to run, and
        the travel it joined was re-planned every run. The reading stays
        for what is shown (update_pose, the viewer)."""
        if self._motion_tail is not None:
            return list(self._motion_tail["points"][-1])
        if self.robot_api.reports_commanded():
            return [float(v) for v in self.robot_api.commanded_joint()]
        return [float(v) for v in self.robot_api.joint()]

    @contextmanager
    def tree_at_reference(self):
        """The scene tree posed at ``_live_joints()`` for the block —
        for IK targets taken off the tool's own pose ("tcp + offset"),
        which the tree otherwise gives at the joint reading. The scene
        lock is held throughout, so the viewer neither draws nor
        re-poses the tree in between; the tree is back at the joints it
        was posed at on exit. Yields the reference joints. Solve inside,
        move outside: no motion is commanded under the lock."""
        ref = self._live_joints()
        with self.workspace._scene_lock:
            prev = None if self._last_joints is None else list(self._last_joints)
            self._pose_tree(ref)
            self._tree_pinned = True
            try:
                yield ref
            finally:
                self._tree_pinned = False
                if prev is not None:
                    self._pose_tree(prev)

    # ── held axes ───────────────────────────────────────────────────
    # A robot motion moves j0..j5 and the rail. Every other auxiliary
    # axis (j7) is HELD: no planned motion moves it — every point of a
    # path, chain or trajectory carries the start's value — and no cache
    # keys or matches on it. Two helpers, one rule: _unheld is what a
    # cache sees of a point, _hold is what a planned motion sends.

    def _held_axes(self, n):
        """Indices among a point's ``n`` that no robot motion moves."""
        return [i for i in range(6, n) if i != self.rail_cfg["axis"]]

    def _unheld(self, q):
        """A point as every cache sees it: held axes at 0."""
        q = list(q)
        for i in self._held_axes(len(q)):
            q[i] = 0.0
        return q

    def _hold(self, points, start):
        """Copies of ``points`` carrying ``start``'s held axes."""
        out = [list(q) for q in points]
        for q in out:
            for i in self._held_axes(min(len(q), len(start))):
                q[i] = float(start[i])
        return out

    def wire_context(self, tag):
        """Open a wire-attribution context: every robot_journal row
        until the next call carries this id + tag (e.g. 37 /
        "Rack.pick(A1)"), and the recipes put the same vid on their
        fusion-journal verb line — one join key across both files.
        Returns the id."""
        self._wire_seq = getattr(self, "_wire_seq", 0) + 1
        self._wire_ctx = {"vid": self._wire_seq, "tag": str(tag)}
        return self._wire_seq

    @staticmethod
    def _wire_safe(v):
        """JSON-safe, compact form of a wire value: floats to 4
        decimals (0.0001 deg — beyond encoder resolution), anything
        exotic stringified."""
        _r = Core._wire_safe
        if isinstance(v, bool):
            return v
        if isinstance(v, float):
            return round(v, 4)
        if isinstance(v, (list, tuple)):
            return [_r(x) for x in v]
        if isinstance(v, dict):
            return {str(k2): _r(v2) for k2, v2 in v.items()}
        if isinstance(v, (int, str)) or v is None:
            return v
        return str(v)

    # The open run's robot.jsonl — class state, shared by every Core: the
    # run folder is one per run, not per robot. ``_robot_run_dir`` is the
    # folder the journal belongs to (None = no run open).
    _robot_run_lock = threading.Lock()
    _robot_run_dir = None
    _robot_run_j = None

    def _core_journal(self, name, max_bytes):
        """The core folder's journal ``name`` (workspace/journal.py: capped,
        rotated to .old on write), or None without a core folder."""
        d = self._core_dir()
        return None if d is None else Journal.at(d / name, max_bytes)

    def _robot_log_write(self, rec):
        """Append one row to core/robot_log.jsonl — the station's rolling
        journal, written run or not, capped at ROBOT_LOG_BYTES (the oldest
        rows go to .old, then away). While a run is open the same row also
        goes to the run's own log/<stamp>/robot.jsonl
        (``_robot_run_write``). Never raises, never blocks."""
        try:
            line = json.dumps(rec, separators=(",", ":")) + "\n"
        except Exception:
            return
        self._robot_run_write(line)
        j = self._core_journal("robot_log.jsonl", ROBOT_LOG_BYTES)
        if j is not None:
            j.write(line)

    def _robot_error_write(self, rec):
        """Append one row to core/robot_errors.jsonl — ONLY what went
        wrong between the platform and the robot: a negative motion
        return, a raised call, a controller alarm broadcast (which motor,
        err0..err7). Errors are rare, so ROBOT_ERRORS_BYTES holds months
        of them where robot_log.jsonl rolls over within days; ``run``
        names the run folder whose robot.jsonl has the full context.
        Never raises."""
        try:
            rec = dict(rec)
            stamp = getattr(getattr(self.workspace, "rt", None), "run_stamp", None)
            if getattr(getattr(self.workspace, "rt", None), "run_log_dir", None) and stamp:
                rec["run"] = stamp
            rec["robot"] = self.name
            j = self._core_journal("robot_errors.jsonl", ROBOT_ERRORS_BYTES)
            if j is not None:
                j.write(rec)
        except Exception:
            pass

    def _robot_alarm(self, alarm):
        """RobotStation.on_alarm listener: the controller's alarm
        broadcast, verbatim. ``expected`` marks one raised inside an
        expect_alarms window (stall homing trips the alarm on purpose):
        it stays in the wire journal and out of the errors journal and
        the console. Never raises."""
        try:
            rec = {"ts": round(alarm.get("time", time.time()), 3), "ev": "alarm",
                   "msg": self._wire_safe(alarm.get("msg") or {})}
            if alarm.get("expected"):
                rec["expected"] = True
            self._robot_log_write(rec)
            if alarm.get("expected"):
                return
            print(f"[robot] {self.name}: controller alarm "
                  f"{json.dumps(rec['msg'], separators=(',', ':'))}", flush=True)
            self.workspace.rt.episode.robot_stopped("alarm", rec["ts"], "Robot alarm", robot=self.name, alarm=rec["msg"])
            self._robot_error_write(rec)
        except Exception:
            pass

    def joint_at(self, t):
        """The 8 joints at ``t`` (time.time(), the last 30 s) — the robot's
        own (RobotStation.joint_at), or in simulation the simulated arm's
        as they are now. None when unknown. No I/O."""
        if self._simulation_mode:
            return [float(v) for v in self.robot_api.joint()]
        return self.dorna.joint_at(t)

    def _robot_run_write(self, line):
        """The run's copy of a robot_log line: log/<stamp>/robot.jsonl
        while ``rt.run_log_dir`` names an open run, nothing otherwise —
        capped at RUN_ROBOT_BYTES like every journal (a days-long run
        keeps its newest rows). The journal is opened on the run's first
        line and closed on the first line after the run ended. Never
        raises."""
        try:
            d = self.workspace.rt.run_log_dir
        except Exception:
            d = None
        with Core._robot_run_lock:
            if d != Core._robot_run_dir:
                if Core._robot_run_j is not None:
                    Core._robot_run_j.close()
                Core._robot_run_dir = d
                Core._robot_run_j = None
                if d:
                    try:
                        from workspace.project_dirs import hand_back
                        os.makedirs(d, exist_ok=True)
                        hand_back(d)
                    except Exception:
                        pass
                    Core._robot_run_j = Journal(os.path.join(d, "robot.jsonl"),
                                                RUN_ROBOT_BYTES)
            j = Core._robot_run_j
        if j is not None:
            j.write(line)

    def robot_journal(self, cmd, args, kwargs):
        """One JSONL line per command handed to the robot api
        (core/robot_log.jsonl) — the EXACT wire truth, written at the
        J5WindingGuard gate so every motion primitive and every pin
        write is captured no matter which layer issued it, sim and
        real alike (rows carry sim:true in sim mode). Returns the
        row's ``cid`` — robot_result pairs the api's RESPONSE (or
        exception) to it, so an error is one grep from the command
        that caused it and, via ``vid``, from the verb it belonged
        to. Always on, never raises."""
        try:
            self._wire_cmd_seq = getattr(self, "_wire_cmd_seq", 0) + 1
            cid = self._wire_cmd_seq
            rec = {"ts": round(time.time(), 3), "cid": cid,
                   "cmd": str(cmd)}
            ctx = getattr(self, "_wire_ctx", None)
            if ctx is not None:
                rec["vid"] = ctx["vid"]
                rec["tag"] = ctx["tag"]
            if self._simulation_mode:
                rec["sim"] = True
            if args:
                rec["a"] = self._wire_safe(list(args))
            if kwargs:
                rec["k"] = self._wire_safe(kwargs)
            self._robot_log_write(rec)
            # In flight until robot_result pops it: an error row then
            # carries the exact command that failed.
            self._wire_open[cid] = rec
            return cid
        except Exception:
            return None

    def robot_result(self, cid, cmd, ret=None, err=None, ms=None):
        """The paired response row: what the api returned for command
        ``cid`` (or the exception it raised) and how long the call
        blocked. Written when the call returns — for motions that is
        motion end. Never raises."""
        try:
            rec = {"ts": round(time.time(), 3), "cid": cid,
                   "cmd": str(cmd), "ev": "ret"}
            if ms is not None:
                rec["ms"] = int(ms)
            if err is not None:
                rec["err"] = str(err)
            elif ret is not None:
                rec["ret"] = self._wire_safe(ret)
            self._robot_log_write(rec)
            sent = self._wire_open.pop(cid, None)
            failed = err is not None or (
                isinstance(ret, (int, float)) and not isinstance(ret, bool) and ret < 0)
            if failed:
                if sent is not None:
                    rec["sent"] = sent
                self._robot_error_write(rec)
        except Exception:
            pass

    def fusion_journal(self, ev, **fields):
        """One JSONL line per fusion decision (core/fusion_log.jsonl):
        hold / merge / flush / record / learn / mismatch / classic —
        plus the IO timeline (io_fire / io_join / io_fail from the
        recipes' output chains), so one file answers both "did the
        seam fuse" and "did the gripper IO overlap the motion".
        THE diagnosis surface for replay fusion — the console prints
        are transient, this file is not. Always on, never raises,
        never blocks."""
        try:
            # Per-run tallies for the end-of-run summary line
            # (fusion_summary) — this is the single chokepoint every
            # fusion decision already passes through.
            c = getattr(self, "_fusion_counts", None)
            if c is not None:
                if ev == "merge":
                    c["merged"] += 1
                elif ev == "record":
                    c["recorded"] += 1
                elif ev == "flush" and "mismatch" in str(fields.get("reason", "")):
                    c["mismatched"] += 1
            rec = {"ts": round(time.time(), 3), "ev": str(ev)}
            rec.update({k: v for k, v in fields.items() if v is not None})
            j = self._core_journal("fusion_log.jsonl", FUSION_LOG_BYTES)
            if j is not None:
                j.write(rec)
        except Exception:
            pass

    def tail_deposit(self, tail):
        """Hold a solved tail: dict with ``points`` (joint waypoints,
        [0] = the live pose), ``motion_class``, ``tool_pose``,
        ``owner``, ``flush_fn`` (executes the tail exactly as the verb
        would have), ``owners`` = whose motion it is: [(leaf, the leg's
        last point), ...], the action holding it when not given. An
        already-held tail is flushed first — never two."""
        tail.setdefault("owners", [(recovery.owner(), tail["points"][-1])])
        with self._tail_lock:
            self.tail_flush(reason="replaced by next hold")
            self._motion_tail = tail
            self._tail_claim = None
            self._tail_lock.notify_all()
        print(f"[fusion] hold: {tail.get('owner')} "
              f"({len(tail.get('points', [])) - 1} leg(s))")
        self.fusion_journal("hold", owner=tail.get("owner"),
                            legs=len(tail.get("points", [])) - 1)

    def tail_peek(self):
        """The held tail, for a fold that may splice it — and a CLAIM
        on it: until this thread consumes or flushes it, a flush from
        any other thread waits. None when nothing is held."""
        with self._tail_lock:
            t = self._motion_tail
            if t is not None:
                self._tail_claim = threading.get_ident()
            return t

    def tail_consume(self):
        """Take the held tail — the caller now owns its execution."""
        with self._tail_lock:
            t = self._motion_tail
            self._motion_tail = None
            self._tail_claim = None
            self._tail_lock.notify_all()
            return t

    def tail_flush(self, reason="", disarm=True, only_owner=None):
        """Execute the held tail to its normal stop, if any. The record
        is dropped BEFORE the closure runs: a flush aborted by a kill
        or pause must not retry a half-executed tail. A tail whose
        deposit pose no longer matches the live robot (a kill + jog,
        any out-of-band motion) is DROPPED loudly instead of executed —
        replaying it from somewhere else would jump.

        ``only_owner``: a flush from a thread that does NOT drive the
        robot (a station's own worker — the shaker's toggle, a rest)
        may only clear a tail that hangs at ITS station (owner == its
        recipe class), the robot standing in its way; any other tail
        is the robot thread's to merge, and is left alone with a
        journal line. Such a flush never disarms a pending recording.
        If the robot thread has CLAIMED the tail (peeked it for a
        splice), the flush waits for that splice to consume or flush
        it instead of running the same exit a second time."""
        with self._tail_lock:
            if only_owner is not None:
                t = self._motion_tail
                if t is None:
                    return
                if t.get("owner") != only_owner:
                    self.fusion_journal("settle-skip", owner=t.get("owner"),
                                        reason=reason, station=only_owner)
                    return
                deadline = time.time() + 30.0
                while (self._motion_tail is t and self._tail_claim is not None
                       and self._tail_claim != threading.get_ident()):
                    if not any(th.ident == self._tail_claim for th in threading.enumerate()):
                        self._tail_claim = None      # the claimant died mid-fold: stale claim
                        break
                    left = deadline - time.time()
                    if left <= 0:
                        print(f"[fusion] flush({reason}): tail claimed by the robot "
                              f"thread for 30 s — leaving it")
                        self.fusion_journal("settle-skip", owner=t.get("owner"),
                                            reason=reason, station=only_owner,
                                            claimed=True)
                        return
                    self._tail_lock.wait(min(left, 0.2))
                if self._motion_tail is not t:
                    return                 # the robot thread took it
            # Replay fusion: a barrier cancels any pending seam recording
            # (disarm=False is passed ONLY by the recipes' pre-merge
            # settle calls, which are not barriers — real motion that
            # can't merge disarms at the robot-api gate instead). A HELD
            # tail that flushes is behaviorally classic — its records are
            # KEPT: with multi-partner records, this occurrence simply
            # wasn't one of the seam's proven futures (the mismatch site
            # learns the new future separately, book_learn).
            if disarm and only_owner is None:
                self._book_pending = None
                self._book_pending_points = None
            t = self.tail_consume()
            if t is None:
                return
            try:
                live = list(self.robot_api.joint())
                if any(abs(float(a) - float(b)) > 1.0
                       for a, b in zip(live, t["points"][0])):
                    print(f"[fusion] held tail from {t.get('owner')} dropped — "
                          f"robot moved since deposit; executing it would jump")
                    self.fusion_journal("dropped", owner=t.get("owner"),
                                        reason="robot moved since deposit")
                    return
            except Exception:
                pass
            print(f"[fusion] flush({reason or 'barrier'}): {t.get('owner')} "
                  f"runs to its stop")
            self.fusion_journal("flush", owner=t.get("owner"),
                                reason=reason or "barrier")
            with recovery.owned_by(t["owners"][0][0]):
                t["flush_fn"]()

    def _chain_cache_init(self):
        """Load core/traj.json — same JSONL + scene-stamp machinery as
        ik.json. Never raises."""
        self._chain_cache = {}
        self._chain_index = {}       # bucket -> keys (see _chain_bucket)
        try:
            d = self._core_dir()
            if d is not None:
                self._chain_cache_path = d / "traj.json"
        except Exception:
            self._chain_cache_path = None
        if self._chain_cache_path is None or not self._chain_cache_path.is_file():
            return
        if not self._cache_scene_ok(self._chain_cache_path):
            self._cache_discard_stale(self._chain_cache_path, "traj.json")
            return
        try:
            lines = 0
            for line in self._chain_cache_path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                lines += 1
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict) and "k" in rec and "v" in rec:
                        self._chain_cache[rec["k"]] = rec["v"]
                except Exception:
                    continue  # torn tail line
            self._cache_trim(self._chain_cache, self.CACHE_MAX_ROWS)
            for k in self._chain_cache:
                self._chain_index_add(k)
            # Compact when overwritten/evicted rows dominate the file —
            # same rule as ik/path/fold, so the FILE is bounded too.
            if lines > 100 and lines > 2 * len(self._chain_cache):
                tmp = self._chain_cache_path.with_suffix(".json.tmp")
                fp = self._scene_fp()
                stamp = (json.dumps({"__scene__": fp}) + "\n") if fp else ""
                tmp.write_text(stamp + "".join(
                    json.dumps({"k": k, "v": v}, separators=(",", ":")) + "\n"
                    for k, v in self._chain_cache.items()
                ))
                os.replace(tmp, self._chain_cache_path)
        except Exception:
            self._chain_cache = {}
            self._chain_index = {}

    def _chain_j5_turns(self, pts):
        """The chain's j5 turn carry (from its start point) — keys are
        canonical so a wound wrist replays the same chain regardless of
        how many turns it has accumulated; retrieval re-carries."""
        try:
            if self.j5_infinite and len(pts[0]) > 5:
                s5 = float(pts[0][5])
                return round((s5 - self._wrap180(s5)) / 360.0)
        except Exception:
            pass
        return 0

    def _chain_key(self, pts, vel, accel, jerk, corner_cap, padding, sig, turns, label):
        # + 0.0 everywhere: -0.0 and 0.0 are one number and two JSON
        # strings; an unnormalised key (and its bucket) split on it.
        kp = []
        for q in pts:
            q = [round(float(v), 3) + 0.0 for v in self._unheld(q)]
            if turns and len(q) > 5:
                q[5] = round(q[5] - 360.0 * turns, 3) + 0.0
            kp.append(q)
        return json.dumps([
            label,   # the chain's point SPACE (cjmove: joints, clmove: xyzj)
            kp,
            round(float(vel), 3) + 0.0, round(float(accel), 3) + 0.0, round(float(jerk), 3) + 0.0,
            round(float(corner_cap), 3) + 0.0,
            -1 if padding is None else round(float(padding), 3) + 0.0,
            sig,
        ], separators=(",", ":"))

    def _chain_get(self, key):
        """Exact row, else the bucket's fuzzy match; a hit is touched
        (least-recently-used eviction)."""
        row = self._chain_cache.get(key)
        if row is not None:
            self._cache_touch(self._chain_cache, key)
            return row
        return self._chain_fuzzy_get(key)

    @staticmethod
    def _chain_bucket(parts):
        """The chain-cache BUCKET of a parsed key: everything but the
        chain's head point. Only the head is ever noisy (it is the live
        encoder reading; every other knot is a solve or a replayed row,
        exact to the 3rd decimal), so rows that can fuzzy-match a key
        all share its bucket. A sha1 so the index costs nothing beyond
        a short string per row."""
        return hashlib.sha1(json.dumps(
            [parts[0], parts[1][1:]] + list(parts[2:]),
            separators=(",", ":")).encode()).hexdigest()

    def _chain_index_add(self, key, parts=None):
        """Index a chain-cache key under its bucket (parsed once)."""
        try:
            if parts is None:
                parts = json.loads(key)
            self._chain_index.setdefault(self._chain_bucket(parts), []).append(key)
        except Exception:
            pass

    def _chain_fuzzy_get(self, key):
        """Tolerance fallback for the chain cache. The exact JSON key
        misses whenever the chain's FIRST point is live encoders —
        noise at the 3rd decimal flips the key every bench run and the
        chain re-certifies for ~1-2 s (the motion book's encoder
        lesson, resurfacing here). A row with identical non-point
        context whose points all sit within CHAIN_CACHE_PT_TOL is the
        same physical chain — replay it, and never mint a near-dup
        row for it.

        Looks only at the key's bucket (``_chain_bucket``): a handful
        of rows, parsed as they are visited. Scanning and parsing the
        whole cache instead cost ~150 ms per cached certify on the Pi
        (bench, run 1: the whole of a warm verb's "thinking" time),
        because on a real robot the head never matches exactly and
        every cached certify came through here. Keys evicted by the
        row cap fall out of the index as they are met."""
        try:
            want = json.loads(key)
            wpts = want[1]
            keys = self._chain_index.get(self._chain_bucket(want), [])
            for k2 in list(keys):
                row = self._chain_cache.get(k2)
                if row is None:
                    keys.remove(k2)          # evicted since it was indexed
                    continue
                if k2 == key:
                    continue
                try:
                    have = json.loads(k2)
                except Exception:
                    continue
                hpts = have[1]
                if len(hpts) != len(wpts):
                    continue
                if all(len(a) == len(b)
                       and max(abs(x - y) for x, y in zip(a, b)) <= self.CHAIN_CACHE_PT_TOL
                       for a, b in zip(wpts, hpts)):
                    self._cache_touch(self._chain_cache, k2)
                    return row
        except Exception:
            pass
        return None

    def _chain_cache_put(self, key, pts, vajs, corners, stops, extra=None):
        try:
            row = {
                "p": [[round(float(v), 4) for v in q] for q in pts],
                "vaj": [[round(float(v), 4) for v in q] for q in vajs],
                "c": [round(float(v), 4) for v in corners],
                "s": [bool(v) for v in stops],
            }
            if extra:
                row.update(extra)
            if key not in self._chain_cache:
                self._chain_index_add(key)
            self._chain_cache[key] = row
            self._cache_trim(self._chain_cache, self.CACHE_MAX_ROWS)
            if self._chain_cache_path is None:
                return
            _fresh = not self._chain_cache_path.is_file()
            with open(self._chain_cache_path, "a") as f:
                if _fresh:
                    self._cache_stamp(f)
                f.write(json.dumps({"k": key, "v": row}, separators=(",", ":")) + "\n")
        except Exception:
            pass

    # ── Motion book (replay fusion) ─────────────────────────────────
    # docs/internal/replay-fusion-plan.md. All points in keys and
    # signatures are stored canonical-j5 (per-point wrap180) so a
    # wound wrist replays the same book regardless of accumulated
    # turns — same rule as the traj cache.

    def _book_init(self):
        """Load core/motion_book.json — JSONL; a row with v=None is a
        tombstone (last wins). Never raises.

        NOT scene-stamped, unlike ik/path/traj/fold. Those caches hold
        geometry, so a scene edit makes them wrong. The book holds no
        geometry: a record says "after this seam the next motion is an
        smove to target e", and both the seam key and e are SOLVED
        targets. A station that moved re-keys itself (no match, classic,
        re-record); a future that changed is caught by book_check
        (flush classic, learn). Stamping it only threw away every
        proven seam on the bench each time the operator nudged one
        anchor (bench: a cap-bin +5 mm edit emptied 107 seams and the
        whole next batch ran classic)."""
        self._book = {}
        try:
            d = self._core_dir()
            if d is not None:
                self._book_path = d / "motion_book.json"
        except Exception:
            self._book_path = None
        if self._book_path is None or not self._book_path.is_file():
            return
        try:
            for line in self._book_path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    rec = json.loads(line)
                    if isinstance(rec, dict) and "k" in rec:
                        if rec.get("v") is None:
                            self._book.pop(rec["k"], None)
                        else:
                            # MULTI-PARTNER: one row per proven partner,
                            # accumulated into a list — a seam that is
                            # sometimes followed by the next pick and
                            # sometimes by Park fuses BOTH once both
                            # were seen (v=None tombstone clears all).
                            sigs = self._book.setdefault(rec["k"], [])
                            if rec["v"] not in sigs:
                                sigs.append(rec["v"])
                except Exception:
                    continue  # torn tail line
            self._cache_trim(self._book, self.CACHE_MAX_ROWS)
        except Exception:
            self._book = {}

    def _book_canon_pt(self, q):
        q = [round(float(v), 2) + 0.0 for v in self._unheld(q)]
        if self.j5_infinite and len(q) > 5:
            q[5] = round(self._wrap180(q[5]), 2)
        return q

    def book_key(self, owner, pts):
        """Seam identity: who holds it + the SOLVED TARGETS it would
        hold — never the live start pose. Solved targets are
        deterministic (ik cache, calibration); the live reading is
        encoder-noisy on real hardware, and with it in the key no two
        real runs ever matched (bench-caught: sim fused, the robot
        never did). Callers pass targets only. None on any trouble
        (an unkeyable seam is just classic)."""
        try:
            canon = [self._book_canon_pt(q) for q in pts]
            key = json.dumps([str(owner), canon], separators=(",", ":"))
            if self._book is None:
                self._book_init()
            if key in self._book:
                return key
            # Snap to a KNOWN seam within BOOK_KEY_TOL: the solved
            # targets carry the grasp's jitter at the hundredth of a
            # degree, and a key rounded to 0.01 flips on it (apc bench:
            # 14 of 400 seams were such twins). The tolerance is
            # book_check's own, so a seam this close IS the same seam.
            for k2, (o2, pts2) in self._book_parsed().items():
                if o2 != str(owner) or len(pts2) != len(canon):
                    continue
                if all(len(a) == len(b) and all(
                        (min(abs(x - y), 360.0 - abs(x - y)) if i == 5 else abs(x - y))
                        <= self.BOOK_KEY_TOL
                        for i, (x, y) in enumerate(zip(a, b)))
                       for a, b in zip(canon, pts2)):
                    return k2
            return key
        except Exception:
            return None

    def _book_parsed(self):
        """The book's keys parsed once: {key: (owner, points)}. Rebuilt
        when the key set changed (a record, a drop, a reload)."""
        cache = getattr(self, "_book_parsed_cache", None)
        if cache is None or set(cache) != set(self._book):
            cache = {}
            for k in self._book:
                try:
                    o, pts = json.loads(k)
                    cache[k] = (str(o), [[float(v) for v in q] for q in pts])
                except Exception:
                    continue
            self._book_parsed_cache = cache
        return cache

    def book_sig(self, primitive, end_pt):
        """The next motion's identity: its primitive and its SOLVED
        final target — deliberately not the planner's waypoints, so a
        re-planned path to the same destination still matches."""
        try:
            return {"p": str(primitive), "e": self._book_canon_pt(end_pt)}
        except Exception:
            return None

    def book_size(self):
        """How many seams this run can consult — the boot snapshot's
        size, for the start-of-run line."""
        if self._book is None:
            self._book_init()
        return len(self._book)

    def book_lookup(self, key):
        """The seam's list of proven partner signatures, or None."""
        if self._book is None:
            self._book_init()
        sigs = self._book.get(key) if key else None
        if sigs:
            self._cache_touch(self._book, key)
        return sigs or None

    def book_reload(self):
        """Re-read the book file — called at each RUN START (launcher)
        so seams recorded by the previous run become consultable. The
        snapshot rule (book_note) keeps them invisible mid-run."""
        self._book_init()
        self._book_pending = None
        self._book_pending_points = None
        self._book_candidates = {}
        self._book_written = set()
        # Fresh tallies for this run's summary line (fusion_summary).
        self._fusion_counts = {"merged": 0, "recorded": 0, "mismatched": 0}

    def fusion_summary(self):
        """One human line for the step feed: what fusion did THIS run.
        ``None`` before the first book_reload. Reading the run state
        from this line: "0 merged, N recorded" = the recording pass
        (fuses next run); "N mismatched" = that many seams re-learned
        because the geometry moved since they were recorded."""
        c = getattr(self, "_fusion_counts", None)
        if c is None:
            return None
        line = (f"fusion: {c['merged']} merged, {c['recorded']} recorded, "
                f"{c['mismatched']} mismatched")
        if c.get("split"):
            line += f", {c['split']} chain(s) cut at a bend ({c.get('split_saved_s', 0.0):.0f} s saved)"
        if c["merged"] == 0 and c["recorded"]:
            line += " (recording pass — fuses on the next run)"
        elif c["mismatched"]:
            line += " (geometry moved — those seams re-learned, fuse next run)"
        return line

    def book_candidate(self, key, points):
        """A seam that just ran CLASSIC: remember the tail it would have
        held (live start + solved exit targets). If the seam gets armed
        and recorded, these points let run 1 pre-warm the fused chain
        run 2 will ask for (recipe._prewarm_fused)."""
        if key:
            self._book_candidates[key] = [[float(v) for v in q] for q in points]

    def book_arm(self, key):
        """Arm a classic seam for recording — the next merge-capable
        motion (book_note) becomes its recorded partner. The tail
        points stashed by book_candidate travel with the arming."""
        if key:
            self._book_pending = key
            self._book_pending_points = self._book_candidates.pop(key, None)

    def book_disarm(self):
        self._book_pending = None
        self._book_pending_points = None

    def book_note(self, primitive, end_pt):
        """Called at every merge-capable site: records the armed seam's
        partner. No-op unless a seam is pending. Returns the recorded
        (key, tail points) so the caller can pre-warm the fused chain,
        or None when nothing was recorded.

        The record goes to the file AND the in-memory book: a seam
        recorded early in a run fuses when it comes round again later
        in the same run (user decision, 2026-09-17)."""
        if self._book_pending is None:
            return None
        key, self._book_pending = self._book_pending, None
        pts, self._book_pending_points = self._book_pending_points, None
        sig = self.book_sig(primitive, end_pt)
        if sig is None:
            return None
        self._book_write(key, sig)
        return key, pts

    def book_learn(self, key, primitive, end_pt):
        """A HELD seam met an arriving motion its records didn't cover:
        learn it as an additional partner (file only — snapshot rule),
        so both futures fuse from the next run. The tail still flushes
        classic now; nothing is gambled."""
        if not key:
            return
        sig = self.book_sig(primitive, end_pt)
        if sig is not None:
            self._book_write(key, sig, verb="learned partner for held seam")

    def _book_write(self, key, sig, verb="recorded seam"):
        """Deduped, snapshot-respecting append: skip partners already
        in the boot snapshot or already written this run."""
        wid = (key, json.dumps(sig, separators=(",", ":")))
        if self._book is None:
            self._book_init()
        if sig in (self._book.get(key) or []):
            return
        if not hasattr(self, "_book_written"):
            self._book_written = set()
        if wid in self._book_written:
            return
        self._book_written.add(wid)
        self._book_append(key, sig)
        self._book.setdefault(key, []).append(sig)    # RAM copy, same run
        print(f"[fusion] book: {verb} -> {sig['p']} "
              f"(fuses on the next run)")
        self.fusion_journal("record", what=verb, partner=sig.get("p"),
                            seam=key[:80])

    def book_check(self, tail, primitive, end_pt):
        """Does the arriving motion match ANY of the held tail's
        recorded partners?"""
        sigs = tail.get("book_sig")
        if not sigs:
            return True   # tail not book-gated (operator flows) — legacy splice
        got = self.book_sig(primitive, end_pt)
        if got is None:
            return False
        for exp in sigs:
            if got["p"] != exp.get("p"):
                continue
            try:
                e1, e2 = exp.get("e", []), got["e"]
                if (len(e1) == len(e2)
                        and all(abs(a - b) <= 0.05 for a, b in zip(e1, e2))):
                    return True
            except Exception:
                continue
        print(f"[fusion] book: none of {len(sigs)} recorded partner(s) "
              f"match the arriving {got['p']} — classic, and learning it")
        self.fusion_journal("mismatch", owner=tail.get("owner"),
                            partners=len(sigs), arriving=got.get("p"),
                            expected=[s.get("e") for s in sigs],
                            got=got.get("e"))
        return False

    def book_drop(self, key):
        """Delete a record whose prediction failed — the seam returns
        to classic and may re-record."""
        if not key:
            return
        if self._book is None:
            self._book_init()
        if key in self._book:
            del self._book[key]
            self._book_append(key, None)
            print("[fusion] book: seam record dropped — classic again")

    def _book_append(self, key, val):
        try:
            if self._book_path is None:
                return
            with open(self._book_path, "a") as f:
                f.write(json.dumps({"k": key, "v": val},
                                   separators=(",", ":")) + "\n")
        except Exception:
            pass

    @staticmethod
    def _wrap180(x):
        """Canonical name of a shaft angle: (-180, 180]."""
        return -((-float(x) + 180.0) % 360.0 - 180.0)

    def unwrap_j5(self, target, ref=None):
        """Re-base a CANONICAL j5 target onto the wound counter with
        LIMITED-WRIST semantics. Identity unless ``j5_infinite``.

        The firmware takes ABSOLUTE counter values, and on the infinite
        wrist the counter accumulates turns (a 1000° tighten leaves it
        near 980). Motion, however, must behave exactly as it would on
        a limited wrist: 170 → -170 travels the long -340° through 0 —
        NEVER the 20° shortcut across the ±180 seam, which would sweep
        the tool through a region no bench-validated path ever crosses.

        So: keep the counter's accumulated FULL TURNS, express the
        target in canonical (-180, 180] terms, and command
        ``canonical(target) + 360 x turns``. The signed delta is then
        identical to what a limited wrist would execute from the same
        canonical position; the turns ride along untouched (only the
        screw ops change them, deliberately, with raw targets that
        bypass this).
        """
        if not self.j5_infinite or target is None:
            return target
        if ref is None:
            ref = float(self._live_joints()[5])
        turns = round((float(ref) - self._wrap180(ref)) / 360.0)
        return self._wrap180(target) + 360.0 * turns

    def _ik_finish(self, J, cur):
        """Re-base an IK result's j5 onto the live counter's turn count
        (limited-wrist semantics — see ``unwrap_j5``). Copy: cached
        entries stay canonical so a later call re-bases them against
        ITS live j5."""
        if J is None or not self.j5_infinite:
            return J
        J = list(J)
        turns = round((cur[5] - self._wrap180(cur[5])) / 360.0)
        J[5] = self._wrap180(J[5]) + 360.0 * turns
        return J

    def IK(self, target_solid, target_anchor, target_offset=[0,0,0,0,0,0], tool_solid=None, tool_anchor=None, tool_offset=[0,0,0,0,0,0], base_distance=None,
         rail_step=10.0, rail_span=0, ref_joints=None, left_approach=True):



        """
        Returns: (full_joints_or_none, status_code)
        - full_joints_or_none : list[float] length 8 on success; None on failure
            (copy of current joints with j0..j5 from IK and rail updated)
        - status_code :
                2  -> success
            -1  -> rail failure (no rail satisfies the distance within [self.rmin, self.rmax])
            -2  -> IK solver raised errors on all attempts
            -3  -> IK ran but returned no solutions for all attempts
        """
        # we find the rail value so the base of the robot and the desired pose in the space are at base_distance.
        # we find the inverse kinematics based on the pose with respect to the base of the robot.
        # we allow for a little movement of the rail to find better solution.
        # rail frame is at its center of the rail_base
        # assumptions
        # rail has a frame (normally middle of the back bracket.)
        # rail base has an anchor, which is called carriage anchor. 
        # rail carriage frame (located at its center), in the frame of the base is located carriage anchor + offset = [joints[self.aux_axis],0,0,0,0,0]
        # the user input will be a solid, an anchor point in that solide, and offset with respect to that anchor.
        # the function, first finds the rail options with that provide the base distance.
        # it picks the value of the rail which is closer to the current rail value, which is determined from cur_joint 
        # then it solves the inverse kinematics and find only acceptable solutions, and within those acceptable solutions the closest to the cur_joint
        # we do this process for few other values of the rails + and - of the current rail values and within all found solutions, we find the one with minimum joint distance of the current joint
        # this is to avoid singularities and odd solutions of the current base position.
        # for this function, we use         all_sol = kinematic.inv(pose_in_robot, init_joint, True, freedom=None)
        # 
        # 
        # If base distance is not given (None), the rail value will be set to the current rail value.
        # It is very helpful for calibration methods        
        # Refresh all poses/frames
        self.update_pose()
        # Live joints & indices
        cur = self._live_joints()   # frontier-aware; expect length 8
        aux = self.rail_cfg["axis"]
        r_cur = cur[aux]

        # Canonicalize the reference wrist. On the infinite wrist the
        # caller's reference can carry accumulated full turns (recipes
        # re-anchor their reference to the live counter at Start, so it
        # winds +360 per run) — and a wound reference both changes the
        # cache key and seeds the numeric solver 360° away, which can
        # converge to a DIFFERENT branch for the same station run to
        # run. Solves must be winding-invariant: strip the turns here;
        # the result's j5 is re-based onto the live counter by
        # _ik_finish on the way out, so motion semantics are untouched.
        if ref_joints is not None and self.j5_infinite:
            ref_joints = list(ref_joints)
            ref_joints[5] = self._wrap180(ref_joints[5])

        # Cache lookup — see _ik_cache_init above. Key is None (never
        # cached) when ref_joints wasn't given, since that solve depends
        # on live joints.
        if self._ik_cache is None:
            self._ik_cache_init()
        _ck, _tw = self._ik_key(target_solid, target_anchor, target_offset,
                                tool_solid, tool_anchor, tool_offset,
                                base_distance, rail_step, rail_span,
                                ref_joints, left_approach)
        if _ck is not None:
            _hit = self._ik_cache_get(_ck, _tw, cur, aux)
            if _hit is not None:
                return (self._ik_finish(_hit, cur), 2)

        if ref_joints is None:
            ref_joints = list(cur)


        # --- helper: rails r where |p - (C0 + [r,0,0])| = base_distance and r ∈ [rmin, rmax]
        def rail_solutions(px, py, pz, c0x, c0y, c0z, d, rmin, rmax):
            dx, dy, dz = px, py - c0y, pz - c0z
            
            # we do not condider z difference only x and y
            dz = 0
            #rhs = d*d - (dy*dy + dz*dz) #???
            rhs = d*d - (dz*dz)
            if rhs < 0.0:
                return []
            root = (rhs ** 0.5)
            R = [] 
            # we start by the smaller rail value. If it is out of range then we consider the larger rail value
            
            if left_approach:
                for k in range(-rail_span, rail_span + 1):
                    r = dx - root + k * rail_step
                    if r >= rmin and r <= rmax:
                        R.append(r)
            
            else:
                for k in range(-rail_span, rail_span + 1):
                    r = dx + root + k * rail_step
                    if r >= rmin and r <= rmax:
                        R.append(r)
            return R    
                    

        def joint_distance(q):
            W = np.array([1,1,1,4,1,0.25])
            dq = (np.array(q[:6]) - ref_joints[:6])
            if self.j5_infinite:
                # Candidates are canonical; a wound reference must be
                # compared by its CANONICAL name (limited-wrist
                # semantics — plain difference, no shortest-path wrap),
                # so branch choice matches what a limited wrist picks.
                dq[5] = q[5] - self._wrap180(ref_joints[5])
            return np.linalg.norm(W * dq)

        
        # now there are two cases, with rail and without rail
        if not self.has_rail:

            # we find the pose of the target in the robot frame
            pose_in_robot = target_solid.pose(anchor=target_anchor, in_frame=self.robot_A0, offset=target_offset)
            # Seed: arm-only initial joints (j0..j5)
            init_arm = [cur[i] for i in range(6)]

            tool_pose = [0,0,0,0,0,0]
            if tool_solid and tool_anchor:
                tool_pose = tool_solid.pose(anchor=tool_anchor, in_frame=self.robot_flange, offset=tool_offset)

            self.dorna.kinematic.set_tcp_xyzabc(tool_pose)
            sols = self.dorna.kinematic.inv(pose_in_robot, init_arm, True, freedom=None)
            if sols is None or len(sols) == 0:
                return (None, -2)
            
            best = None                         
            for arm_sol in sols:  # each is a NumPy vector of length 6
                joint_sol = list(cur)     # start from live joints
                for i in range(6):        # overwrite j0..j5
                    joint_sol[i] = float(arm_sol[i])
                
                col_res = self.planner.check_collision(arm_sol)
                if len(col_res) > 0:
                    # collision detected, skip
                    continue
                jd = joint_distance(joint_sol)
                if (best is None) or (jd < best[0]):
                    best = (jd, joint_sol)
            if best:
                if _ck is not None:
                    self._ik_cache_put(_ck, _tw, best[1], aux, with_rail=False)
                return (self._ik_finish(best[1], cur), 2)

            else:
                return (None, -2)


        # --- with rail: find rail candidates
        else:

            if base_distance is not None:
                rmin, rmax = self.rail_min, self.rail_max

                # Target pose in rail_base (used only to compute rail candidates)
                px, py, pz, rx, ry, rz = target_solid.pose(anchor=target_anchor, in_frame=self.rail_base, offset=target_offset)

                # r=0 origin on rail_base (carriage anchor)
                c0x, c0y, c0z, _, _, _ = self.rail_base.pose(anchor="carriage")

                # Exact-distance rails; if none, return rail failure
                R = rail_solutions(px, py, pz, c0x, c0y, c0z, base_distance, rmin, rmax)

            
            else:
                # if rail is given, the candidate rail will be that value
                R = [r_cur]


            if not R:
                # SAY WHICH RAIL POSITION WAS WANTED. Status -1 alone
                # ("no rail satisfies the distance") does not say whether
                # the station is 5 mm past the end of travel or 500, and
                # that is the whole difference between nudging it and
                # rebuilding the bench. Note dz is forced to 0 and dy is
                # unused above, so root == base_distance and the only way
                # to land here is the [rmin, rmax] filter.
                if base_distance is not None:
                    sign = -1.0 if left_approach else 1.0
                    want = [px + sign * base_distance + k * rail_step
                            for k in range(-rail_span, rail_span + 1)]
                    log.warning(
                        "IK: no rail position in range — wanted carriage at %s "
                        "mm (target x=%.1f, base_distance=%s, rail_step=%s, "
                        "rail_span=%s, left_approach=%s) but rail travel is "
                        "[%.1f, %.1f]. Move the station along the rail, or "
                        "reach it from the other side.",
                        [round(v, 1) for v in want], px, base_distance,
                        rail_step, rail_span, left_approach, rmin, rmax,
                    )
                return (None, -1)

            # # r0: exact-distance candidate closest to current rail
            # r0 = min(candidates, key=lambda r: abs(r - r_cur))

            # # Neighborhood ONLY around r0 (clamped & deduped)
            # R = {r0 + k * rail_step for k in range(-rail_span, rail_span + 1)}
            # R = {min(max(r, rmin), rmax) for r in R}



            best = None  # (dist, full_q)



            # first we find the pose of the robot base frame in the rail base
            robot_pose_in_rail_base = self.robot_A0.pose(in_frame=self.rail_base)

            # BASELINE FOR THE CANDIDATE MAPPING: the rail the SCENE
            # TREE reflects — the LIVE robot, never the deferred-tail
            # frontier. ``robot_pose_in_rail_base`` above is a tree
            # read, so the candidate delta below must be measured from
            # the same state. ``cur`` is frontier-aware (_live_joints),
            # and mixing its rail in here shifts EVERY candidate by
            # (tree rail - frontier rail): the solver then pairs arm
            # joints solved for one rail with another rail's value and
            # the tool lands exactly that far off target — 25 mm, one
            # rail step, on the bench, and the wrong answer is cached
            # under a key that knows neither rail, so it is served for
            # good. The frontier still governs candidate PREFERENCE
            # (r_cur below); it must not govern the geometry.
            # Read defensively: a short/failed joint read must never
            # break a solve — fall back to r_cur, which is exactly
            # today's behaviour (and identical whenever no tail is held).
            try:
                _live = self.robot_api.joint()
                r_tree = float(_live[aux]) if len(_live) > aux else r_cur
            except Exception:
                r_tree = r_cur

            #for r in sorted(R, key=lambda rr: abs(rr - r0)):

            # now we find the pose of the object in the world frame
            object_pose_in_world = target_solid.pose(anchor=target_anchor, offset=target_offset)
            T_object = np.array(dorna2.pose.xyzabc_to_T(object_pose_in_world))

            # set tcp
            tool_pose = [0,0,0,0,0,0]
            if tool_solid and tool_anchor:
                tool_pose = tool_solid.pose(anchor=tool_anchor, in_frame=self.robot_flange, offset=tool_offset)

            self.dorna.kinematic.set_tcp_xyzabc(tool_pose)
            
            for r in R:
                # Pose relative to ROBOT BASE
                # now we update robot pose in rail base
                updated_robot_pose_in_rail_base = list(robot_pose_in_rail_base)
                updated_robot_pose_in_rail_base[0] = r - r_tree + robot_pose_in_rail_base[0]

                # now we find update robot pose in world base
                updated_robot_pose_in_world_base = self.rail_base.pose(pose=updated_robot_pose_in_rail_base)

                # now we calculate the transfer matrix for this pose
                T_robot = np.array(dorna2.pose.xyzabc_to_T(updated_robot_pose_in_world_base))
                inv_T_robot = dorna2.pose.inv_T(T_robot)
                
                # now we find the pose of the object in the robot frame
                T_object_in_robot = inv_T_robot @ T_object
                pose_in_robot = dorna2.pose.T_to_xyzabc(T_object_in_robot)

                # Seed: arm-only initial joints (j0..j5)
                init_arm = [ref_joints[i] for i in range(6)]


                """
                tool_pose = [0,0,0,0,0,0]
                if tool_solid and tool_anchor:
                    tool_pose = tool_solid.pose(anchor=tool_anchor, in_frame=self.robot_flange, offset=tool_offset)

                self.dorna.kinematic.set_tcp_xyzabc(tool_pose)
                """
                # pose_in_robot[3] += 0.01  # to avoid singularity
                # pose_in_robot[4] += 0.01  # to avoid singularity
                # pose_in_robot[5] += 0.01  # to avoid singularity
                sols = self.dorna.kinematic.inv(pose_in_robot, init_arm, True, freedom=None)
 
                if sols is None or len(sols) == 0:
                    continue

                for arm_sol in sols:  # each is a NumPy vector of length 6
                    joint_sol = list(cur)     # start from live joints
                    for i in range(6):        # overwrite j0..j5
                        joint_sol[i] = float(arm_sol[i])
                    joint_sol[aux] = r               # set rail
                    col_res = self.planner.check_collision(arm_sol)
                    if len(col_res) > 0:
                        # collision detected, skip
                        continue
                    jd = joint_distance(joint_sol)
                    if (best is None) or (jd < best[0]):
                        best = (jd, joint_sol)

            if best:
                if _ck is not None:
                    self._ik_cache_put(_ck, _tw, best[1], aux, with_rail=True)
                return (self._ik_finish(best[1], cur), 2)

            else:
                return(None, -2)



    def stop(self):
        # robot — close the bus attachment first (stops AutoRecover and
        # publishes online: false via the clean-shutdown path), then
        # close the underlying dorna client.
        if self._robot_attachment is not None:
            try:
                self._robot_attachment.close()
            except Exception:
                pass
        if self.dorna:
            try:
                self.dorna.close()
            except Exception:
                pass


    # ── DeviceComponent contract (workspace.devices.DeviceComponent) ───

    @property
    def device_ids(self) -> list[str]:
        """Device ids this component depends on. See docs/device-guide.md §9.

        The robot only — a robot-mounted camera is its own component
        (written in the scene, attached to robot_A5) and reports the
        camera device itself.
        """
        ids: list[str] = []
        if self.robot_ip:
            ids.append(f"dorna:{self.robot_ip}")
        return ids

    def device_claim(self, device_id: str) -> str:
        """Project-level sim/real claim for ``device_id``.

        For the robot, Core IS the bus publisher and the bus already
        carries the sim flag; this method just mirrors that for any
        consumer that prefers the workspace-side surface. A robot-
        mounted camera claims through its own component
        (see Inspection.device_claim).
        """
        if self.robot_ip and device_id == f"dorna:{self.robot_ip}":
            return "sim" if self._simulation_mode else "real"
        return "real"

    def lmove_points(self, joint_from, joint_to, tool_pose=[0, 0, 0, 0, 0, 0], step=5.0):
        """Sample the lmove path joint_from → joint_to as smove-ready
        waypoints, one every ``step`` mm — the same tested interpolation
        the sim lmove executes (straight TCP line, nearest-branch IK).
        Returns a list of joint lists ending exactly at joint_to, or
        None on IK failure."""
        try:
            return lmove_path_points(self.dorna.kinematic, joint_from, joint_to, tool_pose, step)
        except Exception:
            return None

    @simclock.computing             # computes in real time: the sim speed doesn't stretch it
    def blend_points(self, points, radius, tool_pose=[0, 0, 0, 0, 0, 0], from_idx=1, step=5.0, padding=None, rail_weight=0.004):
        """Fillet EVERY sharp corner from ``from_idx`` on, auto-detected
        by TCP direction change — see blend_sharp_corners. When
        ``padding`` is given, each fillet is validated ONCE at creation
        against the same slimmed envelope the decimation gate uses
        (padding - margin): an arc may not introduce a collision the
        sharp corner didn't have — travel arcs that would cut toward
        an obstacle keep their corner, approach arcs inside station
        envelopes keep the fixed-boxes contract. Returns the blended
        list (unchanged when no corners), or None on failure (keep the
        sharp path)."""
        points = self._hold(points, points[0])   # j7 held — see _hold
        try:
            check = None
            _ck = None
            if padding is not None:
                check_pad = max(0.0, float(padding) - self.PATH_CHECK_PADDING_MARGIN)
                cw, ct, cl = self.workspace.compute_collision_boxes(check_pad)
                # Validated blends cache like certified chains: the
                # result is deterministic given points, radius, scene
                # (stamped) and the attached tool — do the validation
                # ONCE and replay it. Fuzzy lookup absorbs the live-
                # encoder first point (see _chain_fuzzy_get).
                if self._chain_cache is None:
                    self._chain_cache_init()
                _sig = [self._path_tool_sig(ct), self._path_tool_sig(cw), self._path_tool_sig(cl),
                        [round(float(v), 2) for v in tool_pose],
                        [round(float(v), 2) for v in self._planner_base()]]
                _turns = self._chain_j5_turns(points)
                _ck = self._chain_key(points, radius, float(from_idx), step,
                                      0.0, padding, _sig, _turns, "blend")
                _hit = self._chain_get(_ck)
                if _hit is not None:
                    try:
                        out = self._hold([[float(v) for v in q] for q in _hit["p"]], points[0])
                        if _turns:
                            for q in out:
                                if len(q) > 5:
                                    q[5] += 360.0 * _turns
                        return out
                    except Exception:
                        pass  # malformed row — fall through to a fresh blend
                base_in_world = self._planner_base()
                self.planner.update(scene=self._boxes_to_cubes(cw), gripper=self._boxes_to_cubes(ct), base_in_world=base_in_world,
                                    link_boxes=self._link_boxes_to_cubes(cl, base_in_world))
                check = lambda seg: self.planner.check([list(p) for p in seg], rail_weight=rail_weight, joint_weights=self.JOINT_WEIGHTS)
            out = blend_sharp_corners(self.dorna.kinematic, points, radius, tool_pose, step, from_idx, check=check)
            if out is not None and _ck is not None:
                _cp = [list(q) for q in out]
                if _turns:
                    for q in _cp:
                        if len(q) > 5:
                            q[5] -= 360.0 * _turns
                self._chain_cache_put(_ck, _cp, [], [], [])
            return out
        except Exception:
            return None

    # ── tmove: a planned path as ONE pre-timed trajectory ────────────
    # components/core/tmove holds the path rule (shape), the timing
    # (tmj_lazy) and the controller's follower; tmove_plan is the
    # platform's one way in. The samples it returns are what the robot
    # executes — rt.tmove(samples, dt=..., stop_t=...) sends them as is.
    TMOVE_DT = 0.01              # s between samples
    TMOVE_STOP_T = 0.3           # s the controller takes to stop ON the path at a halt
    TMOVE_MAX_SAMPLES = 10000    # the controller's limit (firmware 311)
    TMOVE_CACHE_MAX_ROWS = 4000  # trajectories + the request rows that point at them; least-recently-used
    TMOVE_VERSION = 7            # in every cache key — bump when the rule or the timing changes
    # How far a path's first point (a joint reading) may be from the
    # controller's commanded position, degrees / millimetres. The
    # encoders trail the command while the arm settles — up to 0.5 deg
    # and 1.2 mm measured on the bench; further apart than this, the
    # path does not start where the robot is.
    TMOVE_START_TOL = 2.0

    def tmove_start(self, point):
        """Where a tmove must start: the controller's COMMANDED position
        — the point it starts every move from, and exactly the same
        from run to run (a joint reading is neither: it trails the
        command and carries encoder noise). ``point`` is where the
        caller's path starts; raises RuntimeError when the two are more
        than TMOVE_START_TOL apart."""
        cmd = [float(v) for v in self.robot_api.commanded_joint()]
        gap = max(abs(a - float(b)) for a, b in zip(cmd, point))
        if gap > self.TMOVE_START_TOL:
            raise RuntimeError(
                f"tmove: the path starts {gap:.3f} away from the controller's commanded position "
                f"(limit {self.TMOVE_START_TOL}) — it does not start where the robot is")
        return cmd

    def _tmove_fk(self):
        """``fk(J (n, 8)) -> (n, 4, 4)``: the flange frame in the world
        (mm) for many joint rows at once, built from the scene tree's
        own anchors. The joint drives are the ones ``set_tree_joints``
        applies; ``tmove_plan`` holds this function to the tree at the
        live joints before using it, so the two cannot drift apart
        silently."""
        drive = {id(self.robot_A1): ("z", 0, 1.0), id(self.robot_A2): ("z", 1, 1.0),
                 id(self.robot_A3): ("z", 2, 1.0), id(self.robot_A4): ("z", 3, 1.0),
                 id(self.robot_A5): ("z", 4, -1.0), id(self.robot_flange): ("z", 5, 1.0)}
        if self.has_rail:
            drive[id(self.rail_carriage)] = ("x", int(self.rail_cfg["axis"]), 1.0)
        chain, node = [], self.robot_flange
        while node is not None:
            chain.append(node)
            node = node.parent["parent_solid"]
        chain.reverse()
        fix0, k0 = np.eye(4), 0
        while id(chain[k0]) not in drive:
            fix0 = fix0 @ np.array(chain[k0].local["T"], dtype=float)
            k0 += 1
        links = []
        for nd in chain[k0:]:
            if id(nd) in drive:
                kind, ax, sg = drive[id(nd)]
                par = nd.parent["parent_solid"]
                pa = np.array(dorna2.pose.xyzabc_to_T(par.get_local(nd.parent["parent_anchor"])), dtype=float)
                ca = np.array(dorna2.pose.inv_T(np.array(dorna2.pose.xyzabc_to_T(nd.get_local(nd.parent["child_anchor"])))), dtype=float)
                links.append((kind, ax, sg, pa, ca))
            else:
                links.append(("f", np.array(nd.local["T"], dtype=float)))

        def fk(J):
            J = np.atleast_2d(np.asarray(J, dtype=float))
            T = np.tile(fix0, (len(J), 1, 1))
            for L in links:
                if L[0] == "f":
                    T = T @ L[1]
                    continue
                kind, ax, sg, pa, ca = L
                M = np.tile(np.eye(4), (len(J), 1, 1))
                if kind == "x":
                    M[:, 0, 3] = J[:, ax]
                else:
                    th = np.deg2rad(sg * J[:, ax])
                    c, s = np.cos(th), np.sin(th)
                    M[:, 0, 0], M[:, 0, 1], M[:, 1, 0], M[:, 1, 1] = c, -s, s, c
                T = T @ (pa @ M @ ca)
            return T
        return fk

    def _tmove_cache_init(self):
        """Load core/tmove.json: a scene stamp line, then one line per
        trajectory — ``<key> <json>``. The json stays text until a hit
        needs it (a row is a whole trajectory). Never raises."""
        self._tmove_cache = {}
        self._tmove_cache_path = None
        try:
            d = self._core_dir()
            if d is not None:
                self._tmove_cache_path = d / "tmove.json"
        except Exception:
            self._tmove_cache_path = None
        path = self._tmove_cache_path
        if path is None or not path.is_file():
            return
        if not self._cache_scene_ok(path):
            self._cache_discard_stale(path, "tmove.json")
            return
        try:
            lines = 0
            for line in path.read_text().splitlines():
                key, _, text = line.partition(" ")
                if len(key) != 40 or not text.startswith("{") or not text.endswith("}"):
                    continue   # the stamp line, or a torn tail line
                lines += 1
                self._tmove_cache.pop(key, None)
                self._tmove_cache[key] = text
            self._cache_trim(self._tmove_cache, self.TMOVE_CACHE_MAX_ROWS)
            if lines > 100 and lines > 2 * len(self._tmove_cache):
                tmp = path.with_suffix(".json.tmp")
                with open(tmp, "w") as f:
                    self._cache_stamp(f)
                    for key, text in self._tmove_cache.items():
                        f.write(key + " " + text + "\n")
                os.replace(tmp, path)
        except Exception:
            self._tmove_cache = {}

    def _tmove_cache_put(self, key, row):
        try:
            text = json.dumps(row, separators=(",", ":"))
            self._tmove_cache.pop(key, None)
            self._tmove_cache[key] = text
            self._cache_trim(self._tmove_cache, self.TMOVE_CACHE_MAX_ROWS)
            path = self._tmove_cache_path
            if path is None:
                return
            fresh = not path.is_file()
            with open(path, "a") as f:
                if fresh:
                    self._cache_stamp(f)
                f.write(key + " " + text + "\n")
        except Exception:
            pass

    def _tmove_near(self, near_key, Kn, tool_pts, caps, dt, tool):
        """The chain cache's near match (_chain_fuzzy_get), for a tmove.
        ``near_key`` holds everything but the path's start — the same
        corners after it, radius, tool pose, both limit sets — and lists
        the trajectories solved under it, newest last. One serves when
        its shaped path is within CHAIN_CACHE_PT_TOL of this one at every
        knot and its carried points within IK_CACHE_TOOL_TOL (smove's
        and the ik cache's tolerances): its time law times THIS path
        (tmj_tool.replay — the samples start and end exactly on its
        knots, the finishing rounds hold both limit sets). Nothing is
        written: like smove, a near hit never mints a near-duplicate row.
        -> the replay's Result, or None (no row near enough: solve)."""
        from .tmove import tmj_tool
        text = self._tmove_cache.get(near_key)
        if text is None:
            return None
        for key in reversed(json.loads(text)["n"]):
            text = self._tmove_cache.get(key)
            if text is None:
                continue                     # evicted since it was listed
            row = json.loads(text)
            if "law" not in row:
                continue
            kn, pts = np.asarray(row["kn"], dtype=float), np.asarray(row["pts"], dtype=float)
            if kn.shape != Kn.shape or pts.shape != tool_pts.shape:
                continue
            if np.abs(kn - Kn).max() > self.CHAIN_CACHE_PT_TOL:
                continue
            if pts.size and np.abs(pts - tool_pts).max() > self.IK_CACHE_TOOL_TOL:
                continue
            res = tmj_tool.replay(Kn, caps, dt, tool, row["law"])
            if res.status == "ok":
                self._cache_touch(self._tmove_cache, key)
                return res
        return None

    @simclock.computing
    def tmove_check(self, samples, dt, start, caps, tool):
        """The checks every tmove passes before it may be sent — a fresh
        solve and a cache hit alike. Raises RuntimeError naming the
        first one that fails; returns the motion time in seconds.

        1. shape: (n, 8) finite numbers, 1 <= n <= TMOVE_MAX_SAMPLES,
           dt inside the controller's range
        2. start: samples[0] is ``start`` (the path's first point)
        3. range: every sample inside the joint and rail ranges the
           path planner works in (its own table — one owner). The
           motion swings past its waypoints (up to 8 deg measured on
           recorded chains), so waypoints inside the range do not
           make the motion inside it; the controller's follower stays
           inside the samples, so the samples do. A wound infinite
           wrist (j5) is not a range question and is not checked here
        4. limits, measured on the motion the controller makes from
           exactly these samples: every joint's speed / acceleration /
           jerk inside ``caps``, every carried point's inside the tool
           limits"""
        from .tmove import follower, tmj_tool, validate
        q = np.asarray(samples, dtype=float)
        if q.ndim != 2 or q.shape[1] != 8 or not 1 <= len(q) <= self.TMOVE_MAX_SAMPLES:
            raise RuntimeError(f"tmove: samples must be (1..{self.TMOVE_MAX_SAMPLES}, 8), got {q.shape}")
        if not np.all(np.isfinite(q)):
            raise RuntimeError("tmove: a sample is not a finite number")
        if not tmj_tool.DT_RANGE[0] <= float(dt) <= tmj_tool.DT_RANGE[1]:
            raise RuntimeError(f"tmove: dt {dt} outside {tmj_tool.DT_RANGE}")
        off = float(np.abs(q[0] - np.asarray(start, dtype=float)).max())
        if off > 1e-6:
            raise RuntimeError(f"tmove: the first sample is {off:.6f} away from the path's start — refusing to send a jump")
        lo, hi = np.asarray(self.planner.limit_n, dtype=float), np.asarray(self.planner.limit_p, dtype=float)
        for j in range(min(8, len(lo))):
            if j == 5 and self.j5_infinite:
                continue
            a, b = float(q[:, j].min()), float(q[:, j].max())
            if a < lo[j] - 1e-9 or b > hi[j] + 1e-9:
                name = "the rail" if j == 6 else f"joint {j}"
                raise RuntimeError(
                    f"tmove: {name} would go from {a:.3f} to {b:.3f}, outside its range {lo[j]:g} .. {hi[j]:g} "
                    f"— the motion swings past its waypoints; move the waypoint in from the range's edge")
        jr = validate.executed_ratios(q, dt, caps)
        if jr.max() > 1.0 + 1e-9:
            j, k = np.unravel_index(int(np.argmax(jr)), jr.shape)
            raise RuntimeError(f"tmove: joint {j} {('speed', 'acceleration', 'jerk')[k]} is {jr.max():.4f} x its limit")
        tr, _pt, qty = tmj_tool.tool_executed(q, dt, tool)
        if tr.max() > 1.0 + 1e-9:
            name = {"v": "speed", "a": "acceleration", "j": "jerk", "w": "angular speed"}[qty]
            raise RuntimeError(f"tmove: tool {name} is {tr.max():.4f} x its limit")
        return follower.duration(len(q), dt)

    def _tmove_scene(self, tp, tcp_limits):
        """The scene as it is now, for a tmove: tree at the live joints,
        boxes at padding 0 -> (world boxes, carried boxes, link boxes,
        fk, the planner's description of everything on the flange).
        The planner's kinematics are held to the scene tree here."""
        from .tmove import tool as tmove_tool
        # One pass under the scene lock: the boxes, the joints the tree
        # was posed at and the flange it put there all belong together
        # (the viewer re-poses the tree at the live joints ~60 times a
        # second; on a real robot the encoders differ between readings).
        with self.workspace._scene_lock:
            cw, ct, cl = self.workspace.compute_collision_boxes(0.0)
            live = ([float(v) for v in self._last_joints] + [0.0] * 8)[:8]
            flange = np.array(self.robot_flange._world_T, dtype=float)
        fk = self._tmove_fk()
        gap = float(np.abs(fk([live])[0] - flange).max())
        if gap > 1e-6:
            raise RuntimeError(f"tmove: the planner's kinematics are {gap:.6f} off the scene tree — refusing to plan")
        tool = tmove_tool.carried(
            fk, [(f"{b.get('componentName')}:{b.get('solidName')}",
                  np.array(dorna2.pose.xyzabc_to_T(list(b["pose"])), dtype=float), b["scale"]) for b in ct],
            tp[:3], tcp_limits)
        return cw, ct, cl, fk, tool

    # How far the robot may stand from an interrupted trajectory for it
    # to be continued, degrees / millimetres per joint. A halt stops ON
    # the path; an alarm can leave the arm a little off it (following
    # error, a sag while the motors were off). Further than this the
    # way back is not the trajectory's, and is not taken.
    TMOVE_REST_TOL = 0.5
    TMOVE_REST_CHORD = 0.01      # the rest is re-timed through points of the curve chosen so that no chord
                                 # between two of them leaves the curve by more (degrees / millimetres): few
                                 # on a straight leg, close together in a corner — as the first plan had them

    @simclock.computing
    def tmove_rest(self, samples, dt, caps, tcp_limits, tool_pose=None):
        """What is LEFT of a tmove that did not finish (a halt, an
        alarm), as a new trajectory from where the robot stands now
        -> (samples, dt); ([], dt) when it stands on the end already.

        A trajectory cannot be sent twice: it starts where the robot
        WAS. So the rest is the same curve the controller was
        following (the follower's curve of ``samples``), from the point
        on it nearest the commanded position to its end, timed again
        from rest inside the same limits and put through the same
        checks. No new geometry: nothing the path planner did not
        already answer for. Where the curve passes the same place
        twice, the earlier pass is taken — a stretch may be done again,
        never skipped. Raises TmoveOffPath when the robot is more than
        TMOVE_REST_TOL from the curve."""
        from .tmove import follower, tmj_lazy
        tp = [round(float(v), 3) + 0.0 for v in (tool_pose if tool_pose is not None else [0, 0, 0, 0, 0, 0])]
        caps = np.array([[float(v) for v in row] for row in caps], dtype=float)
        tcp_limits = [float(v) for v in tcp_limits]
        dt = float(dt)
        cmd = np.array([float(v) for v in self.robot_api.commanded_joint()], dtype=float)
        X = follower.curve(samples, dt, 0.002)
        d = np.abs(X - cmd).max(axis=1)
        if float(d.min()) > self.TMOVE_REST_TOL:
            raise TmoveOffPath(
                f"tmove: the robot stands {float(d.min()):.3f} off the trajectory that was interrupted "
                f"(limit {self.TMOVE_REST_TOL}) — it cannot be continued from here")
        i0 = int(np.argmax(d <= float(d.min()) + 0.01))
        end = np.array([float(v) for v in samples[-1]], dtype=float)
        start = np.round(cmd, 3) + 0.0
        if np.abs(end - start).max() <= 0.0005:
            return [], dt
        C = np.vstack([start, X[i0 + 1:], end])          # the curve still to do, from the robot to the end
        keep, a = [0], 0
        while a < len(C) - 1:
            b, step = a + 1, 1
            while True:                                  # reach as far as the chord a -> b stays on the curve
                nb = min(b + step, len(C) - 1)
                u = C[nb] - C[a]
                w = C[a + 1:nb] - C[a]
                off = w - np.outer(w @ u / max(float(u @ u), 1e-18), u)
                if len(w) and float(np.abs(off).max()) > self.TMOVE_REST_CHORD:
                    if step == 1:
                        break
                    step = 1
                    continue
                b = nb
                if b == len(C) - 1:
                    break
                step *= 2
            keep.append(b)
            a = b
        K = np.array([C[k] for n, k in enumerate(keep) if n == 0 or np.abs(C[k] - C[keep[n - 1]]).max() > 1e-3 or k == len(C) - 1])
        if len(K) >= 2 and np.abs(K[-1] - K[-2]).max() <= 1e-3 and len(K) > 2:
            K = np.vstack([K[:-2], K[-1:]])
        cw, ct, cl, fk, tool = self._tmove_scene(tp, tcp_limits)
        t0 = time.perf_counter()
        res = tmj_lazy.plan(K, caps, dt, tool)
        if res.status != "ok":
            raise RuntimeError(f"tmove: no trajectory inside the limits for the rest of the path ({res.status})")
        rest = np.asarray(res.samples, dtype=float).tolist()
        T = self.tmove_check(rest, dt, K[0], caps, tool)
        print(f"[tmove] continued after an interruption at {100.0 * i0 / max(len(X) - 1, 1):.0f} % of the path "
              f"({float(d.min()):.3f} off it): {len(rest)} samples, {T:.2f} s; timing {time.perf_counter() - t0:.1f} s")
        return rest, dt

    @simclock.computing
    def tmove_plan(self, points, caps, tcp_limits, radius, tool_pose=None, padding=None, rail_weight=0.004):
        """Turn a waypoint path into the samples of one tmove.

        ``points``     the path's corner points [[j0..j5, rail, aux], ...],
                       first = the controller's commanded position
                       (tmove_start) — BARE corners, no rounding done
                       by the caller. EVERY point is taken to 0.001
                       deg / mm, the start included: a fresh fold and
                       its cached replay are then one path, a start
                       that differs in the 5th decimal is the same
                       start, and a robot already within 0.0005 of the
                       path's end has nothing to do. For the start
                       this is at most 0.0005 off the commanded
                       position — under a tenth of one motor pulse
                       (4000 pulses per motor turn), nothing the
                       drives can see
        ``caps``       8 rows of per-joint [speed, acceleration, jerk]
        ``tcp_limits`` [speed mm/s, acceleration mm/s^2, jerk mm/s^3] held
                       on every point the flange carries (tmove/tool.py)
        ``radius``     corner blend radius, mm (tmove/shape.py); 0 = no
                       rounding, the path keeps its bare knots
        ``tool_pose``  the tool point in the flange frame — corners and
                       radii are measured where the tool point goes
        ``padding``    collision envelope the corner curves are checked
                       against, as blend_points takes it. None = no
                       envelope to check a curve against, so NO corner
                       is rounded: the path keeps its bare knots

        Both limit sets are ALWAYS applied together: the joint caps
        alone do not keep the motors inside their torque, the tool
        acceleration limit does (dynamics study, 2026-12).

        Returns ``(samples, dt)``; ``samples`` is empty when the robot
        is already at the path's end. Deterministic — same inputs, same
        samples. Raises RuntimeError when no trajectory inside the
        limits exists; nothing is sent then.

        Cached in core/tmove.json, in two steps, so only what changed
        is redone:
          request -> rounded path   keyed with the scene's boxes (the
                                    corner curves are collision-checked
                                    against them)
          rounded path -> samples   keyed WITHOUT the scene: the timing
                                    depends on the path, the limits and
                                    what the flange carries, nothing else
        The same hop with something moved elsewhere on the bench redoes
        the corner check (milliseconds) and finds its timing. A hit
        skips the solve, never the checks (tmove_check)."""
        from .tmove import shape, tmj_lazy, tool as tmove_tool
        dt = self.TMOVE_DT
        # To 0.001, like the path's points: a tool pose read off the scene
        # tree arrives with 1e-14 of noise (-8.9e-15 for 0), and the shaped
        # path — part of the cache key — is built with it.
        tp = [round(float(v), 3) + 0.0 for v in (tool_pose if tool_pose is not None else [0, 0, 0, 0, 0, 0])]
        pts = [[round(v, 3) + 0.0 for v in ([float(v) for v in p] + [0.0] * 8)[:8]] for p in points]
        pts = [p for i, p in enumerate(pts) if i == 0 or max(abs(a - b) for a, b in zip(p, pts[i - 1])) > 1e-9]
        if len(pts) < 2:
            return [], dt

        caps = np.array([[float(v) for v in row] for row in caps], dtype=float)
        tcp_limits = [float(v) for v in tcp_limits]
        # Planned with the wrist's turn count taken out (the same motion
        # whatever the wrist has wound up); the turns go back on at the end.
        turns = self._chain_j5_turns(pts)
        K = np.array(pts)
        # Back onto the 0.001 grid: 1945.877 - 1800 is 145.87699999999995,
        # not 145.877 — a key that changed with every turn the wrist had
        # wound, so each run re-solved its whole trajectory.
        K[:, 5] = np.round(K[:, 5] - 360.0 * turns, 3) + 0.0
        # j7 is held (see _hold): planned and keyed at 0, the start's
        # value goes back on every sample at the end.
        held = self._held_axes(K.shape[1])
        held_at = K[0, held].copy()
        K[:, held] = 0.0

        cw, ct, cl, fk, tool = self._tmove_scene(tp, tcp_limits)

        if self._tmove_cache is None:
            self._tmove_cache_init()
        _sha = lambda parts: hashlib.sha1(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
        tool_key = [caps.tolist(), tcp_limits, dt, np.round(tool["points"], 3).tolist()]
        rounding = float(radius) > 0.0 and padding is not None
        request_key = _sha([
            self.TMOVE_VERSION, "request", K.tolist(), tool_key, float(radius), tp,
            # the boxes on a 0.001 grid: they come off the scene tree with
            # 1e-13 of noise, and a hash has no tolerance
            None if not rounding else [float(padding), float(rail_weight)] + [
                [[round(float(v), 3) + 0.0 for v in row] for row in (self._path_tool_sig(b) or [])] for b in (ct, cw, cl)] + [
                [round(float(v), 2) + 0.0 for v in self._planner_base()]],
        ])

        def _row(key):
            text = self._tmove_cache.get(key)
            if text is None:
                return None
            self._cache_touch(self._tmove_cache, key)
            return json.loads(text)

        def _out(samples):
            q = np.array(samples, dtype=float)
            q[:, 5] += 360.0 * turns
            q[:, held] = held_at
            return q.tolist()

        # 1. the same request as before: no rounding work, no solve
        req = _row(request_key)
        row = _row(req["t"]) if req is not None else None
        if row is not None:
            T = self.tmove_check(row["s"], dt, K[0], caps, tool)
            print(f"[tmove] cache hit: {len(row['s'])} samples, {T:.2f} s")
            return _out(row["s"]), dt

        # 2. round the corners (collision-checked against the scene as it is now)
        t0 = time.perf_counter()
        check = None
        if rounding:
            check_pad = max(0.0, float(padding) - self.PATH_CHECK_PADDING_MARGIN)
            pw, pt_, pl = self.workspace.compute_collision_boxes(check_pad)
            base_in_world = self._planner_base()
            self.planner.update(scene=self._boxes_to_cubes(pw), gripper=self._boxes_to_cubes(pt_), base_in_world=base_in_world,
                                link_boxes=self._link_boxes_to_cubes(pl, base_in_world))
            clear = lambda seg: self.planner.check(seg, rail_weight=rail_weight, joint_weights=self.JOINT_WEIGHTS)
            # Rounding may not ADD a collision: a curve is refused only
            # when it hits and the sharp corner it replaces does not.
            check = lambda curve, sharp: clear(curve) or not clear(sharp)
        Kn, rep = shape.corner_rule(K, float(radius) if rounding else 0.0, fk, np.array(tp[:3]), check=check)
        shape_txt = (f"{len(K)} points, {len(rep['corners'])} corners -> {rep['curves']} curves"
                     f"{''.join(', 1 at %g mm' % r for _g, r in rep['smaller'])}"
                     f"{', ' + str(len(rep['kept'])) + ' kept sharp' if rep['kept'] else ''}"
                     f"{'' if rounding else ' (not rounded: no radius or no envelope given)'}")
        t1 = time.perf_counter()

        # 3. the rounded path's timing: from the cache, or solved now
        timing_key = _sha([self.TMOVE_VERSION, "timing", Kn.tolist(), tool_key])
        row = _row(timing_key)
        if row is not None:
            T = self.tmove_check(row["s"], dt, K[0], caps, tool)
            self._tmove_cache_put(request_key, {"t": timing_key})
            print(f"[tmove] {shape_txt}; timing from the cache: {len(row['s'])} samples, {T:.2f} s; "
                  f"shape {(t1 - t0) * 1000:.0f} ms")
            return _out(row["s"]), dt

        # 4. a nearby path's time law (smove's near match, _chain_fuzzy_get):
        # the same request but for numbers that sit a hair apart
        near_key = _sha([self.TMOVE_VERSION, "near", K[1:].tolist(), float(radius), tp, tool_key[:3]])
        tool_pts = np.round(tool["points"], 3)
        res = self._tmove_near(near_key, Kn, tool_pts, caps, dt, tool)
        if res is not None:
            samples = np.asarray(res.samples, dtype=float).tolist()
            T = self.tmove_check(samples, dt, K[0], caps, tool)
            print(f"[tmove] {shape_txt}; timed like a nearby path in the cache: {len(samples)} samples, {T:.2f} s; "
                  f"shape {(t1 - t0) * 1000:.0f} ms, timing {res.solve_ms:.0f} ms")
            return _out(samples), dt

        res = tmj_lazy.plan(Kn, caps, dt, tool)
        t2 = time.perf_counter()
        if res.status != "ok":
            raise RuntimeError(f"tmove: no trajectory inside the limits ({res.status})")
        samples = np.asarray(res.samples, dtype=float).tolist()
        T = self.tmove_check(samples, dt, K[0], caps, tool)
        self._tmove_cache_put(timing_key, {"s": samples, "kn": np.round(Kn, 4).tolist(), "pts": tool_pts.tolist(), "law": res.law})
        self._tmove_cache_put(request_key, {"t": timing_key})
        near = self._tmove_cache.get(near_key)
        near = [k for k in (json.loads(near)["n"] if near is not None else []) if k != timing_key] + [timing_key]
        self._tmove_cache_put(near_key, {"n": near[-self.IK_CACHE_MAX_PER_KEY:]})
        print(f"[tmove] {shape_txt}; {len(samples)} samples, {T:.2f} s; limit reached: {res.binds}; "
              f"shape {(t1 - t0) * 1000:.0f} ms, timing {(t2 - t1):.1f} s")
        return _out(samples), dt

    def chain_sliver_dedup(self, points):
        """Merge sliver knots (< CHAIN_DEDUP_TOL per joint vs the LAST
        KEPT point) out of a motion chain — not just exact duplicates,
        and never accumulating a run of tiny steps into a real one.

        This is THE canonical chain: certification and the wire must
        both use it. A sliver at the HEAD is the dangerous one — the
        executor (sim SplinePath and the firmware alike) prepends its
        LIVE pose, and a first chord of ~1e-5 deg makes the spline's
        start tangent point along pure landing noise: same commanded
        bytes, visibly different executed path (bench: mount/park
        arcs bulging up to 50 mm, growing run to run). Certifying one
        geometry and sending another is how that bug survived the
        profile-side dedup."""
        pts = [[float(v_) for v_ in p] for p in points]
        out = []
        for p in pts:
            if not out or any(abs(a - b) > self.CHAIN_DEDUP_TOL
                              for a, b in zip(p, out[-1])):
                out.append(p)
        return out if len(out) >= 2 else pts

    @simclock.computing             # computes in real time: the sim speed doesn't stretch it
    def smove_certify(self, points, vel, accel, jerk, dt=0.004, joint_caps=None):
        """Certify ONE smove the way chains are certified: play the
        EXACT S-curve profile over the EXACT SplinePath geometry (the
        executor's own classes) and hold every joint under its cap.
        Without ``joint_caps`` the commanded scalars are uniform
        per-joint caps; with ``joint_caps`` (Recipe.max_vaj_joint,
        sf-scaled 8x[vel,accel,jerk]) each joint is judged against its
        OWN row and the profile is seeded from the table.

        The search is TWO-dimensional: after converging (v, a) into
        the caps, a small deterministic grid also tries higher-v /
        lower-a combinations and keeps the FASTEST feasible one — a
        chain whose binding bend sits at its END is crossed during
        deceleration, so LOWER accel (earlier braking) can buy a much
        higher cruise (bench: the park->toolrack rail). Results cache
        in traj.json (label "smove"); certification never blocks."""
        try:
            pts = self.chain_sliver_dedup(self._hold(points, points[0]))   # j7 held
            if len(pts) < 2:
                return vel, accel, jerk
            caps = None
            if joint_caps is not None:
                caps = [[float(x) for x in row] for row in joint_caps]
                vel = max(row[0] for row in caps)
                accel = max(row[1] for row in caps)
                jerk = min(row[2] for row in caps)
            if self._chain_cache is None:
                self._chain_cache_init()
            _turns = self._chain_j5_turns(pts)
            _sig = None if caps is None else [[round(x, 2) for x in row]
                                             for row in caps]
            _ck = self._chain_key(pts, vel, accel, jerk, 0.0, None, _sig,
                                  _turns, "smove")
            _hit = self._chain_get(_ck)
            # A row without the binding record (joint, kind, ratio,
            # where along the path, and the motion time) predates the
            # split rule: certify once more so the row can drive it.
            if _hit is not None and _hit.get("bound") and isinstance(_hit.get("bind"), dict) and "t" in _hit:
                try:
                    v_, a_, j_ = (float(x) for x in _hit["vaj"][0])
                    self._last_certify = {"vel": v_, "accel": a_, "jerk": j_, "t": float(_hit["t"]),
                                          "bind": dict(_hit["bind"]), "req": [float(vel), float(accel)]}
                    print(f"[traj] smove (cached): vaj [{v_:.0f}, {a_:.0f}, {j_:.0f}] — {_hit['bound']}")
                    return v_, a_, j_
                except Exception:
                    pass
            if getattr(self, "_fw_eval", None) is None:
                self._fw_eval = SimulationAPI()
            sim = self._fw_eval
            path = SplinePath(pts)
            d = float(path.total_len)
            if d <= 0.0:
                return vel, accel, jerk
            t0 = time.perf_counter()
            j_c = float(jerk)

            JOINT = ("j0", "j1", "j2", "j3", "j4", "j5", "rail", "aux")
            rows = [caps[jx] if caps and jx < len(caps) else (float(vel), float(accel)) for jx in range(path.d)]
            cap_v, cap_a = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
            bind = {}   # the worst offender of the LAST measure(): joint, kind, ratio, path fraction

            def measure(v_c, a_c):
                """-> (rv, ra, duration): worst per-joint vel/accel
                ratios vs caps, and the profile duration. Also records
                in ``bind`` WHICH joint binds, on vel or accel, and how
                far along the path — the one fact a slow motion needs
                to explain itself."""
                prof = sim.create_profile(jerk=j_c, accel=a_c, vel=v_c, d=d)
                jerks, ticks = prof.get("jerks", []), prof.get("ticks", [])
                dur = sum(ticks) / float(sim.FREQ)
                if dur <= 0.0 or not ticks:
                    return 0.0, 0.0, 0.0
                m = max(2, int(math.ceil(dur / dt)))
                q = np.minimum(sim.distances(jerks, ticks, np.minimum(np.arange(m + 1) * dur / m, dur)), d)
                st = dur / m
                # every joint at every step: |speed| and |change of speed|
                # over its cap; the first of the worst ones is the bind
                with np.errstate(divide="raise", invalid="raise"):
                    v_ = np.diff(path.positions(q), axis=0) / st
                    over_v = np.abs(v_) / cap_v
                    over_a = np.abs(np.diff(v_, axis=0)) / st / cap_a
                i, jx = np.unravel_index(int(np.argmax(over_v)), over_v.shape)
                rv, rv_at = float(over_v[i, jx]), (int(jx), int(i) / m)
                i, jx = np.unravel_index(int(np.argmax(over_a)), over_a.shape)
                ra, ra_at = float(over_a[i, jx]), (int(jx), (int(i) + 1) / m)
                jx, frac = rv_at if rv >= ra else ra_at
                bind.update(joint=JOINT[jx] if jx < len(JOINT) else f"q{jx}",
                            kind="vel" if rv >= ra else "accel",
                            ratio=round(max(rv, ra), 3), frac=round(frac, 3),
                            arc=round(float(q[min(int(round(frac * m)), m)]) / d, 3))
                return rv, ra, dur

            # 1) converge down into the caps
            v_c, a_c = float(vel), float(accel)
            rv = ra = 0.0
            for _ in range(8):
                rv, ra, dur = measure(v_c, a_c)
                if dur <= 0.0 or (rv <= 1.05 and ra <= 1.05):
                    break
                if rv > 1.05:
                    v_c = max(1.0, v_c / rv)
                if ra > 1.05:
                    a_c = max(1.0, a_c / ra)
                    v_c = max(1.0, v_c / math.sqrt(min(ra, 4.0)))
            best_v, best_a = v_c, a_c
            _, _, best_dur = measure(best_v, best_a)

            # 2) deterministic refinement grid: higher v / lower a can
            # be FASTER when the binding bend is inside the braking
            # zone. Keep the fastest feasible combination.
            for fv in (1.2, 1.45, 1.8):
                for fa in (1.0, 0.7, 0.5, 0.35):
                    cv, ca = min(float(vel), v_c * fv), a_c * fa
                    if ca < 10.0:
                        continue
                    rv2, ra2, dur2 = measure(cv, ca)
                    if dur2 > 0 and rv2 <= 1.05 and ra2 <= 1.05 and dur2 < best_dur:
                        best_v, best_a, best_dur = cv, ca, dur2
            v_c, a_c = best_v, best_a
            measure(v_c, a_c)      # the binding joint of the profile that will run
            bound = (f"bound by {bind.get('joint', '?')} {bind.get('kind', '?')} "
                     f"x{bind.get('ratio', 0.0):.2f} at {bind.get('frac', 0.0):.0%} of the path")

            print(f"[traj] smove certified: vaj [{v_c:.0f}, {a_c:.0f}, "
                  f"{j_c:.0f}] (req [{vel:.0f}, {accel:.0f}]), motion "
                  f"{best_dur:.1f}s, in {(time.perf_counter() - t0) * 1000:.0f} ms — {bound}")
            rec = {"bound": bound, "bind": dict(bind), "t": round(float(best_dur), 3)}
            self._chain_cache_put(_ck, pts, [[v_c, a_c, j_c]], [], [], extra=rec)
            self._last_certify = {"vel": v_c, "accel": a_c, "jerk": j_c, "t": float(best_dur),
                                  "bind": dict(bind), "req": [float(vel), float(accel)]}
            return v_c, a_c, j_c
        except Exception:
            self._last_certify = None
            return vel, accel, jerk   # certification must never block motion

    # ── The split rule ───────────────────────────────────────────────
    # An smove runs ONE profile for its whole chain, and certify picks
    # it from the single worst bend. Whatever put the bend there — a
    # planner detour, a rail reversal, a wrist peak, a recipe nobody
    # has written yet — throttles the entire chain (bna bench,
    # 2026-09-23: a 60 mm rail excursion in a planned path certified a
    # one-metre travel to accel 2 of 800, 26.6 s instead of 3.5). The
    # rule: when the profile is throttled below ``throttle`` of what
    # was requested, cut the chain at the binding knot and certify the
    # halves on their own; keep the cut only if the total, one stop
    # included, beats the whole by ``min_gain``. The whole chain is
    # always a candidate, and the choice is made on certified time,
    # so no motion is ever made slower. Deterministic, journaled.

    @simclock.computing             # computes in real time: the sim speed doesn't stretch it
    def smove_certify_split(self, points, vel, accel, jerk, joint_caps=None,
                            throttle=0.5, min_gain=0.2, max_cuts=2, stop_s=0.1,
                            owner=None, journal=True):
        """``[(chain, (vel, accel, jerk), info), ...]`` — the pieces to
        send, in order, each certified on its own. One piece when the
        chain is not throttled, or when no cut pays. ``info`` is the
        certify record (t, bind, req)."""
        chain = [[float(v) for v in q] for q in points]
        v, a, j = self.smove_certify(chain, vel, accel, jerk, joint_caps=joint_caps)
        info = getattr(self, "_last_certify", None)
        if info is None or len(chain) < 3 or max_cuts <= 0:
            return [(chain, (v, a, j), info)]
        req_v, req_a = info["req"]
        thr = min(v / req_v if req_v else 1.0, a / req_a if req_a else 1.0)
        if thr >= throttle:
            return [(chain, (v, a, j), info)]
        # The binding knot: nearest knot to the bind's arc position.
        seg = [math.sqrt(sum((q[i] - p[i]) ** 2 for i in range(len(p))))
               for p, q in zip(chain, chain[1:])]
        total = sum(seg)
        if total <= 0:
            return [(chain, (v, a, j), info)]
        cum, acc = [0.0], 0.0
        for x in seg:
            acc += x
            cum.append(acc)
        target = float(info["bind"].get("arc", info["bind"].get("frac", 0.5))) * total
        k = min(range(len(chain)), key=lambda i: abs(cum[i] - target))
        k = max(1, min(len(chain) - 2, k))
        left, right = chain[:k + 1], chain[k:]
        vl, al, jl = self.smove_certify(left, vel, accel, jerk, joint_caps=joint_caps)
        il = getattr(self, "_last_certify", None)
        vr, ar, jr = self.smove_certify(right, vel, accel, jerk, joint_caps=joint_caps)
        ir = getattr(self, "_last_certify", None)
        if il is None or ir is None:
            return [(chain, (v, a, j), info)]
        t_split = il["t"] + ir["t"] + float(stop_s)
        gain = 1.0 - t_split / info["t"] if info["t"] > 0 else 0.0
        if journal:
            self.fusion_journal("split", owner=owner, knot=k, of=len(chain),
                                bind=info["bind"].get("joint"), kind=info["bind"].get("kind"),
                                throttle=round(thr, 3), t_whole=round(info["t"], 2),
                                t_split=round(t_split, 2), gain=round(gain, 3),
                                taken=bool(gain >= min_gain))
        if gain < min_gain:
            return [(chain, (v, a, j), info)]
        c = getattr(self, "_fusion_counts", None)
        if c is not None and journal:
            c["split"] = c.get("split", 0) + 1
            c["split_saved_s"] = c.get("split_saved_s", 0.0) + (info["t"] - t_split)
        # Each half may still carry a bend of its own.
        out = self.smove_certify_split(left, vel, accel, jerk, joint_caps=joint_caps,
                                       throttle=throttle, min_gain=min_gain,
                                       max_cuts=max_cuts - 1, stop_s=stop_s, owner=owner, journal=journal)
        out += self.smove_certify_split(right, vel, accel, jerk, joint_caps=joint_caps,
                                        throttle=throttle, min_gain=min_gain,
                                        max_cuts=max_cuts - 1, stop_s=stop_s, owner=owner, journal=journal)
        return out

    @simclock.computing             # computes in real time: the sim speed doesn't stretch it
    def chain_prm(self, points, vel, accel, jerk, corner_cap, padding=None, rail_weight=0.004, dt=0.01, sample=5.0, label="cjmove"):
        """Chain parameters for cjmove tuned for MAXIMUM smoothness
        under the user's caps — derived from the firmware's actual
        execution model (see the _fw_* ports of server/motion.cpp):

        1. Per-corner radius: min(corner_cap, 0.4 * min(adjacent leg
           lengths)) — the firmware's own clamp, computed host-side so
           the executed geometry is KNOWN, not guessed.
        2. When ``padding`` is given, each corner's exact firmware
           curve is validated once at creation against the slimmed
           envelope under the fillet contract: the cut may not
           introduce a collision the sharp corner didn't have. A
           failing corner drops to 0 (the chain passes THROUGH that
           knot, still continuous — geometrically safe, and step 3
           slows for the kink).
        3. TOPP-RA over the TRUE executed path — lines + corner curves
           sampled every ``sample`` units — so per-section (vel,
           accel) reflect real arc curvature: bigger corners earn
           higher corner speeds (v ~ sqrt(accel * r)).

        Returns ``(pts, vajs, corners)`` ready for cjmove: deduped
        waypoints (pts[0] = current pose), one [vel, accel, jerk] and
        one corner per section."""
        try:
            import toppra as ta
            import toppra.constraint as tc
        except ImportError as ex:
            raise RuntimeError(
                "cjmove chain_prm requires toppra (sudo pip3 install toppra)") from ex
        pts = self._hold([[float(v) for v in p] for p in points], points[0])   # j7 held
        # Physical knot merge — see section_vels: ghost legs from
        # encoder noise must not mint crawl-speed micro corners.
        MIN_LEG = 1.0
        merged = [pts[0]]
        for i, q in enumerate(pts[1:], 1):
            if max(abs(a - b) for a, b in zip(q, merged[-1])) < MIN_LEG:
                if i == len(pts) - 1 and len(merged) > 1:
                    merged[-1] = q
                elif i == len(pts) - 1:
                    merged.append(q)
                continue
            merged.append(q)
        pts = [p for i, p in enumerate(merged)
               if i == 0 or any(abs(a - b) > 1e-9 for a, b in zip(p, merged[i - 1]))]
        n_sec = len(pts) - 1
        if n_sec < 1:
            return pts, [], [], []
        t0 = time.perf_counter()

        # ── certification cache (core/traj.json) ─────────────────────
        # Everything below is deterministic in (pts, vaj, corner cap,
        # padding, tool boxes) — the tool-box signature covers the
        # carried payload, the scene stamp covers the static layout.
        # Warm runs replay in ~a millisecond instead of re-verifying
        # (seconds per chain on the Pi). Creation-time validation, the
        # path.json contract.
        if self._chain_cache is None:
            self._chain_cache_init()
        _sig = None
        if padding is not None:
            try:
                _cw, _ct, _cl = self.workspace.compute_collision_boxes(
                    max(0.0, float(padding) - self.PATH_CHECK_PADDING_MARGIN))
                # ALL box sets join the key: corners are validated
                # against the WORLD too — a fillet cut beside an empty
                # slot must not replay when the slot is occupied — and
                # against what rides the arm.
                _sig = (self._path_tool_sig(_ct), self._path_tool_sig(_cw), self._path_tool_sig(_cl),
                        tuple(round(float(v), 2) for v in self._planner_base()))
            except Exception:
                _sig = None
        _turns = self._chain_j5_turns(pts)
        _ck = self._chain_key(pts, vel, accel, jerk, corner_cap, padding, _sig, _turns, label)
        _hit = self._chain_get(_ck)
        if _hit is not None:
            try:
                pts_h = self._hold([[float(v) for v in q] for q in _hit["p"]], pts[0])
                if _turns:
                    for q in pts_h:
                        if len(q) > 5:
                            q[5] += 360.0 * _turns
                vajs_h = [[float(v) for v in q] for q in _hit["vaj"]]
                corners_h = [float(v) for v in _hit["c"]]
                stops_h = [bool(v) for v in _hit["s"]]
                print(f"[traj] {len(pts_h)} pts -> {len(vajs_h)} {label} sections (cached), "
                      f"vels {[round(v[0]) for v in vajs_h]}, "
                      f"in {(time.perf_counter() - t0) * 1000:.0f} ms")
                return pts_h, vajs_h, corners_h, stops_h
            except Exception:
                pass  # malformed row — fall through to a fresh solve

        a_budget_est = float(accel) / 2.0

        def _turn_dot(A, B, C):
            BA = _fw_unit(_fw_vec(A, B, 1.0, -1.0))
            BC = _fw_unit(_fw_vec(C, B, 1.0, -1.0))
            return _fw_inner(BA, BC)   # ~ -1 = straight through, ~ +1 = reversal

        # 0. CRUISE/BRAKE SPLIT: the firmware runs ONE speed plateau
        # per section, so a long leg ending in a small corner would
        # crawl its whole length at corner speed (bench: 204-unit
        # travel at 75 because of a 9-unit exit corner). Insert a
        # collinear knot at the braking point so the leg becomes
        # cruise-section + brake-section. The knot lies ON the
        # validated segment — geometry unchanged.
        out = [pts[0]]
        n_in = len(pts)
        for k in range(n_in - 1):
            A, B = pts[k], pts[k + 1]
            L = _fw_norm(_fw_vec(B, A, 1.0, -1.0))
            # ENTRY-SIDE CUT: the plateau model crosses the entry
            # corner's second half at THIS section's speed, so the
            # whole section is capped at the entry corner speed (the
            # 'e' bind — bench: a 229 travel after a r=9 corner ran the
            # corner's 73 for its whole length). A collinear stub just
            # past the corner pays that price alone; the rest ramps.
            ent_stub = None
            if k > 0 and _turn_dot(pts[k - 1], A, B) >= -0.999:
                leg0 = _fw_norm(_fw_vec(A, pts[k - 1], 1.0, -1.0))
                c_in = min(float(corner_cap), 0.4 * min(leg0, L))
                ent_stub = max(2.5 * c_in, 10.0)
            # EXIT-SIDE CUT (cruise/brake): unchanged logic.
            exit_tail = None
            if k + 2 < n_in:
                leg2 = _fw_norm(_fw_vec(pts[k + 2], B, 1.0, -1.0))
                if _turn_dot(A, B, pts[k + 2]) < -0.999:
                    # STRAIGHT junction — no corner stub needed, but the
                    # exit speed is the DOWNSTREAM plateau, which may be
                    # corner-bound: estimate it from the junction after
                    # next. (Bench: a fused exit leg made this junction
                    # collinear; the old corner-based estimate said "no
                    # split needed" and the 210 travel crawled at the
                    # FAR corner's speed for its whole length.)
                    c_est = 0.0
                    c_next = 0.0
                    if k + 3 < n_in:
                        leg3 = _fw_norm(_fw_vec(pts[k + 3], pts[k + 2], 1.0, -1.0))
                        c_next = min(float(corner_cap), 0.4 * min(leg2, leg3))
                    v_exit_est = math.sqrt(max(a_budget_est * c_next, 1.0))
                else:
                    c_est = min(float(corner_cap), 0.4 * min(L, leg2))
                    v_exit_est = math.sqrt(max(a_budget_est * c_est, 1.0))
                brake = max(0.0, (float(vel) ** 2 - v_exit_est ** 2) / (2.0 * a_budget_est))
                exit_tail = brake + max(2.5 * c_est, 10.0)
            # Place the cuts that fit; both when the leg is long enough.
            cuts = []
            if (ent_stub is not None and exit_tail is not None
                    and L > ent_stub + exit_tail + 20.0):
                cuts = [ent_stub / L, (L - exit_tail) / L]
            elif exit_tail is not None and L > exit_tail + 20.0:
                cuts = [(L - exit_tail) / L]
            elif ent_stub is not None and L > ent_stub + 20.0:
                cuts = [ent_stub / L]
            for f in cuts:
                out.append(_fw_vec(A, B, 1.0 - f, f))
            out.append(list(B))
        pts = out
        n_sec = len(pts) - 1

        # 1. corners: firmware clamp, host-side; straight-through
        # knots (incl. the synthetic split knots) get NO corner — a
        # collinear pass at speed has no curvature to bound, and the
        # blend curve is degenerate there anyway
        legs = [_fw_norm(_fw_vec(pts[k + 1], pts[k], 1.0, -1.0)) for k in range(n_sec)]
        straight = [_turn_dot(pts[k], pts[k + 1], pts[k + 2]) < -0.999
                    for k in range(n_sec - 1)]
        corners = [0.0 if straight[k] else min(float(corner_cap), 0.4 * min(legs[k], legs[k + 1]))
                   for k in range(n_sec - 1)] + [0.0]

        # 2. creation-time validation of the exact corner cuts
        curves = [None] * n_sec
        check = None
        if padding is not None:
            check_pad = max(0.0, float(padding) - self.PATH_CHECK_PADDING_MARGIN)
            cw, ct, cl = self.workspace.compute_collision_boxes(check_pad)
            base_in_world = self._planner_base()
            self.planner.update(scene=self._boxes_to_cubes(cw), gripper=self._boxes_to_cubes(ct), base_in_world=base_in_world,
                                link_boxes=self._link_boxes_to_cubes(cl, base_in_world))
            check = lambda seg: self.planner.check([list(q) for q in seg], rail_weight=rail_weight, joint_weights=self.JOINT_WEIGHTS)
        for k in range(n_sec - 1):
            if corners[k] <= 0:
                continue
            # Largest SAFE arc, not accept-or-reject: a rejected corner
            # forces a sharp pass-through, which cannot be taken at
            # speed — the section then falls to the crawl floor and the
            # whole hop stalls (bench: two sections at vel 1, 45 s).
            # Shrinking keeps most of the benefit, because a smaller
            # arc hugs the sharp path it is replacing and is far more
            # likely to clear whatever the full-size cut hit.
            r_try = corners[k]
            accepted = None
            for _ in range(4):            # r, r/2, r/4, r/8
                c = _fw_create_curve(pts[k], pts[k + 1], pts[k + 2], r_try)
                if check is None or c["length"] <= 0:
                    accepted = c
                    break
                m = max(2, int(math.ceil(c["length"] / sample)))
                arc = ([_fw_curve_point(c, i * (c["length"] / 2) / m, True) for i in range(m + 1)]
                       + [_fw_curve_point(c, i * (c["length"] / 2) / m, False) for i in range(1, m + 1)])
                if check(arc):
                    accepted = c
                    break
                sharp = [c["curveInitial"], list(pts[k + 1]), c["curveFinal"]]
                if not check(sharp):
                    # the sharp corner is no safer — keep the fillet
                    # (same contract as the approach-leg blends)
                    accepted = c
                    break
                r_try *= 0.5
            if accepted is None:
                corners[k] = 0.0          # nothing fits: sharp pass-through
            else:
                corners[k] = accepted["r"]
                curves[k] = accepted

        # 3. Section speeds from the FIRMWARE's own execution model —
        # no profile compression, no iteration. cont() runs ONE speed
        # plateau per section (ramp from the carried speed toward this
        # section's vel, then hold), so the chain's speed sequence is
        # fully determined by per-section target speeds. Those are
        # computed exactly:
        #   - corner limit: per-joint peak curvature of the REAL curve
        #     (sampled from the motion.cpp port) -> v = sqrt(accel/k)
        #   - velocity limit: per-joint tangent components -> chord cap
        #   - backward pass: braking feasibility at the full accel cap
        #   - forward pass: reachability from the previous speed
        # THE ACCEL BUDGET IS SPLIT — BUT ONLY WHERE ARCS EXIST.
        # Tangential ramps and corner curvature superimpose on the same
        # joints (short sections ramp all the way through their
        # corners), so on any section whose traversal crosses an arc
        # each source gets half the cap — their sum provably never
        # exceeds it. A section with NO arc on either side (both
        # adjacent knots collinear, stopped, or chain ends) has zero
        # centripetal demand over its entire length, so its tangential
        # ramps get the FULL cap: the flat 50/50 split was leaving
        # straight legs to brake at half their real capability
        # (achieved acc ~350/600 on every straight-dominated bench
        # chain). Per-section budgets are assigned after the corner
        # geometry is known (see ``a_tan`` below); the centripetal
        # share for the corner bounds stays accel/2.
        a_budget = float(accel) / 2.0
        sec_lens = []
        sec_line_lens = []
        sec_vel_caps = []
        last_c = None
        for k in range(n_sec):
            paths, d_total, cv = _fw_build_section(pts, corners, k, last_c)
            sec_lens.append(d_total)
            sec_line_lens.append(sum(pd for kind, _, pd in paths if kind == "line"))
            v_cap_sec = float("inf")
            for kind, data, pd in paths:
                m = max(2, int(math.ceil(pd / max(sample, 1e-9))) * 2)
                for i in range(m):
                    q0p = _fw_path_pose(paths, min(i * d_total / m, d_total))
                    q1p = _fw_path_pose(paths, min((i + 1) * d_total / m, d_total))
                    ds = d_total / m
                    comp = max(abs(b - a) / ds for a, b in zip(q0p, q1p)) if ds > 0 else 1.0
                    if comp > 1e-9:
                        v_cap_sec = min(v_cap_sec, float(vel) / comp)
                break  # tangent sampled once over the whole section
            sec_vel_caps.append(v_cap_sec if v_cap_sec < float("inf") else float(vel))
            last_c = cv

        # A knot with no arc is one of two things, never a "slow
        # pass-through": either a COLLINEAR knot (zero turn — the
        # cruise/brake split points), which needs no bound at all, or a
        # real direction change that could not be blended, which is a
        # velocity DISCONTINUITY — no speed makes it valid, so the
        # chain STOPS there and a new one starts. That removes both
        # arbitrary constants the old model needed (a 2.5-degree
        # straight/not-straight cliff and a vel=1 crawl floor) and
        # replaces them with the firmware's own cont=0 semantics.
        stops = [False] * n_sec
        stops[-1] = True                       # a chain always ends stopped
        for k in range(n_sec - 1):
            if curves[k] is None and not straight[k]:
                stops[k] = True

        # Per-section tangential accel budget (see the split comment
        # above): full cap on arc-free sections, half where the
        # traversal crosses an entry or exit arc. Certification below
        # remains authoritative either way — it plays the exact
        # firmware profiles and reduces whatever it measures over cap.
        def _has_arc(k):
            ent = k > 0 and curves[k - 1] is not None and curves[k - 1]["length"] > 0
            exi = k < n_sec - 1 and curves[k] is not None and curves[k]["length"] > 0
            return ent or exi
        a_tan = [a_budget if _has_arc(k) else float(accel) for k in range(n_sec)]

        v_corner = []
        for k in range(n_sec - 1):
            c = curves[k]
            if c is None or c["length"] <= 0:
                # collinear (no turn) or a full stop — either way the
                # knot imposes no curvature bound; the stop constraint
                # in the passes below governs.
                v_corner.append((float("inf"), float("inf")))
                continue
            m = max(8, int(math.ceil(c["length"] / max(c["r"] / 8.0, 0.25))))
            arc = ([_fw_curve_point(c, i * (c["length"] / 2) / m, True) for i in range(m + 1)]
                   + [_fw_curve_point(c, i * (c["length"] / 2) / m, False) for i in range(1, m + 1)])
            ds = c["length"] / (2 * m)
            # Pointwise centripetal bounds, one per corner HALF: the
            # first half is crossed at THIS section's plateau, the
            # second half at the NEXT section's plateau (the ramp
            # between them stays under max(v_k, v_{k+1}), which the
            # two bounds cover region-wise; certification guards the
            # residual).
            b1_sq = b2_sq = float("inf")
            for i in range(1, len(arc) - 1):
                a_, b_, c_ = arc[i - 1], arc[i], arc[i + 1]
                kappa = max(abs(x - 2 * y + z) for x, y, z in zip(a_, b_, c_)) / (ds * ds)
                if kappa <= 1e-12:
                    continue
                if i <= m:
                    b1_sq = min(b1_sq, a_budget / kappa)
                else:
                    b2_sq = min(b2_sq, a_budget / kappa)
            v_corner.append((math.sqrt(max(b1_sq, 1.0)) if b1_sq < float("inf") else float(vel),
                             math.sqrt(max(b2_sq, 1.0)) if b2_sq < float("inf") else float(vel)))

        # target per-section speeds: capped by geometry, the exit
        # corner's first half, and the entry corner's second half
        v_t = []
        for k in range(n_sec):
            v_k = sec_vel_caps[k]
            if k < n_sec - 1:
                v_k = min(v_k, v_corner[k][0])
            if k > 0:
                v_k = min(v_k, v_corner[k - 1][1])
            v_t.append(max(1.0, v_k))
        # Braking room is a section's straight-line portion (bench
        # certification caught braking spilling into the arcs); a
        # section that is all curve falls back to its full length.
        def _room(k):
            r = sec_line_lens[k]
            return r if r > 1e-9 else max(sec_lens[k], 1e-9)
        # backward pass: a section that ENDS AT A STOP must brake to 0
        # within its own room (the firmware gives it a move-stop
        # profile); otherwise braking to the next plateau happens in
        # the next section, before its corner arc begins.
        for k in range(n_sec - 1, -1, -1):
            if stops[k]:
                v_t[k] = min(v_t[k], math.sqrt(2.0 * a_tan[k] * _room(k)))
            else:
                v_t[k] = min(v_t[k], math.sqrt(v_t[k + 1] ** 2 + 2.0 * a_tan[k + 1] * _room(k + 1)))
        # forward pass: reachability from the carried speed — a stop
        # resets the carry to zero.
        v_prev = 0.0
        for k in range(n_sec):
            v_t[k] = min(v_t[k], math.sqrt(v_prev ** 2 + 2.0 * a_tan[k] * _room(k)))
            v_prev = 0.0 if stops[k] else v_t[k]

        # binding-constraint tag per section (log diagnosis):
        #   v = geometry vel cap, c = own exit corner, e = entry
        #   corner (previous knot), b = braking for a slower section
        #   ahead, r = reachability ramp from the carried speed
        bind = []
        for k in range(n_sec):
            v = v_t[k]
            tol = 1e-6
            if abs(v - sec_vel_caps[k]) < tol:
                bind.append("v")
            elif k < n_sec - 1 and abs(v - v_corner[k][0]) < tol:
                bind.append("c")
            elif k > 0 and abs(v - v_corner[k - 1][1]) < tol:
                bind.append("e")
            else:
                bind.append("b" if k < n_sec - 1 and v_t[k] > v_t[k + 1] else "r")
        legs = [round(_fw_norm(_fw_vec(pts[k + 1], pts[k], 1.0, -1.0))) for k in range(n_sec)]

        vajs = [[v_t[k], a_tan[k], float(jerk)] for k in range(n_sec)]

        # CERTIFICATION IS AUTHORITATIVE. The analytic model above is a
        # fast estimate; this plays the exact firmware profiles over the
        # exact firmware geometry and measures what the robot would
        # actually command. Where the two disagree the measurement wins:
        # offending sections are reduced (deterministically, by the
        # measured violation ratio) and re-measured. The system must not
        # be able to emit a chain it knows exceeds the caps — a warning
        # was never a guarantee.
        TOL = 1.05
        report = []
        for _ in range(8):
            report = self._fw_verify_chain(pts, vajs, corners, stops)
            worst = 1.0
            for k, (jv, ja_entry, ja_body) in enumerate(report):
                rv = jv / float(vel)
                ra_e = ja_entry / float(accel)
                ra_b = ja_body / float(accel)
                if rv > TOL:
                    vajs[k][0] = max(1.0, vajs[k][0] / rv)
                    worst = max(worst, rv)
                if ra_e > TOL and k > 0:
                    # Entry-half acceleration is the VECTOR SUM of two
                    # sources: centripetal, set by the speed carried in
                    # from the previous section, and tangential, set by
                    # THIS section's accel param when its ramp runs
                    # through the entry curve. Reducing only the former
                    # cannot converge when the latter dominates — the
                    # loop then drives speed to the floor and still
                    # fails (bench: vels [.., 1, ..] then DEGRADED).
                    vajs[k - 1][0] = max(1.0, vajs[k - 1][0] / math.sqrt(min(ra_e, 4.0)))
                    vajs[k][1] = max(1.0, vajs[k][1] / ra_e)
                    worst = max(worst, ra_e)
                if ra_b > TOL:
                    # body: TWO regimes, opposite fixes. When the speed
                    # carried in exceeds this section's own target, the
                    # section is BRAKING and the violation is overshoot
                    # into its exit corner — the entry speed is the
                    # driver, and cutting this section's accel would cut
                    # the very braking authority that resolves it (the
                    # loop then diverges: measured accel RISES as params
                    # fall, runs to the floor, DEGRADED — bench: the
                    # tool-rack -> source-rack travel). Reduce the
                    # upstream speed instead and keep the accel.
                    # Otherwise the violation is this section's own
                    # doing (tangential ramp + own-corner centripetal):
                    # shrink its params by the measured ratio.
                    v_in = vajs[k - 1][0] if k > 0 and not stops[k - 1] else 0.0
                    if v_in > vajs[k][0]:
                        vajs[k - 1][0] = max(1.0, vajs[k - 1][0] / math.sqrt(min(ra_b, 4.0)))
                    else:
                        vajs[k][1] = max(1.0, vajs[k][1] / ra_b)
                        vajs[k][0] = max(1.0, vajs[k][0] / math.sqrt(min(ra_b, 4.0)))
                    worst = max(worst, ra_b)
            if worst <= TOL:
                break
        else:
            # Did not converge: DEGRADE to the always-valid form —
            # stop at every knot, no blends. A stop-to-stop section is
            # within caps by construction, so the guarantee holds even
            # when the model cannot. Loud, because it means the
            # estimate is wrong somewhere worth fixing.
            corners = [0.0] * n_sec
            stops = [True] * n_sec
            # Recompute the speeds for THIS geometry — do not inherit
            # what the failed search left behind. Every section is now
            # a clean stop-to-stop straight line, so its speed is the
            # geometry cap limited by the room it has to accelerate and
            # brake in; carrying the crushed values forward would leave
            # the fallback crawling (bench: 94 s at vels [223, 1, 15]).
            # Stop-to-stop straight lines have no arcs at all, so the
            # tangential budget is the FULL cap here.
            vajs = []
            for k in range(n_sec):
                leg = max(legs[k], 1e-9)
                v_k = min(sec_vel_caps[k], math.sqrt(float(accel) * leg))
                vajs.append([max(1.0, v_k), float(accel), float(jerk)])
            report = self._fw_verify_chain(pts, vajs, corners, stops)
            print(f"[traj] DEGRADED to stop-at-every-knot: certification would not "
                  f"converge within caps (vel {vel:.0f}, acc {accel:.0f}) — model gap, report it")
        jv_max = max(r[0] for r in report) if report else 0.0
        ja_max = max(max(r[1], r[2]) for r in report) if report else 0.0
        n_stop = sum(1 for i, s in enumerate(stops) if s and i < n_sec - 1)
        print(f"[traj] {len(pts)} pts -> {n_sec} {label} sections"
              f"{f' ({n_stop} internal stop)' if n_stop else ''}, "
              f"vels {[round(v[0]) for v in vajs]}, corners {[round(c) for c in corners]}, "
              f"legs {legs}, bind {bind}, "
              f"certified: joint vel {jv_max:.0f}/{vel:.0f}, acc {ja_max:.0f}/{accel:.0f}, "
              f"solved in {(time.perf_counter() - t0) * 1000:.0f} ms")
        _cp = [list(q) for q in pts]
        if _turns:
            for q in _cp:
                if len(q) > 5:
                    q[5] -= 360.0 * _turns
        self._chain_cache_put(_ck, _cp, vajs, corners, stops)
        return pts, vajs, corners, stops

    def _fw_verify_chain(self, pts, vajs, corners, stops=None, dt=0.004):
        """Evaluate the chain with the FIRMWARE's exact math — the
        ported cont()/createProfile section profiles with carried
        velocity over the ported corner geometry — and return, per
        section, the maximum per-joint |velocity| and |acceleration|
        the robot would actually command. No approximation: this IS
        the execution model, sampled at ``dt``."""
        if getattr(self, "_fw_eval", None) is None:
            self._fw_eval = SimulationAPI()
        sim = self._fw_eval
        v_tick, a_tick = 0.0, 0.0
        last_curve = None
        report = []
        n_sec = len(pts) - 1
        for k in range(n_sec):
            paths, d_total, curve = _fw_build_section(pts, corners, k, last_curve)
            to_stop = stops[k] if stops is not None else (k == n_sec - 1)
            prof = sim._fw_profile_cont(vajs[k][2], vajs[k][1], vajs[k][0],
                                        d_total, v_tick, a_tick,
                                        to_stop=to_stop)
            dur = sum(prof["ticks"]) / float(sim.FREQ)
            m = max(2, int(math.ceil(dur / dt)))
            poses = []
            for i in range(m + 1):
                q, _, _ = sim.traverse(prof["jerks"], prof["ticks"],
                                       q0=0.0, v0=v_tick, a0=a_tick,
                                       t=min(i * dur / m, dur))
                poses.append(_fw_path_pose(paths, min(q, d_total)))
            step_t = dur / m if m else dt
            entry_len = paths[0][2] if paths and paths[0][0] == "curve2" else 0.0
            jv = ja_entry = ja_body = 0.0
            prev_v = None
            q_marks = []
            for i in range(m + 1):
                qi, _, _ = sim.traverse(prof["jerks"], prof["ticks"],
                                        q0=0.0, v0=v_tick, a0=a_tick,
                                        t=min(i * dur / m, dur))
                q_marks.append(min(qi, d_total))
            for i, (a, b) in enumerate(zip(poses, poses[1:])):
                v = [(y - x) / step_t for x, y in zip(a, b)]
                jv = max(jv, max(abs(x) for x in v))
                if prev_v is not None:
                    acc_j = max(abs(y - x) / step_t for x, y in zip(prev_v, v))
                    if q_marks[i] <= entry_len:
                        ja_entry = max(ja_entry, acc_j)
                    else:
                        ja_body = max(ja_body, acc_j)
                prev_v = v
            report.append((jv, ja_entry, ja_body))
            v_tick, a_tick = (0.0, 0.0) if to_stop else (prof["vFinal"], 0.0)
            last_curve = curve
        return report

    # The planner's URDF link each robot solid IS. robot_A{k} follows
    # joints[k-1]; the URDF's joint k drives j{k}_link; robot_flange follows
    # joints[5], j6_link. Proven by the link-box placement test: a box
    # attached through this pairing stays within the two models' residual
    # (<= ~20 mm) at every pose tried; any other pairing drifts 100-350 mm.
    LINK_OF_SOLID = {"robot_A1": "j1_link", "robot_A2": "j2_link", "robot_A3": "j3_link",
                     "robot_A4": "j4_link", "robot_A5": "j5_link", "robot_flange": "j6_link"}

    def _link_boxes_to_cubes(self, link_boxes, base_in_world):
        """Link-mounted boxes (compute_collision_boxes: WORLD pose at the
        joints the scene tree holds, plus the robot solid they ride) ->
        ``{planner link: [cube]}``, each cube's pose in the PLANNER's frame
        for that link. The scene tree and the planner's URDF are two models
        of one robot with different link frames, so a box is placed from
        its world pose through the planner's own FK at the same joints —
        never by assuming the two frames coincide."""
        if not link_boxes:
            return {}
        joints = list(self._last_joints) if self._last_joints is not None else list(self._live_joints())
        frames = self.planner.link_frames(joints, base_in_world=list(base_in_world))
        out = {}
        for box in link_boxes:
            link = self.LINK_OF_SOLID[box["link_solid"]]
            T_world = np.array(dorna2.pose.xyzabc_to_T(list(box["pose"])), dtype=float)
            T_world[:3, 3] /= 1000.0                                  # planner frames are in metres
            T_local = np.linalg.inv(frames[link]) @ T_world
            pose = list(dorna2.pose.T_to_xyzabc(T_local))
            pose[0], pose[1], pose[2] = pose[0] * 1000.0, pose[1] * 1000.0, pose[2] * 1000.0
            scale = box["scale"]
            out.setdefault(link, []).append(Planner.create_cube(pose, [scale[0], scale[1], scale[2]]))
        return out

    def _planner_base(self):
        """``base_in_world`` for the planner: the robot's base frame
        (robot_A0 ``input``) at rail zero, in world mm — the planner adds
        the rail travel itself (joints[6] along its aux axis).

        NOT the rail carriage anchor: robot_A0 is bolted to the carriage
        through ``robot_attach`` (carriage hole_1 -> A0 hole_0), 15 mm
        further along the rail on the core chassis. Handing the planner
        the carriage anchor put its whole robot 15 mm behind the real one
        for every check and plan (the axis-gap test in
        workspace.tests.link_boxes reads 0.0 for all six joints with this
        base, 15 mm with the anchor)."""
        T_a0 = np.array(dorna2.pose.xyzabc_to_T(list(self.robot_A0.pose(anchor="input"))), dtype=float)
        if not self.has_rail:
            return [float(v) for v in dorna2.pose.T_to_xyzabc(T_a0)]
        # carriage anchor on the rail base (rail zero) -> carriage frame now -> robot base now:
        # the rail travel cancels, leaving the robot base as it stands at rail zero
        T_anchor = np.array(dorna2.pose.xyzabc_to_T(list(self.rail_base.pose(anchor="carriage"))), dtype=float)
        T_carriage = np.array(dorna2.pose.xyzabc_to_T(list(self.rail_carriage.pose(anchor="center"))), dtype=float)
        T_base0 = T_anchor @ np.linalg.inv(T_carriage) @ T_a0
        return [float(v) for v in dorna2.pose.T_to_xyzabc(T_base0)]

    def planner_robot_boxes(self):
        """The robot as the PLANNER sees it, at the joints the scene tree
        holds: every URDF link's collision box in WORLD mm, placed with the
        same base the planner is given for every check and plan. The viewer
        draws them in yellow with the other collision boxes (Display:
        _robot_box_items), so the two robot models can be compared by eye."""
        joints = list(self._last_joints) if self._last_joints is not None else list(self._live_joints())
        return self.planner.robot_boxes(joints, base_in_world=self._planner_base())

    @staticmethod
    def _boxes_to_cubes(boxes):
        out = []
        for box in boxes:
            try:
                pose = box["pose"]
                scale = box["scale"]
                out.append(
                    Planner.create_cube(list(pose), [scale[0], scale[1], scale[2]])
                )
            except Exception:
                # If a malformed box slips through, skip it rather than failing the whole move
                continue
        return out

    @simclock.computing             # computes in real time: the sim speed doesn't stretch it
    def motion_plan(self, joint, seed=1234, padding=10, gravity_vec=None, gravity_thr=5.0, planner="aitstar", time_limit_sec=10.0, rail_weight=0.004, judge=None):

        """
        Collision-aware joint move:
        - Build collision scene from workspace boxes
        - Update planner with scene/base_in_world/aux_dir/aux_limit
        - Plan from current joints -> target `joint`
        - Execute the returned waypoint list via repeated jmove()

        Returns:
            2  success
            -1 planning failure / empty path
            otherwise: whatever robot_api.jmove returns if it fails
        """

        gravity = False
        if gravity_vec is not None:
            gravity = True

        # -------------------------
        # Build collision scene
        # -------------------------

        scene, tool, tool_boxes, link_boxes = [], [], [], []
        if hasattr(self.workspace, "compute_collision_boxes"):
            world_boxes, tool_boxes, link_boxes = self.workspace.compute_collision_boxes(padding)
            scene = self._boxes_to_cubes(world_boxes)
            tool = self._boxes_to_cubes(tool_boxes)

        # -------------------------
        # Planner update args
        # -------------------------
        # base_in_world is derived from the rail_base pose in world coordinates.
        # If no rail exists, fall back to robot_A0 (robot base link).
        base_solid = self.rail_base

        base_in_world = self._planner_base()


        # -------------------------
        # Plan and execute
        # -------------------------
        start_full = self._live_joints()   # frontier-aware (held tail = its endpoint)
        goal = self._hold([joint], start_full)[0]   # j7 is held — see _hold

        # planner.plan(start, goal): start should match goal dimensionality
        start = start_full[:len(goal)]

        # j5 lives on a circle; the planner's joint space is the
        # canonical (-180, 180]. A wound wrist (j5_infinite, after
        # capping) sits outside it — and OMPL silently CLAMPS an
        # out-of-bounds start to the limit, so every waypoint comes
        # back at ±179 and executing the path unwinds the wrist by
        # whole turns. The wrist roll is mod-360 symmetric, so the
        # geometry of the canonical query is EXACTLY the wound one:
        # plan canonical, then re-carry the turns onto the result.
        # (The goal's carry equals the start's by construction — every
        # target is unwrapped against the live joints, delta ≤ 360 —
        # so subtracting the same carry lands it in canonical range;
        # a mismatched carry fails the plan loudly instead of moving
        # wrong.) Identity on a limited wrist (carry = 0).
        j5_turns = 0
        if len(goal) > 5:
            j5_turns = round((float(start[5]) - self._wrap180(start[5])) / 360.0)
            if j5_turns:
                start = list(start)
                goal = list(goal)
                start[5] = self._wrap180(start[5])
                goal[5] = float(goal[5]) - 360.0 * j5_turns

        def _recarry(path):
            """Wound frame back onto a canonical-space path."""
            if not j5_turns or path is None or not len(path):
                return path
            out = [list(p) for p in path]
            for p in out:
                if len(p) > 5:
                    p[5] = float(p[5]) + 360.0 * j5_turns
            return out

        # -------------------------
        # Path cache (core_path.json) — hit = return (validated at creation)
        # -------------------------
        if self._path_cache is None:
            self._path_cache_init()
        path_sig = self._path_tool_sig(tool_boxes)
        if path_sig is not None:
            cached = self._path_cache_get(start, goal, path_sig)
            if cached is not None:
                # THE replay/fresh distinction: a hop that looks
                # different run to run is almost always a cache MISS
                # re-solved by the sampling planner. Journal both sides
                # so the question is answered by the log, not by eye.
                self.fusion_journal("plan", cached=True, wp=len(cached),
                                    excursion=self._path_excursion(cached))
                return _recarry(cached)

        start_time = time.perf_counter()

        self.planner.update(scene=scene, gripper=tool, base_in_world=list(base_in_world),
                            link_boxes=self._link_boxes_to_cubes(link_boxes, base_in_world))
        # Loud diagnosis for a doomed solve: a start inside the padded
        # envelope means the PREVIOUS motion ended inside a box (its
        # exit should have auto-lifted) — the planner would silently
        # burn its whole budget and report NO PATH.
        try:
            if not self.planner.check([list(start), list(start)], rail_weight=rail_weight, joint_weights=self.JOINT_WEIGHTS):
                print("[plan] START is inside the collision envelope — the previous "
                      "motion ended inside a box (exit not lifted?)")
        except Exception:
            pass

        # -------------------------
        # ONE solve pipeline: direct connection, else OMPL. Either way
        # the result is recorded below and replays from the cache.
        # -------------------------
        # Direct: if the straight joint segment start→goal clears the
        # padded envelope, it IS the path — the same segment a bare
        # jmove would drive, now collision-certified. OMPL's informed
        # planners only SOMETIMES converge to it within budget; this
        # makes it a guarantee.
        # pp branch: AIT* @ 10s is the platform default for the OMPL
        # fallback (requires the pp path_planning build — planner
        # selection + honored time budget + GIL release).
        # rail_weight=0.004 makes rail travel ~2.5x cheaper than stock
        # in the path-length metric so paths slide the bench instead of
        # contorting the arm.
        gv = gravity_vec if gravity_vec is not None else [0, 0, 1]
        res = None
        try:
            if self.planner.check([list(start), list(goal)], gravity=gravity,
                                  gravity_vec=gv, gravity_thr=gravity_thr,
                                  rail_weight=rail_weight,
                                  joint_weights=self.JOINT_WEIGHTS):
                res = [list(start), list(goal)]
        except Exception:
            res = None
        if res is None:
            res = self.planner.plan(start, goal, seed=seed, gravity=gravity, gravity_vec=gravity_vec, gravity_thr=gravity_thr, planner=planner, time_limit_sec=time_limit_sec, rail_weight=rail_weight, joint_weights=self.JOINT_WEIGHTS)

        end_time = time.perf_counter()
        execution_time = end_time - start_time

        # The planner returns numpy waypoints. Convert to plain Python
        # floats at the boundary — motion_plan's contract is a list of
        # joint lists. Leaking ndarrays downstream breaks the real SDK:
        # dorna2's play() does ``_msg[key] == None`` on the command dict,
        # which is an ambiguous elementwise comparison on an array (and
        # the command must be JSON-serializable anyway).
        if res is not None and len(res):
            res = [[float(v) for v in p] for p in res]
            # Sparse execution: decimate to the essential corners so the
            # smove spline flows instead of hugging the dense polyline.
            # The collision gate runs PER SEGMENT inside the decimation
            # (see _decimate_path): a failing span splits and its halves
            # retry, so free-space travel goes sparse while only the
            # spans that hug an obstacle stay dense. The gate checks a
            # slightly slimmer envelope (padding - margin): OMPL
            # validates sampled points along segments, so the solved
            # path may graze the full envelope within one resolution
            # step — the margin absorbs that. This is the ONE
            # validation a stored row ever gets (creation-time).
            excursion_raw = self._path_excursion(res)
            clamped = False
            if len(res) > 2:
                try:
                    check_pad = max(0.0, padding - self.PATH_CHECK_PADDING_MARGIN)
                    cw, ct, cl = self.workspace.compute_collision_boxes(check_pad)
                    self.planner.update(scene=self._boxes_to_cubes(cw), gripper=self._boxes_to_cubes(ct), base_in_world=list(base_in_world),
                                        link_boxes=self._link_boxes_to_cubes(cl, base_in_world))
                    seg_ok = lambda seg: self.planner.check(seg, gravity=gravity, gravity_vec=gv,
                                                            gravity_thr=gravity_thr, rail_weight=rail_weight,
                                                            joint_weights=self.JOINT_WEIGHTS)
                    # THE MONOTONE RULE — no joint doubles back inside a
                    # hop unless the straight way is blocked (see
                    # _clamp_excursion). ``judge(path) -> seconds`` (the
                    # caller's certified time for a candidate) decides
                    # between the planner's path and the re-profiled
                    # one: the faster wins, so the rule can never make a
                    # hop slower. Without a judge the re-profiled path
                    # wins when the check passes.
                    # The rule is judged on the DECIMATED polyline — the
                    # geometry that is executed — never on the planner's
                    # dense sampling. The dense path carries the B-spline's
                    # wiggles in every joint; re-profiling it keeps those
                    # wiggles in the joints it does not touch, and ONE of
                    # its hundreds of segments grazing the envelope refused
                    # the whole rule while the executed corners were clear
                    # (bna bench 2026-09-23: rack C8 -> vortex, the dense
                    # re-profile failed one check out of 320 and the 60 mm
                    # rail loop shipped; the same hop's 6-corner re-profile
                    # passes every segment).
                    orig_d = self._decimate_path(res, self.PATH_DECIMATE_EPS, check=seg_ok)
                    mono, clamped = self._clamp_excursion(orig_d, seg_ok)
                    if clamped:
                        mono_d = self._decimate_path(mono, self.PATH_DECIMATE_EPS, check=seg_ok)
                        if judge is not None:
                            try:
                                t_o, t_m = float(judge(orig_d)), float(judge(mono_d))
                            except Exception:
                                t_o, t_m = 0.0, 1.0
                            if t_m < t_o:
                                res, clamped = mono_d, True
                            else:
                                res, clamped = orig_d, False
                            self.fusion_journal("monotone", t_planner=round(t_o, 2),
                                                t_monotone=round(t_m, 2), taken=bool(t_m < t_o))
                        else:
                            res = mono_d
                    else:
                        res = orig_d
                except Exception:
                    pass  # keep the dense path
            # Record EVERY solved hop — direct and OMPL alike. One
            # pipeline, one record: the next call replays from the
            # cache instead of re-deriving.
            if path_sig is not None:
                self._path_cache_put(start, goal, path_sig, res)
        else:
            print(f"[plan] {planner}@{time_limit_sec:g}s: NO PATH in {execution_time:.1f}s "
                  f"start={[round(v, 1) for v in start]} goal={[round(v, 1) for v in goal]}")

        self.fusion_journal("plan", cached=False, wp=len(res) if res else 0,
                            ms=round(execution_time * 1000),
                            excursion=self._path_excursion(res) if res else None,
                            excursion_raw=(excursion_raw if res else None),
                            monotone=(clamped if res else None))
        return _recarry(res)

    def _clamp_excursion(self, path, check):
        """THE MONOTONE RULE for a planned hop: every joint moves
        monotonically from its start value to its goal value. A joint
        whose planned path doubles back mid-hop — beyond the endpoints'
        span or inside it — is re-profiled to move linearly, in path
        arc length, from its start to its goal (every other joint keeps
        the planner's path), and the result is kept only if every
        segment of the new polyline passes ``check``, the planner's
        own validity gate. Returns ``(path, changed)``.

        Why: the sampling planner's first solution wanders, and its
        clean-ups (reduceVertices, ropeShortcutPath, smoothBSpline)
        judge by the planner's path-length metric, in which the rail
        is nearly free (rail_weight 0.004) — a rail loop costs nothing
        there and survives them, while for the robot a mid-travel
        reversal is the single worst bend a chain can carry (bna bench,
        2026-09-23: rail 310 -> 131 -> 191 on a hop to 191, certified
        to accel 2, 26.6 s). Why linear and not a hold: holding the
        joint until the path catches up parks it on a plateau, and a
        joint stopping and restarting inside a chain is itself a bend
        (sim: a loop inside the span went from accel 5 to 7 held, to
        full speed re-profiled). A hop runs between two clearance
        points; nothing in it should double back unless it must to get
        round an obstacle, and "must" is decided by the same collision
        check the planner uses, on the re-profiled path. Anything the
        check refuses keeps the planner's path as it was. Deterministic."""
        if not path or len(path) < 3 or check is None:
            return path, False
        s, g = path[0], path[-1]
        n = len(s)
        eps = 1e-6
        # arc length of the planner's path, the parameter every re-profiled joint follows
        cum = [0.0]
        for a, b in zip(path, path[1:]):
            cum.append(cum[-1] + math.sqrt(sum((y - x) ** 2 for x, y in zip(a, b))))
        total = cum[-1]
        if total <= 0:
            return path, False
        out = [list(q) for q in path]
        changed = False
        for j in range(n):
            up = g[j] >= s[j]
            lo, hi = min(s[j], g[j]), max(s[j], g[j])
            backtracks = any(((b[j] < a[j] - eps) if up else (b[j] > a[j] + eps))
                             for a, b in zip(path, path[1:]))
            beyond = any(q[j] < lo - eps or q[j] > hi + eps for q in path)
            if not (backtracks or beyond):
                continue
            for k in range(1, len(out) - 1):
                out[k][j] = s[j] + (g[j] - s[j]) * (cum[k] / total)
            changed = True
        if not changed:
            return path, False
        dedup = [out[0]]
        for q in out[1:]:
            if max(abs(a - b) for a, b in zip(q, dedup[-1])) > eps:
                dedup.append(q)
        if len(dedup) < 2:
            return path, False
        for a, b in zip(dedup, dedup[1:]):
            try:
                if not check([list(a), list(b)]):
                    return path, False       # blocked: the detour was needed
            except Exception:
                return path, False
        return dedup, True

    @staticmethod
    def _path_excursion(pts):
        """Max distance any joint travels BEYOND the straight span
        between the path's endpoints (deg/mm) — the number that says
        'this hop swung somewhere the endpoints never asked for'.
        0 on a monotone path."""
        try:
            worst = 0.0
            for j in range(len(pts[0])):
                col = [float(p[j]) for p in pts]
                a, b = col[0], col[-1]
                worst = max(worst, max(col) - max(a, b), min(a, b) - min(col))
            return round(max(worst, 0.0), 2)
        except Exception:
            return None

    def check_collision(self, j, internal=True):
        """Collisions at joints ``j``; an empty list means none.

        ``internal=True`` (default): the robot against ITSELF only (arm,
        tool, held item). The bench is NOT checked. IK uses this on
        purpose: a pick / place pose is inside the station's collision
        box, so a bench check would refuse every one of them. The travel
        to the station is checked against the bench by the path planner.

        ``internal=False``: the bench too. Use this to ask "is this pose
        free?" for a pose out in the open."""
        scene = []
        tool = []
        link_boxes = []
        padding = 0
        if hasattr(self.workspace, "compute_collision_boxes"):
            world_boxes, tool_boxes, link_boxes = self.workspace.compute_collision_boxes(padding)
            for box in world_boxes:
                try:
                    pose = box["pose"]
                    scale = box["scale"]
                    scene.append(
                        Planner.create_cube(pose, [scale[0], scale[1], scale[2]])
                    )
                except Exception:
                    # If a malformed box slips through, skip it rather than failing the whole move
                    continue

            for box in tool_boxes:
                try:
                    pose = box["pose"]
                    scale = box["scale"]
                    tool.append(
                        Planner.create_cube(pose, [scale[0], scale[1], scale[2]])
                    )
                except Exception:
                    # If a malformed box slips through, skip it rather than failing the whole move
                    continue

        #print("world box: ", world_boxes)
        #print("tool box: ", tool_boxes)
        # -------------------------
        # Planner update args
        # -------------------------
        # base_in_world is derived from the rail_base pose in world coordinates.
        # If no rail exists, fall back to robot_A0 (robot base link).
        base_solid = self.rail_base

        base_in_world = self._planner_base()

        self.planner.update(
            scene=scene,
            gripper=tool,
            base_in_world=list(base_in_world),
            link_boxes=self._link_boxes_to_cubes(link_boxes, base_in_world),
        )

        # State-space queries speak canonical j5 (same rule as IK
        # candidates and motion_plan): a wound wrist (j5_infinite)
        # would trip the planner's ±179 limit check as a phantom
        # "j5_limit" hit even though the geometry — roll is mod-360
        # symmetric — is identical. Identity on a limited wrist.
        j = list(j)
        if len(j) > 5:
            j[5] = self._wrap180(j[5])

        return self.planner.check_collision(j,internal)



# ── lmove path math ─────────────────────────────────────────────────────
# The tested lmove interpolation, shared by SimulationAPI.lmove (which
# executes it tick by tick) and Core.lmove_points (which samples it as
# smove waypoints): straight TCP line in Cartesian space, linear wrist
# (j3..j5) + rail interpolation, nearest-branch closed-form IK chained
# point to point.

_PI = np.pi
_PI2 = np.pi / 2.0

_DORNA_TA_DH = {
    "a":     np.array([0.0, 80.0, 210.0, 0.0, 0.0, 0.0, 0.0], dtype=float),
    "d":     np.array([230.018, 0.0, 0.0, 41.80, 175.0, -89.0, 35.0], dtype=float),
    "alpha": np.array([0.0, _PI2, 0.0, _PI2, _PI2, _PI2, 0.0], dtype=float),
    "delta": np.array([0.0, 0.0, 0.0, _PI2, _PI, _PI, 0.0], dtype=float),
    "limit_n": np.array([-185.0, -150.0, -160.0, -175.0, -185.0, -180.0], dtype=float),
    "limit_p": np.array([ 175.0,  210.0,  200.0,  185.0,  175.0,  180.0], dtype=float),
}


def _dh_T_i(joint, i):
    delta = _DORNA_TA_DH["delta"][i]
    alpha = _DORNA_TA_DH["alpha"][i]
    ai    = _DORNA_TA_DH["a"][i]
    di    = _DORNA_TA_DH["d"][i]

    ct = np.cos(joint + delta)
    st = np.sin(joint + delta)
    ca = np.cos(alpha)
    sa = np.sin(alpha)

    res = np.array([
        [ ct,     -st * ca,  st * sa,  ai * ct],
        [ st,      ct * ca, -ct * sa,  ai * st],
        [ 0.0,          sa,       ca,      di ],
        [ 0.0,         0.0,      0.0,     1.0 ]
    ], dtype=float)

    return res


def _solve_cs_equation(aa, bb, cc, i):
    # solving equation: aa + bb*cos(theta) + cc*sin(theta) = 0
    delta = cc * cc * (-aa * aa + bb * bb + cc * cc)

    if delta < 0:
        return None
    if bb == 0.0 and cc == 0.0:
        return None
    if bb == 0.0:
        s1 = -aa / cc
        if abs(s1) > 1.0:
            return None
        c1 = np.sqrt(1.0 - s1 * s1)
        if i == 1:
            c1 = -c1
        return c1, s1
    if cc == 0.0:
        c1 = -aa / bb
        if abs(c1) > 1.0:
            return None
        s1 = np.sqrt(1.0 - c1 * c1)
        if i == 1:
            s1 = -s1
        return c1, s1

    if i == 0:
        c1 = (-aa * bb + np.sqrt(delta)) / (bb * bb + cc * cc)
    else:
        c1 = (-aa * bb - np.sqrt(delta)) / (bb * bb + cc * cc)

    s1 = -(aa + bb * c1) / cc

    return c1, s1


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def _wrap_to_limits(q, qmin, qmax):
    # shift by 2π until within [qmin, qmax)
    two_pi = 2.0 * np.pi
    while q >= qmax:
        q -= two_pi
    while q < qmin:
        q += two_pi
    return q


def _angle_distance(a, b):
    # shortest angular distance between angles a and b (radians)
    d = a - b
    d = (d + np.pi) % (2.0 * np.pi) - np.pi
    return d


def _joint_space_distance(q, qref):
    # simple Euclidean norm of wrapped angular differences over 6 joints
    diffs = [_angle_distance(q[k], qref[k]) for k in range(6)]
    return float(np.linalg.norm(diffs))


# ── cmove: the firmware's circle (server/motion.cpp createCircle /
# traverse, pathType 1), ported verbatim. The circle lives in the first
# ``dim`` components of the 8-vector (default 3: x, y, z of the xyzj
# vector — or j0, j1, j2 in joint space); every component from ``dim``
# on moves LINEARLY with the arc length, exactly like the firmware's
# lineA_/lineB_ terms. ``turn`` adds whole extra revolutions.

_FW_AXES = 8


def _fw_create_circle(initial, final, middle, dim, turn):
    """Motion::createCircle — the circle through ``initial`` (A),
    ``middle`` (C) and ``final`` (B), traversed A -> C -> B.

    Returns the path dict the traverse reads: centre ``p0``, in-plane
    basis ``r1`` (A - p0) and ``r4`` (the perpendicular of length r
    pointing toward C's side), radius ``r``, arc length ``d`` and the
    linear terms for the components outside the circle's ``dim``.

    Two degeneracies the firmware does not guard (it divides by zero
    and commands NaN): collinear or coincident points, which have no
    circle — raised as ValueError; and B diametrically opposite A,
    where the firmware's perpendicular vanishes — resolved through C,
    the only point that still says which way round."""
    n = _FW_AXES
    A = [float(initial[i]) if i < dim else 0.0 for i in range(n)]
    B = [float(final[i]) if i < dim else 0.0 for i in range(n)]
    C = [float(middle[i]) if i < dim else 0.0 for i in range(n)]
    a = [A[i] - C[i] for i in range(n)]
    b = [B[i] - C[i] for i in range(n)]
    dot = lambda u, v: sum(x * y for x, y in zip(u, v))
    a_a, b_b, a_b = dot(a, a), dot(b, b), dot(a, b)
    den = 2.0 * (a_a * b_b - a_b * a_b)
    if abs(den) < 1e-12:
        raise ValueError("cmove: start, midpoint and target are collinear or coincide — no circle through them")
    p0 = [(b_b * (a_a - a_b) * a[i] - a_a * (a_b - b_b) * b[i]) / den + C[i] for i in range(n)]
    r1 = [A[i] - p0[i] for i in range(n)]
    r = math.sqrt(dot(r1, r1))
    r2 = [B[i] - p0[i] for i in range(n)]
    r1_r2 = dot(r1, r2)
    r3 = [r2[i] - (r1_r2 / (r * r)) * r1[i] for i in range(n)]
    n3 = math.sqrt(dot(r3, r3))
    r5 = [C[i] - p0[i] for i in range(n)]
    if n3 < 1e-9 * r:
        # A and B antipodal: r3 == 0 in the firmware. Take C's own
        # in-plane perpendicular instead — same construction, C for B.
        r1_r5 = dot(r1, r5)
        r3 = [r5[i] - (r1_r5 / (r * r)) * r1[i] for i in range(n)]
        n3 = math.sqrt(dot(r3, r3))
    r4 = [(r / n3) * r3[i] for i in range(n)]
    cos_t_b = min(max(-1.0, r1_r2 / (r * r)), 1.0)
    t_b = math.acos(cos_t_b)
    if dot(r4, r5) < 0 or math.acos(min(max(-1.0, dot(r1, r5) / (r * r)), 1.0)) > t_b:
        r4 = [-v for v in r4]
        t_b = 2.0 * math.pi - t_b
    d = r * (2.0 * math.pi * int(turn) + t_b)
    lineA = [0.0 if i < dim else float(initial[i]) for i in range(n)]
    lineB = [0.0 if i < dim else (float(final[i]) - float(initial[i])) / d for i in range(n)]
    return {"p0": p0, "r1": r1, "r4": r4, "r": r, "d": d, "dim": int(dim),
            "lineA": lineA, "lineB": lineB}


def _fw_circle_traverse(path, q):
    """Motion::traverse for pathType 1 — the 8-vector at arc length q."""
    t0 = q / path["r"]
    c, sn = math.cos(t0), math.sin(t0)
    out = []
    for i in range(_FW_AXES):
        if i < path["dim"]:
            out.append(path["p0"][i] + path["r1"][i] * c + path["r4"][i] * sn)
        else:
            out.append(path["lineA"][i] + q * path["lineB"][i])
    return out


_FW_XYZ_KEYS = ("x", "y", "z", "a", "b", "c", "d", "e")


def _fw_target_position(kw, prefix, cur_joints, cur_xyz, rel, kinematic):
    """Motion::calculateTargetPosition for one point — the target
    (``prefix`` "") or the midpoint (``prefix`` "m"): joints ``j0..j7``
    win over a pose ``x..e``; absent components are the CURRENT ones
    (absolute) or a zero delta (``rel``); a pose resolves to the joint
    branch nearest the current joints. Returns (joints, xyz) as
    8-vectors, xyz = [x, y, z, a, b, c, rail, aux]."""
    jk = [f"{prefix}j{i}" for i in range(_FW_AXES)]
    xk = [f"{prefix}{k}" for k in _FW_XYZ_KEYS]
    if any(k in kw for k in jk):
        tar = [cur_joints[i] + float(kw[jk[i]]) if (rel and jk[i] in kw)
               else (float(kw[jk[i]]) if jk[i] in kw else cur_joints[i])
               for i in range(_FW_AXES)]
        # cur_xyz is None for a joint-space arc to joint targets: no
        # pose is needed then, so none is computed (no tool involved).
        xyz = (list(kinematic.fw(tar[:6]))[:6] + tar[6:8]) if cur_xyz is not None else None
        return tar, xyz
    if any(k in kw for k in xk):
        if cur_xyz is None:
            raise ValueError("cmove: a pose needs the current pose — internal, cur_xyz missing")
        xyz = [cur_xyz[i] + float(kw[xk[i]]) if (rel and xk[i] in kw)
               else (float(kw[xk[i]]) if xk[i] in kw else cur_xyz[i])
               for i in range(_FW_AXES)]
        for i in (3, 4, 5):
            xyz[i] = -((-xyz[i] + 180.0) % 360.0 - 180.0)     # adjustDegree
        # dorna2's inv returns an (n, 6) array — with joint_current the
        # single nearest branch, the firmware's XYZToJoints choice.
        sol = np.asarray(kinematic.inv(list(xyz[:6]), joint_current=list(cur_joints[:6])), dtype=float)
        if sol.size == 0 or not np.all(np.isfinite(sol)):
            raise ValueError(f"cmove: {'midpoint' if prefix else 'target'} pose {xyz[:6]} is out of reach")
        tar = [float(v) for v in sol.reshape(-1, 6)[0]] + xyz[6:8]
        return tar, xyz
    raise ValueError(f"cmove: no {'midpoint' if prefix else 'target'} given "
                     f"({'mj0..mj7 or mx..me' if prefix else 'j0..j7 or x..e'})")


def _fw_xyzj(xyz, joints):
    """xyzabc_and_joints_to_xyzj — x, y, z from the pose, j3, j4, j5
    from the joints, rail and aux from the pose's tail."""
    return [joints[i] if i in (3, 4, 5) else xyz[i] for i in range(_FW_AXES)]


def _xyzj_to_joints(xyzj, curJoints, tool_pose, kinematic):

    T_tool = dorna2.pose.xyzabc_to_T(tool_pose)
    T345 = np.eye(4)
    temp1 = None
    temp2 = None

    xyz = np.array([xyzj[0], xyzj[1], xyzj[2]], dtype=float)
    j345 = np.deg2rad([xyzj[3], xyzj[4], xyzj[5]])

    for i in range(4, 8):
        if i < 7:
            temp1 = _dh_T_i(j345[i - 4], i)
        else:
            temp1 = T_tool
        temp2 = T345.copy()
        T345 = temp2 @ temp1

    lx = T345[0, 3]
    ly = T345[2, 3]
    lz = T345[1, 3]
    lxy = np.sqrt(lx * lx + ly * ly)

    j0 = 0.0
    j1 = 0.0
    j2 = 0.0
    j3 = j345[0]
    j4 = j345[1]
    j5 = j345[2]

    a2 = _DORNA_TA_DH["a"][1]
    a3 = _DORNA_TA_DH["a"][2]
    d1 = _DORNA_TA_DH["d"][0]
    d4 = _DORNA_TA_DH["d"][3]
    d5 = _DORNA_TA_DH["d"][4]
    d6 = _DORNA_TA_DH["d"][5]
    d7 = _DORNA_TA_DH["d"][6]

    jointMin_ = np.deg2rad(_DORNA_TA_DH["limit_n"][:6])
    jointMax_ = np.deg2rad(_DORNA_TA_DH["limit_p"][:6])

    num_res = 0
    res = []

    rhoxyz = float(np.hypot(xyz[0], xyz[1]))
    nz = xyz[2] - d1
    lz = T345[1, 3] + d4

    T00, T01, T02, T03 = T_tool[0][0], T_tool[0][1], T_tool[0][2], T_tool[0][3]
    T10, T11, T12, T13 = T_tool[1][0], T_tool[1][1], T_tool[1][2], T_tool[1][3]
    T20, T21, T22, T23 = T_tool[2][0], T_tool[2][1], T_tool[2][2], T_tool[2][3]

    for idx_j0 in range(2):
        for idx_j2 in range(2):
            j0 = np.arctan2(xyz[1], xyz[0])

            if abs(rhoxyz) < abs(lz):
                continue
            nxy = np.sqrt(rhoxyz * rhoxyz - lz * lz)

            dj0 = np.arctan2(lz, nxy)

            if (idx_j0 % 2) == 0:
                j0 += dj0
            else:
                j0 += -dj0 + np.pi

            j0 = _wrap_to_limits(j0, jointMin_[0], jointMax_[0])

            if idx_j0 != 0:
                nxy = -nxy

            nxy += -a2
            dis = float(np.hypot(nxy, nz))

            if dis > a3 + lxy + 1e-5:
                continue

            j1 = np.arctan2(nz, nxy)
            arg = (a3 * a3 + dis * dis - lxy * lxy) / (2.0 * a3 * dis)
            phi = np.arccos(_clamp(arg, -1.0, 1.0))

            if idx_j2 == 0:
                j1 += phi
            else:
                j1 += -phi

            j1 = _wrap_to_limits(j1, jointMin_[1], jointMax_[1])

            for idx_j3 in range(2):
                cj2_sj2 = _solve_cs_equation(
                    d1 + a3 * np.sin(j1) - xyz[2],
                    np.sin(j1) * (d5 + (d7 + T23) * np.cos(j4) - T03 * np.cos(j5) * np.sin(j4) + T13 * np.sin(j4) * np.sin(j5))
                    + np.cos(j1) * (-np.sin(j3) * (d6 + T13 * np.cos(j5) + T03 * np.sin(j5))
                    + np.cos(j3) * (T03 * np.cos(j4) * np.cos(j5) + (d7 + T23) * np.sin(j4) - T13 * np.cos(j4) * np.sin(j5))),
                    np.cos(j1) * (d5 + (d7 + T23) * np.cos(j4) - T03 * np.cos(j5) * np.sin(j4) + T13 * np.sin(j4) * np.sin(j5))
                    + np.sin(j1) * (np.sin(j3) * (d6 + T13 * np.cos(j5) + T03 * np.sin(j5))
                    - np.cos(j3) * (T03 * np.cos(j4) * np.cos(j5) + (d7 + T23) * np.sin(j4) - T13 * np.cos(j4) * np.sin(j5))),
                    idx_j3
                )

                if cj2_sj2 is None:
                    continue

                cj2, sj2 = cj2_sj2
                j2 = np.arctan2(sj2, cj2)
                j2 = _wrap_to_limits(j2, jointMin_[2], jointMax_[2])

                res.append([j0, j1, j2, j3, j4, j5])
                num_res += 1

    best_ans_idx = -1
    best_ans_dis = 1e9

    current_joint = np.deg2rad([
        curJoints[0], curJoints[1], curJoints[2],
        curJoints[3], curJoints[4], curJoints[5]
    ])

    for i in range(num_res):

        kinematic.set_tcp_xyzabc(tool_pose)
        xyz_tmp = kinematic.fw(np.rad2deg(res[i]))

        res_xyz = np.array([xyz_tmp[0] - xyz[0], xyz_tmp[1] - xyz[1], xyz_tmp[2] - xyz[2]], dtype=float)
        l = float(res_xyz @ res_xyz)
        if l > 1e-4:
            continue

        dis_to_current = _joint_space_distance(res[i], current_joint)

        if dis_to_current < best_ans_dis and (current_joint[2] - 0.03) * res[i][2] > 0.0:
            best_ans_idx = i
            best_ans_dis = dis_to_current

    if best_ans_idx == -1:
        return None

    out = np.zeros(8, dtype=float)
    out[:6] = np.rad2deg(res[best_ans_idx][:6])
    out[6] = xyzj[6]
    out[7] = xyzj[7]

    # we do a sanity check on the ouput.
    # first we find the x,y,z of the output joints
    kinematic.set_tcp_xyzabc(tool_pose)
    fk = kinematic.fw(out[:6])
    dx = fk[0] - xyzj[0]
    dy = fk[1] - xyzj[1]
    dz = fk[2] - xyzj[2]
    err = math.sqrt(dx*dx + dy*dy + dz*dz)
    return out


def lmove_path_points(kinematic, joint_from, joint_to, tool_pose=[0, 0, 0, 0, 0, 0], step=5.0):
    """Sample the lmove path joint_from → joint_to, one point every
    ``step`` (mm in the xyzj metric) — the SAME tested interpolation
    the sim lmove executes, chained sample to sample for branch
    continuity. Returns a list of 8-dof joint lists ending exactly at
    joint_to, or None on IK failure."""
    cur = list(joint_from)
    tgt = list(joint_to)
    kinematic.set_tcp_xyzabc(tool_pose)
    cur_xyz = kinematic.fw(cur[0:6])
    tgt_xyz = kinematic.fw(tgt[0:6])

    cur_xyzj = [cur_xyz[0], cur_xyz[1], cur_xyz[2], cur[3], cur[4], cur[5], cur[6], cur[7]]
    tgt_xyzj = [tgt_xyz[0], tgt_xyz[1], tgt_xyz[2], tgt[3], tgt[4], tgt[5], tgt[6], tgt[7]]

    delta = [t - c for c, t in zip(cur_xyzj, tgt_xyzj)]
    d = math.sqrt(sum(di * di for di in delta))
    if d <= 0.0:
        return [tgt]

    n = max(1, math.ceil(d / step))
    points = []
    prev = cur
    for k in range(1, n + 1):
        if k == n:
            points.append([float(v) for v in tgt])  # exact final value
            break
        xyzj = [c + di * k / n for c, di in zip(cur_xyzj, delta)]
        J = _xyzj_to_joints(xyzj, prev, tool_pose, kinematic)
        if J is None:
            return None
        J = [float(v) for v in J]
        points.append(J)
        prev = J
    return points


def blend_path_points(kinematic, points, junctions, radius, tool_pose=[0, 0, 0, 0, 0, 0], step=5.0, check=None):
    """Round the corners of a fused waypoint path with quadratic-Bezier
    fillets, blended directly in JOINT space.

    ``check(waypoints) -> bool`` (a collision gate, run ONCE at
    creation) enforces one rule per fillet: THE ARC MAY NOT INTRODUCE
    A COLLISION THE SHARP CORNER DID NOT HAVE. An arc that fails the
    gate is compared against the sharp span it replaces — if the sharp
    span passes, the corner stays sharp (the fillet would cut into an
    obstacle, e.g. a travel corner the planner routed around); if the
    sharp span fails too, the fillet goes in (approach corners
    legitimately live inside station envelopes — the fixed collision
    boxes are the project's contract there, same as the unchecked
    behavior). check=None blends unconditionally.

    At each junction index C: walk back ``r_in`` mm (Cartesian arc
    length, measured by FK — the radius is spatial) along the incoming
    polyline to A, forward ``r_out`` to B, and replace the in-between
    waypoints with samples of
    Q(t) = (1-t)^2 A + 2t(1-t) C + t^2 B over the JOINT vectors.
    The arms are ASYMMETRIC and greedy: each side takes up to the full
    available run (to the neighbouring junction or path end, minus one
    step) — a 100/60 corner sweeps 75/55 instead of 30/30. When two
    corners share a leg their claims scale down proportionally, so
    blends never overlap and endpoints always survive. The Bezier is
    tangent at A and B regardless of arm lengths (G1 either way).
    FK is smooth, so joint-space G1 is Cartesian-smooth too; over a
    ~20 mm fillet the deviation from the ideal Cartesian arc is
    second-order. No IK anywhere — joint interpolation cannot branch-
    flip and has no failure mode. The fillet stays within r of its
    corner and cuts INSIDE the turn, so with entries auto-lifted
    clear of the station envelope the arc inherits that clearance —
    the fixed collision boxes are the project's contract, no re-check.
    """
    if radius <= 0 or not junctions or len(points) < 3:
        return None

    kinematic.set_tcp_xyzabc(tool_pose)
    pts = [[float(v) for v in p] for p in points]

    # Geometry lives in arm-FK xyz PLUS the rail dims (mm) — the same
    # metric the lmove engine samples in. fw(arm) alone is blind to
    # rail-carried motion (a rail-dominant approach reads as
    # zero-length segments and no corners).
    def fk_xyz(J):
        f = kinematic.fw(J[:6])
        return [f[0], f[1], f[2]] + [float(v) for v in J[6:]]

    def xyz_dist(a, b):
        return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))

    X = [fk_xyz(p) for p in pts]
    js = sorted({int(j) for j in junctions if 0 < int(j) < len(pts) - 1})

    def locate(lengths, r):
        # index + fraction along a run of segment lengths at arc r
        acc = 0.0
        for n, L in enumerate(lengths):
            if L > 0 and acc + L >= r:
                return n, (r - acc) / L
            acc += L
        return len(lengths) - 1, 1.0

    # Pass 1 — greedy per-side radii: the full run to the neighbouring
    # junction / path end, minus one step (endpoints + neighbours are
    # never consumed).
    r_in, r_out = {}, {}
    for k, j in enumerate(js):
        lo = js[k - 1] if k > 0 else 0
        hi = js[k + 1] if k + 1 < len(js) else len(pts) - 1
        avail_in = sum(xyz_dist(X[i], X[i - 1]) for i in range(j, lo, -1)) - step
        avail_out = sum(xyz_dist(X[i], X[i + 1]) for i in range(j, hi)) - step
        r_in[j] = min(float(radius), max(0.0, avail_in))
        r_out[j] = min(float(radius), max(0.0, avail_out))

    # Pass 2 — shared-leg conflicts: two corners claiming one leg scale
    # down proportionally instead of everyone paying a half-tax.
    for k in range(len(js) - 1):
        a, b = js[k], js[k + 1]
        leg = sum(xyz_dist(X[i], X[i + 1]) for i in range(a, b))
        want = r_out[a] + r_in[b]
        if want > leg - step and want > 0:
            f = max(0.0, (leg - step)) / want
            r_out[a] *= f
            r_in[b] *= f

    # Pass 3 — splice, descending: each splice touches only indices
    # at/after its own window, so earlier junction indices stay valid.
    for k in range(len(js) - 1, -1, -1):
        j = js[k]
        lo = js[k - 1] if k > 0 else 0
        hi = js[k + 1] if k + 1 < len(js) else len(pts) - 1
        hi = min(hi, len(pts) - 1)   # a higher splice may have shrunk pts
        ri, ro = r_in[j], r_out[j]
        if ri < step or ro < step:
            continue  # too tight to blend — keep the sharp corner

        Lin = [xyz_dist(X[i], X[i - 1]) for i in range(j, lo, -1)]
        Lout = [xyz_dist(X[i], X[i + 1]) for i in range(j, hi)]
        na, ta = locate(Lin, ri)   # A between pts[j-na] and pts[j-na-1]
        nb, tb = locate(Lout, ro)  # B between pts[j+nb] and pts[j+nb+1]
        ia, ib = j - na, j + nb
        A = [u + (v - u) * ta for u, v in zip(pts[ia], pts[ia - 1])]
        B = [u + (v - u) * tb for u, v in zip(pts[ib], pts[ib + 1])]
        C = pts[j]

        n = max(2, math.ceil((ri + ro) / step))
        blend_pts = []
        for s in range(n + 1):
            t = s / n
            blend_pts.append([
                (1 - t) ** 2 * a + 2 * t * (1 - t) * c + t ** 2 * b
                for a, c, b in zip(A, C, B)
            ])

        if check is not None and not check(blend_pts):
            # the fillet may not introduce a collision the sharp
            # corner didn't have (see docstring)
            sharp_span = [A] + [list(p) for p in pts[ia:ib + 1]] + [B]
            if check(sharp_span):
                continue  # arc cuts into an obstacle — keep the corner

        pts = pts[:ia] + blend_pts + pts[ib + 1:]
        X = [fk_xyz(p) for p in pts]

    return pts


def blend_sharp_corners(kinematic, points, radius, tool_pose=[0, 0, 0, 0, 0, 0], step=5.0, from_idx=1, angle_deg=20.0, check=None):
    """Auto-detect sharp corners and fillet them all — dumb on purpose.

    A corner is any waypoint (index >= from_idx) where the TCP
    direction changes by more than ``angle_deg`` between the incoming
    and outgoing segments. ALL corners of a fused path qualify —
    travel and approach alike: since per-segment decimation the
    planner's portion is a sparse polyline whose corners are as sharp
    as anyone's, and the smove spline carries full speed through
    anything unfilleted. Corners are found by GEOMETRY, not by
    bookkeeping — new motion types are covered automatically.
    ``check`` gates each fillet at creation (see blend_path_points:
    an arc may not introduce a collision the sharp corner didn't
    have).

    Returns the blended list (unchanged when nothing qualifies), or
    None on failure (caller keeps the sharp path)."""
    if radius <= 0 or len(points) < 3:
        return None

    kinematic.set_tcp_xyzabc(tool_pose)

    # arm-FK xyz + rail dims — see blend_path_points: fw(arm) alone is
    # blind to rail-carried motion.
    def fk_xyz(J):
        f = kinematic.fw(J[:6])
        return [f[0], f[1], f[2]] + [float(v) for v in J[6:]]

    X = [fk_xyz(p) for p in points]
    thr = math.cos(math.radians(angle_deg))
    corners = []
    for i in range(max(1, int(from_idx)), len(points) - 1):
        v1 = [b - a for a, b in zip(X[i - 1], X[i])]
        v2 = [b - a for a, b in zip(X[i], X[i + 1])]
        n1 = math.sqrt(sum(v * v for v in v1))
        n2 = math.sqrt(sum(v * v for v in v2))
        if n1 < 1.0 or n2 < 1.0:
            continue  # degenerate/tiny segments — nothing to blend
        cosang = sum(a * b for a, b in zip(v1, v2)) / (n1 * n2)
        if cosang < thr:
            corners.append(i)
    if not corners:
        return [list(map(float, p)) for p in points]
    return blend_path_points(kinematic, points, corners, radius, tool_pose, step, check=check)


# ── Firmware-fidelity cont-chain engine ─────────────────────────────
# Direct Python ports from the controller firmware (server/motion.cpp)
# so the sim executes cjmove/clmove chains EXACTLY like the robot:
#  * corner curves (Motion::createCurve + traverse pathType 2): the
#    commanded midpoint B is NEVER touched — the path leaves the
#    incoming line r before B and rejoins r after, r = min(corner,
#    0.4*min(leg lengths));
#  * tick-quantized carried-velocity S-curve profiles (cont()/slice(),
#    1 ms ticks — resolutionFactor 1000);
#  * the same q-over-concatenated-paths playback as Motion::addJMove
#    (each chain section = [second half of previous corner] + line +
#    [first half of own corner], one profile per section, velocity
#    carried across sections).
# Keep in lockstep with motion.cpp — quirks are ported deliberately
# (e.g. slice()'s pow(x, 1/3) integer-division bug).

def _fw_q_n(t, j, a0, v0, q0=0.0):
    return q0 + t * v0 + t * (t - 1) / 2 * a0 + t * (t - 1) * (t - 2) / 6 * j

def _fw_q_n_prime(t, j, a0, v0):
    return v0 - a0 / 2 + t * a0 + j * (3 * t * t - 6 * t + 2) / 6

def _fw_v_n(t, j, a0, v0):
    return v0 + t * a0 + t * (t - 1) / 2 * j

def _fw_a_n(t, j, a0):
    return a0 + t * j

def _fw_solver_quadratic(a, b, c):
    delta = b * b - 4 * a * c
    if delta < 0:
        return None
    delta = math.sqrt(delta)
    return ((-b - delta) / (2 * a), (-b + delta) / (2 * a))

def _fw_sign3(x):
    return 1 if x >= 0 else -1

def _fw_slice(t, j0, a0, v0, d):
    """Port of slice() — one jerk segment of at most t ticks, capped so
    the covered distance never exceeds d. finish=1 means the full t
    ticks fit inside d."""
    q_t = _fw_q_n(t, j0, a0, v0)
    if q_t <= d:
        return {"ticks": [t], "jerks": [j0], "vFinal": _fw_v_n(t, j0, a0, v0),
                "aFinal": _fw_a_n(t, j0, a0), "d": q_t, "finish": 1}
    if j0 == 0:
        roots = _fw_solver_quadratic(a0 / 2, v0 - a0 / 2, -d)
        if roots is not None:
            x = math.floor(min(roots))
            if x >= 0:
                return {"ticks": [x], "jerks": [j0], "vFinal": _fw_v_n(x, j0, a0, v0),
                        "aFinal": _fw_a_n(x, j0, a0), "d": _fw_q_n(x, j0, a0, v0), "finish": 0}
        else:
            return {"ticks": [0], "jerks": [j0], "vFinal": _fw_v_n(0, j0, a0, v0),
                    "aFinal": _fw_a_n(0, j0, a0), "d": _fw_q_n(0, j0, a0, v0), "finish": 0}
    # Newton search (C++ quirk kept: pow(x, 1/3) with integer division
    # is pow(x, 0) == 1.0)
    x_u, q_u = t, q_t
    x_l, q_l = 0.0, 0.0
    x = max(0.0, min(1.0, t)) if j0 > 0 else t
    qq_n = _fw_q_n(x, j0, a0, v0, 0)
    i = 0
    while i < 100 and math.floor(x_u) > math.ceil(x_l):
        denom = _fw_q_n_prime(x, j0, a0, v0)
        if denom == 0:
            break
        x = x - (qq_n - d) / denom
        qq_n = _fw_q_n(x, j0, a0, v0, 0)
        if x_l <= x <= x_u:
            if qq_n > d and qq_n < q_u:
                x_u, q_u = x, qq_n
            elif qq_n < d and qq_n > q_l:
                x_l, q_l = x, qq_n
            else:
                x_u, q_u = x, qq_n
                x_l, q_l = x, qq_n
        i += 1
    x = math.floor(x_u)
    return {"ticks": [x], "jerks": [j0], "vFinal": _fw_v_n(x, j0, a0, v0),
            "aFinal": _fw_a_n(x, j0, a0), "d": _fw_q_n(x, j0, a0, v0), "finish": 0}

def _fw_append(rtn, slc):
    rtn["ticks"] += slc["ticks"]
    rtn["jerks"] += slc["jerks"]
    rtn["aFinal"] = slc["aFinal"]
    rtn["vFinal"] = slc["vFinal"]
    rtn["d"] += slc["d"]

def _fw_cont(a0, v0, jm, am, vm, d):
    """Port of cont() — carried-velocity S-curve profile toward target
    speed vm over distance d, tick-quantized."""
    rtn = {"ticks": [], "jerks": [], "aFinal": a0, "vFinal": v0, "d": 0.0}
    if d < v0:
        return rtn
    if vm > 0:
        if a0 == 0:
            if v0 == vm:
                t4 = math.floor(d / vm)
                rtn["ticks"], rtn["jerks"] = [t4], [0]
                rtn["d"] += _fw_q_n(t4, 0, 0, v0)
                return rtn
            t1 = math.floor(am / jm) + 1
            if t1 * am >= abs(vm - v0):
                t1 = math.floor(math.sqrt(abs(vm - v0) / jm)) + 1
                j = (vm - v0) / (t1 * t1)
                a = j * t1
                t2 = 0
            else:
                t2 = math.floor(abs(vm - v0) / am) - t1 + 1
                a = (vm - v0) / (t1 + t2)
                j = a / t1
            slc = _fw_slice(t1, j, a0, v0, d)
            _fw_append(rtn, slc)
            if slc["finish"]:
                slc = _fw_slice(t2, 0, a, rtn["vFinal"], d - rtn["d"])
                _fw_append(rtn, slc)
                if slc["finish"]:
                    slc = _fw_slice(t1, -j, a, rtn["vFinal"], d - rtn["d"])
                    _fw_append(rtn, slc)
                    if slc["finish"]:
                        _fw_append(rtn, _fw_cont(0, rtn["vFinal"], jm, am, vm, d - rtn["d"]))
            return rtn
        # a0 != 0
        roots = _fw_solver_quadratic(_fw_sign3(a0) * jm, 2 * a0,
                                     v0 - a0 * a0 / (2 * jm) + a0 / 2 - vm)
        if roots is not None:
            t1 = min(roots) if a0 >= 0 else max(roots)
            if t1 >= 1:
                a1 = _fw_a_n(t1, _fw_sign3(a0) * jm, a0)
                v1 = _fw_v_n(t1, _fw_sign3(a0) * jm, a0, v0)
                t1_adj = math.floor(abs(min(abs(a1), am) - abs(a0)) / jm)
                v1_adj = _fw_v_n(t1_adj, _fw_sign3(a0) * _fw_sign3(am - abs(a0)) * jm, a0, v0)
                a1_adj = _fw_a_n(t1_adj, _fw_sign3(a0) * _fw_sign3(am - abs(a0)) * jm, a0)
                t_tmp = abs(a1 - a1_adj) / jm
                v_tmp = _fw_v_n(t_tmp, -_fw_sign3(a0) * jm, a1, v1)
                t2_adj = math.floor((v_tmp - v1_adj) / (_fw_sign3(a0) * am))
                v2_adj = _fw_v_n(t2_adj, 0, a1_adj, v1_adj)
                t3_adj = math.floor(abs(a1_adj) / jm)
                j3 = -a1_adj / t3_adj if t3_adj else 0.0
                slc = _fw_slice(t1_adj, _fw_sign3(a0) * _fw_sign3(am - abs(a0)) * jm, a0, v0, d)
                _fw_append(rtn, slc)
                if slc["finish"]:
                    slc = _fw_slice(t2_adj, 0, a1_adj, v1_adj, d - rtn["d"])
                    _fw_append(rtn, slc)
                    if slc["finish"]:
                        slc = _fw_slice(t3_adj, j3, a1_adj, v2_adj, d - rtn["d"])
                        _fw_append(rtn, slc)
                        if slc["finish"]:
                            _fw_append(rtn, _fw_cont(0, rtn["vFinal"], jm, am, vm, d - rtn["d"]))
                return rtn
        # go toward a = 0 as fast as possible
        if a0 < -v0:
            a0 = -v0
        t3 = math.floor(abs(a0) / jm) + 1
        j3 = -a0 / t3
        v3 = _fw_v_n(t3, j3, a0, v0)
        if v3 < 0:
            t3 = math.floor(2 * v0 / abs(a0)) - 1
            j3 = -a0 / t3 if t3 else 0.0
        slc = _fw_slice(t3, j3, a0, v0, d)
        _fw_append(rtn, slc)
        if slc["finish"]:
            _fw_append(rtn, _fw_cont(0, rtn["vFinal"], jm, am, vm, d - rtn["d"]))
        return rtn
    # vm <= 0: decelerate to stop within d
    if a0 == 0:
        t1_a = math.floor(am / jm)
        t1_v = math.floor(math.sqrt(v0 / jm)) if v0 > 0 else 0
        t1_d = math.floor((d / v0) - 1.0) if v0 > 0 else 0
        t1 = max(0, min(t1_a, t1_v, t1_d))
        t2 = 0
        if t1 == 0:
            t4 = max(0, math.ceil(d / v0) - 1.0) if v0 > 0 else 0
            j_t = 0
        else:
            if t1_a <= min(t1_v, t1_d):
                t2_v = math.floor((v0 / (jm * t1)) - t1)
                t2_d = 2.0 * (t1_d - t1)
                t2 = max(0.0, min(t2_v, t2_d))
            t4 = max(0.0, math.ceil((d / v0) - t1 - t2 / 2.0 - 1.0))
            j_t = v0 / (t1 * (t1 + t2))
        rtn["ticks"] += [t4, t1, t2, t1]
        rtn["jerks"] += [0, -j_t, 0, j_t]
        rtn["aFinal"] = 0.0
        rtn["vFinal"] = 0.0
        rtn["d"] = j_t * t1 * (t1 + t2) * (t1 + t2 / 2.0 + t4 + 1.0)
        return rtn
    d1 = d / 2
    roots = _fw_solver_quadratic(a0 / 3, v0, -a0 / 3 - d1)
    if roots is not None:
        t1 = math.floor(min(roots))
        if t1 < 0:
            t1 = math.floor(max(roots))
        if a0 < 0 and t1 > -2 * (v0 / a0) - 1:
            t1 = math.floor(-(v0 / a0) - 0.5)
        j1 = -a0 / t1 if t1 else 0.0
        v1 = _fw_v_n(t1, j1, a0, v0)
        d1 = _fw_q_n(t1, j1, a0, v0)
        rtn["ticks"].append(t1)
        rtn["jerks"].append(j1)
        rtn["d"] += d1
        _fw_append(rtn, _fw_cont(0, v1, jm, am, vm, d - d1))
    return rtn

def _fw_profile(jerk, accel, vel, d, v_init, a_init, to_stop):
    """Port of Motion::createProfile types 1/2 — the x1000 tick
    scaling wrapper around cont(). Quirk kept: an empty profile is
    replaced by a single zero segment with vFinal forced to 0."""
    F = 1000.0
    prof = _fw_cont(a_init * F, v_init * F, jerk * F, accel * F,
                    (0.0 if to_stop else vel * F), d * F + 1.0e-6)
    if to_stop:
        prof["vFinal"] = 0.0
        prof["aFinal"] = 0.0
    if not prof["ticks"]:
        prof = {"ticks": [0], "jerks": [0], "vFinal": 0.0, "aFinal": 0.0, "d": prof["d"]}
    return {"ticks": [int(round(t)) for t in prof["ticks"]],
            "jerks": [j / F for j in prof["jerks"]],
            "vInitial": v_init, "aInitial": a_init,
            "vFinal": prof["vFinal"] / F, "aFinal": prof["aFinal"] / F,
            "d": prof["d"] / F}

def _fw_vec(a, b, ca, cb):
    return [ca * x + cb * y for x, y in zip(a, b)]

def _fw_norm(v):
    return math.sqrt(sum(x * x for x in v))

def _fw_unit(v):
    n = _fw_norm(v)
    return [x / n for x in v] if n > 0 else list(v)

def _fw_inner(a, b):
    return sum(x * y for x, y in zip(a, b))

def _fw_create_curve(A, B, C, corner):
    """Port of Motion::createCurve — the cont corner blend between the
    incoming leg A->B and outgoing leg B->C. B is never touched."""
    BA = _fw_vec(A, B, 1.0, -1.0)
    BC = _fw_vec(C, B, 1.0, -1.0)
    LBA, LBC = _fw_norm(BA), _fw_norm(BC)
    BA, BC = _fw_unit(BA), _fw_unit(BC)
    y = _fw_unit(_fw_vec(BA, BC, 1.0, 1.0))
    x = _fw_unit(_fw_vec(BC, y, 1.0, -_fw_inner(BC, y)))
    r = min(corner, 0.4 * min(LBA, LBC))
    a_abs = _fw_vec(B, BA, 1.0, r)
    c_abs = _fw_vec(B, BC, 1.0, r)
    return {"r": r, "b": list(B), "x": x, "y": y,
            "a": _fw_vec(a_abs, B, 1.0, -1.0),
            "c": _fw_vec(c_abs, B, 1.0, -1.0),
            "curveInitial": a_abs, "curveFinal": c_abs,
            "length": 2.0 * r}

def _fw_curve_point(c, q, first):
    """Port of Motion::traverse pathType 2 — evaluate the corner curve
    at arc position q of its half (first / second)."""
    z = q if first else q + c["length"] / 2
    z = z / c["length"] if c["length"] > 0 else 0.0
    zp = 1.0 - z
    f = 0.5 * (1.0 - math.cos(math.pi * 0.5 * (1.0 - math.cos(math.pi * z))))
    lam = -3.48
    x = _fw_inner(c["a"], c["x"]) * zp + _fw_inner(c["c"], c["x"]) * z
    y = (_fw_inner(c["a"], c["y"]) * (1.0 - 2.0 * z - lam * z ** 3) * (1.0 - f)
         + _fw_inner(c["c"], c["y"]) * (1.0 - 2.0 * zp - lam * zp ** 3) * f)
    v = list(c["b"])
    v = _fw_vec(v, c["x"], 1.0, x)
    v = _fw_vec(v, c["y"], 1.0, y)
    return v


def _fw_build_section(pts, corners, k, last_curve):
    """One chain section's path list, exactly as Motion::addJMove builds
    it: [second half of previous corner] + line + [first half of own
    corner]. Shared by the sim executor and the host-side verifier so
    both evaluate the SAME geometry. Returns (paths, d_total, curve)."""
    A, B = pts[k], pts[k + 1]
    has_next = k + 1 < len(pts) - 1
    paths = []
    if last_curve is not None and last_curve["length"] > 0:
        paths.append(("curve2", last_curve, last_curve["length"] / 2))
    line_start = last_curve["curveFinal"] if last_curve is not None else A
    curve = None
    if has_next:
        corner = float(corners[k]) if corners[k] else 0.0
        curve = _fw_create_curve(A, B, pts[k + 2], corner)
        line_end = curve["curveInitial"]
    else:
        line_end = B
    d_line = _fw_norm(_fw_vec(line_end, line_start, 1.0, -1.0))
    paths.append(("line", (line_start, line_end, d_line), d_line))
    if curve is not None and curve["length"] > 0:
        paths.append(("curve1", curve, curve["length"] / 2))
    return paths, sum(pd for _, _, pd in paths), curve

def _fw_path_pose(paths, qq):
    """Pose at arc position qq over a section's concatenated paths —
    the firmware's q mapping (traverse dispatch)."""
    acc = 0.0
    for idx, (kind, data, pd) in enumerate(paths):
        if qq <= acc + pd or idx == len(paths) - 1:
            qe = min(max(qq - acc, 0.0), pd)
            if kind == "line":
                s0, s1, dl = data
                f = qe / dl if dl > 0 else 1.0
                return _fw_vec(s0, s1, 1.0 - f, f)
            return _fw_curve_point(data, qe, kind == "curve1")
        acc += pd
    return list(paths[-1][1][1]) if paths[-1][0] == "line" else _fw_curve_point(paths[-1][1], paths[-1][2], False)


class J5WindingGuard:
    """The robot-api GATE — every motion command crosses it. Two rules:

    1. TAIL SETTLE (always): a motion command issued while a deferred
       tail is held, that did not come from a merge, settles the tail
       first — merges consume the tail BEFORE executing, so they pass
       untouched. This is the DERIVED form of the fusion barrier: no
       motion path needs to know about fusion; anything that moves the
       robot while a tail is pending flushes it, including hand-rolled
       motions no one taught about the buffer.
    2. J5 AUDIT (infinite wrist only): the turn-carry invariant — no
       commanded j5 may differ from the live j5 by more than one turn.
       Never blocks; prints the offending command with the call stack.
    """

    _MOTION = ("jmove", "lmove", "cmove", "cjmove", "clmove", "smove", "tmove")
    # Non-motion commands worth the wire journal — pin writes, the
    # motor switch, and axis setup/homing. Reads (joint, status,
    # inputs) stay unlogged: they are noise, not commands.
    _LOGGED = ("output", "raw_output", "motor",
               "set_axis", "set_pid", "home_with_stop",
               "home_with_encoder_index", "halt", "sleep")

    def __init__(self, api, core=None):
        object.__setattr__(self, "_api", api)
        object.__setattr__(self, "_core", core)

    def __setattr__(self, name, value):
        # The guard is a PROXY: attribute writes belong to the wrapped
        # api, exactly like reads. Without this, ``robot_api.joints =
        # [...]`` (the scene builder's pose-preview, ik_worker's drag
        # solves) lands on the wrapper while the inner SimulationAPI
        # keeps its own joints — the robot silently never moves.
        # Underscored names stay on the wrapper (its own plumbing).
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._api, name, value)

    def __getattr__(self, name):
        attr = getattr(self._api, name)
        if callable(attr) and name in self._MOTION:
            def _watched(*a, **k):
                core = self._core
                if core is not None and core._motion_tail is not None:
                    core.tail_flush(reason="unmerged motion command")
                if core is not None and core._book_pending is not None:
                    # A motion that is not a merge-capable fold reached
                    # the robot before the armed seam found a partner:
                    # the seam's immediate future is NOT a clean merge —
                    # it stays classic (recording sites disarm by
                    # recording BEFORE they command their motion).
                    core.book_disarm()
                if (core is not None and core.j5_infinite
                        and name in ("jmove", "cmove", "cjmove", "smove", "tmove")):
                    self._audit(name, a, k)
                return self._call_journaled(name, attr, a, k)
            _watched.__name__ = name
            return _watched
        if callable(attr) and name in self._LOGGED:
            def _logged(*a, **k):
                return self._call_journaled(name, attr, a, k)
            _logged.__name__ = name
            return _logged
        return attr

    def _call_journaled(self, name, attr, a, k):
        """Command row at issue, response row at return — an api error
        (returned or raised) lands in robot_log.jsonl next to the
        exact command that caused it."""
        core = self._core
        if core is None:
            return attr(*a, **k)
        cid = core.robot_journal(name, a, k)
        t0 = time.time()
        try:
            ret = attr(*a, **k)
        except Exception as ex:
            core.robot_result(cid, name, err=repr(ex),
                              ms=(time.time() - t0) * 1000)
            raise
        core.robot_result(cid, name, ret=ret,
                          ms=(time.time() - t0) * 1000)
        return ret

    def _audit(self, name, a, k):
        try:
            live = float(self._api.joint()[5])
            t5s = []
            if name == "jmove":
                if k.get("rel"):
                    return
                j = k.get("joint", a[0] if a else None)
                if j is not None and len(j) > 5 and j[5] is not None:
                    t5s = [float(j[5])]
                elif k.get("j5") is not None:
                    t5s = [float(k["j5"])]
            elif name == "cmove":
                # j5 is a joint in both spaces (the xyzj vector carries
                # j3..j5 as joints); the midpoint's mj5 is commanded too.
                if k.get("rel"):
                    return
                t5s = [float(k[key]) for key in ("j5", "mj5") if k.get(key) is not None]
            elif name in ("cjmove", "smove"):
                pts = a[0] if a else k.get("joints", k.get("points", []))
                t5s = [float(p[5]) for p in pts if len(p) > 5 and p[5] is not None]
            elif name == "tmove":
                pts = a[0] if a else k.get("samples", [])
                t5s = [float(p[5]) for p in pts if len(p) > 5 and p[5] is not None]
            worst = max(t5s, key=lambda t: abs(t - live), default=None)
            if worst is not None and abs(worst - live) > 360.5:
                import traceback
                print(f"[j5-guard] {name} commands j5={worst:.1f} while live j5={live:.1f} "
                      f"(Δ{worst - live:+.1f}° > one turn) — turn-carry invariant violated at:\n"
                      + "".join(traceback.format_stack(limit=14)))
        except Exception:
            pass


class SimulationAPI:
    def __init__(self, joints=[0,0,0,0,0,0,0,0]):
        self._pid = {}            # axis index -> [p, i, d, threshold, duration], as set_pid set it
        self.joints = joints
        self.FREQ = 100000
        self.INTERP_FREQ=120
        self.dorna = Dorna()
        # Digital output states — recorded so the approach-IO barrier's
        # pin verification runs identically in sim and real.
        self._outputs = [0] * 16

    def joint(self):
        return self.joints[:]

    def halt(self, accel=None, **kwargs):
        """Real-SDK compatibility (dorna2.halt): the sim executes every
        motion to completion serially, so by the time a caller can
        issue halt there is nothing in flight — acknowledge and move
        on. Lets scan-while-moving flows (BarcodeReader.code_rotate
        continuous mode) run the same call sequence in sim and real."""
        return True

    def alarm(self, val=None):
              return True

    def solve_third_degree(self,a, b, c, d):
        """
        Solve a cubic a*t^3 + b*t^2 + c*t + d = 0
        Return sorted list of real roots (like C++ version).
        """
        results = []
        if abs(a) < 1e-15:  # quadratic or linear
            delta = c * c - 4.0 * b * d
            if delta < 0:
                return []
            root1 = (-c + math.sqrt(delta)) / (2.0 * b)
            root2 = (-c - math.sqrt(delta)) / (2.0 * b)
            results = [root1, root2] if root1 <= root2 else [root2, root1]
            return results

        PI = math.pi
        p = (b * b - 3.0 * a * c) / (9.0 * a * a)
        q = (9.0 * a * b * c - 27.0 * a * a * d - 2.0 * b * b * b) / (54.0 * a * a * a)
        offset = b / (3.0 * a)
        discriminant = p * p * p - q * q

        if discriminant > 0:  # three real roots
            theta = math.acos(q / (p * math.sqrt(p)))
            r = 2.0 * math.sqrt(p)
            for i in range(3):
                results.append(r * math.cos((theta + 2.0 * i * PI) / 3.0) - offset)
            results.sort()
            return results
        else:  # one real root
            gamma1 = math.copysign(abs(q + math.sqrt(-discriminant)) ** (1.0 / 3.0), q + math.sqrt(-discriminant))
            gamma2 = math.copysign(abs(q - math.sqrt(-discriminant)) ** (1.0 / 3.0), q - math.sqrt(-discriminant))
            root = gamma1 + gamma2 - offset
            return [root]

    def sign(self,x):
        return -1.0 if x < 0 else (1.0 if x > 0 else 0.0)

    def create_profile(self,jerk, accel, vel, d):
        """
        Stop-stop motion profile (S-curve) generator.
        Inputs:
            jerk, accel, vel : max jerk/accel/vel (user-specified)
            d                : target displacement

        Returns dict with:
            ticks : list of integer ticks per segment
            jerks : list of jerk values per segment (same length as ticks)
            j_peak, a_peak, v_peak, d_total
        """

        jerk /= (self.FREQ * self.FREQ * self.FREQ)
        accel /= (self.FREQ * self.FREQ)
        vel   /= self.FREQ

        resolutionFactor = 1000.0

        jerk  *= resolutionFactor
        accel *= resolutionFactor
        vel   *= resolutionFactor
        d     *= resolutionFactor 

        vInitial = 0.0
        aInitial = 0.0

        # Step 1: t1 candidates
        t1_a = math.floor(accel / jerk) if jerk > 0 else 0
        t1_v = math.floor(math.sqrt(abs(vel - vInitial) / jerk)) if jerk > 0 else 0

        roots = self.solve_third_degree(self.sign(vel - vInitial) * 2.0 * jerk, 0.0, 4.0 * vInitial, -d)
        if vel >= vInitial:
            t1_d = math.floor(max(roots) if roots else 0)
        else:
            if len(roots) <= 1:
                t1_d = math.floor(math.sqrt((2.0 * vInitial) / (3.0 * jerk)))
            else:
                t1_d = math.floor(roots[1])

        t1 = max(min(t1_a, t1_v, t1_d), 0)

        # Step 2: handle t1 == 0
        if t1 == 0:
            return {
                "ticks": [],
                "jerks": [],
                "j_peak": 0.0,
                "a_peak": 0.0,
                "v_peak": 0.0,
                "d_total": 0.0
            }

        # Step 3: t2
        t2 = 0
        if t1_a <= min(t1_v, t1_d):
            t2_v = math.floor((abs(vel - vInitial) / (jerk * t1)) - t1)

            roots = self.solve_third_degree(
                0.0,
                self.sign(vel - vInitial) * jerk * t1,
                self.sign(vel - vInitial) * 3.0 * jerk * t1 * t1 + 2.0 * vInitial,
                self.sign(vel - vInitial) * 2.0 * jerk * t1 * t1 * t1 + 4.0 * vInitial * t1 - d
            )
            if vel >= vInitial:
                t2_d = math.floor(max(roots) if roots else 0)
            else:
                if len(roots) <= 1:
                    t2_d = math.floor(math.sqrt((-3.0 * jerk * t1 * t1 + 2.0 * vInitial) / (2.0 * jerk * t1)))
                else:
                    t2_d = math.floor(roots[0])

            t2 = max(min(t2_v, t2_d), 0)

        # Step 4: t4 and j_m
        denom = self.sign(vel - vInitial) * jerk * t1 * (t1 + t2) + vInitial
        t4 = math.ceil((d - (2.0 * t1 + t2) * (2.0 * vInitial + self.sign(vel - vInitial) * jerk * t1 * (t1 + t2))) / denom) if denom != 0 else 0
        t4 = max(t4, 0)

        denom_j = t1 * (t1 + t2) * (2.0 * t1 + t2 + t4)
        j_m = (d - vInitial * (4.0 * t1 + 2.0 * t2 + t4)) / denom_j if denom_j != 0 else 0.0

        a_m = j_m * t1
        v_m = a_m * (t1 + t2) + vInitial
        d_m = (v_m - vInitial) * (2.0 * t1 + t2 + t4) + vInitial * (4.0 * t1 + 2.0 * t2 + t4)

        # Step 5: assemble profile
        ticks = []
        jerks = []

        def push(seg_ticks, seg_jerk):
            n = int(round(seg_ticks))
            if n > 0:
                ticks.append(n)
                jerks.append(seg_jerk)

        push(t1,  j_m)
        push(t2,  0.0)
        push(t1, -j_m)
        push(t4,  0.0)
        push(t1, -j_m)
        push(t2,  0.0)
        push(t1,  j_m)

        # Scale back to user units
        j_scale = 1.0 / resolutionFactor
        a_scale = 1.0 / resolutionFactor
        v_scale = 1.0 / resolutionFactor
        d_scale = 1.0 / resolutionFactor

        return {
            "ticks": ticks,
            "jerks": [j * j_scale for j in jerks],
            "j_peak": j_m * j_scale,
            "a_peak": a_m * a_scale,
            "v_peak": v_m * v_scale,
            "d_total": d_m * d_scale,
            "t_total": sum(ticks) / self.FREQ   
        }


    def traverse(self,jerks, ticks, q0=0.0, v0=0.0, a0=0.0, t=0):
        """
        Closed-form state (q, v, a) at tick n (integer) 
        for a piecewise-constant jerk profile.

        Args:
            J: list of jerks [j0, j1, ..., j_{K-1}]
            N: list of durations [n0, n1, ..., n_{K-1}]
            q0, v0, a0: initial position, velocity, acceleration
            n: tick index (integer)

        Returns:
            (q, v, a) at tick n
        """

        n = int(round(t * self.FREQ))

        # convert to floats/ints
        jerks = [float(j) for j in jerks]
        ticks = [int(x) for x in ticks]
        q0, v0, a0 = float(q0), float(v0), float(a0)

        # cumulative tick starts
        T = [0]
        for nn in ticks:
            T.append(T[-1] + nn)
        total = T[-1]

        # prefix states at segment starts
        A = [a0]
        V = [v0]
        Q = [q0]
        for j, nn in zip(jerks, ticks):
            A_s, V_s, Q_s = A[-1], V[-1], Q[-1]
            A.append(A_s + j * nn)
            V.append(V_s + nn * A_s + 0.5 * j * nn * (nn - 1))
            Q.append(Q_s + nn * V_s + 0.5 * A_s * nn * (nn - 1) + (j/6.0) * nn * (nn - 1) * (nn - 2))

        # clamp n to valid range
        if n <= 0:
            return (q0, v0, a0)
        if n >= total:
            return (Q[-1], V[-1], A[-1])

        # find segment s with T[s] <= n < T[s+1]
        s = 0
        while not (T[s] <= n < T[s+1]):
            s += 1

        # ticks into segment
        m = n - T[s]
        j = jerks[s]
        A_s, V_s, Q_s = A[s], V[s], Q[s]

        # closed-form updates
        a = A_s + m * j
        v = V_s + m * A_s + 0.5 * j * m * (m - 1)
        q = Q_s + m * V_s + 0.5 * A_s * m * (m - 1) + (j/6.0) * m * (m - 1) * (m - 2)
        return (q, v, a)

    def distances(self, jerks, ticks, t):
        """``traverse``'s q from rest, for an array of times at once. The
        same operations in the same order, so the same numbers to the
        last bit (tests/certify.py)."""
        n = np.rint(np.asarray(t) * self.FREQ)
        T, A, V, Q = [0], [0.0], [0.0], [0.0]
        for j, nn in zip(map(float, jerks), map(int, ticks)):
            T.append(T[-1] + nn)
            Q.append(Q[-1] + nn * V[-1] + 0.5 * A[-1] * nn * (nn - 1) + (j/6.0) * nn * (nn - 1) * (nn - 2))
            V.append(V[-1] + nn * A[-1] + 0.5 * j * nn * (nn - 1))
            A.append(A[-1] + j * nn)
        s = np.clip(np.searchsorted(T, n, side="right") - 1, 0, len(jerks) - 1)
        m = n - np.array(T)[s]
        j, A_s, V_s, Q_s = np.array(jerks, dtype=float)[s], np.array(A)[s], np.array(V)[s], np.array(Q)[s]
        q = Q_s + m * V_s + 0.5 * A_s * m * (m - 1) + (j/6.0) * m * (m - 1) * (m - 2)
        return np.where(n <= 0, 0.0, np.where(n >= T[-1], Q[-1], q))
    



    # ── lag capture (workspace.lag.LAG_LINES, off by default) ────────
    # A tick this late is a freeze the viewer showed, followed by a jump:
    # the schedule is absolute, so after a stall the loop runs its ticks
    # back to back until it is on time again (a stall longer than the rest
    # of the motion stretches it). The first late tick of a motion prints
    # who had the interpreter (workspace.lag.busy_threads); the motion's
    # end prints the count, the worst tick and the wall-vs-profile time.
    STALL_S = 0.05

    def _tick_late(self, verb, sleep_for, step):
        from workspace.lag import LAG_LINES
        if not LAG_LINES:
            return
        if step == 1:
            self._stall = {"worst": 0.0, "n": 0, "said": False}
        if sleep_for >= -self.STALL_S:
            return
        st = self._stall
        late = -sleep_for
        st["n"] += 1
        if late > st["worst"]:
            st["worst"] = late
        if not st["said"]:
            st["said"] = True
            from workspace.lag import busy_threads, say
            me = threading.get_ident()
            say("sim", lambda: f"{verb} tick {step} ran {late*1000:.0f} ms late — busy: "
                               f"{busy_threads(exclude_ident=me)}")

    def _tick_summary(self, verb, t0, t_total):
        from workspace.lag import LAG_LINES
        st = getattr(self, "_stall", None) if LAG_LINES else None
        if st and st["n"]:
            wall = time.perf_counter() - t0
            from workspace.lag import say
            say("sim", f"{verb}: {st['n']} late tick(s), worst {st['worst']*1000:.0f} ms — a freeze, then the "
                       f"catch-up jump; the motion took {wall:.2f} s for a {t_total:.2f} s profile")

    def jmove(self, joint, vel=100, accel=1000, jerk=4000, err=None, **kwargs):
        """
        Move from current joint vector to `joint` using an S-curve distance profile.
        Interpolates joint updates at `interp_freq` Hz (default 120).

        ``err`` (the motion's err limits, RobotStation._err_keys) is
        accepted and not simulated: the sim has no following error, so
        it never trips (lmove, cjmove and clmove alike).

        Extra kwargs (``cont``, ``timeout``, ``rel`` …) are accepted for
        real-SDK call compatibility and ignored: the sim executes every
        jmove to completion serially — a cont chain runs stop-start
        here (velocity shape preserved, blending is firmware behavior).

        Returns:
            -1 : if any error happens
            2 : if successful
        """

        # --- Setup start/goal
        cur = list(self.joints[:])
        tgt = list(joint)
        delta = [t - c for c, t in zip(cur, tgt)]
        d = math.sqrt(sum(di * di for di in delta))
        if d <= 0.0:
            return 2  # nothing to do


        # --- Build profile
        prof = self.create_profile(jerk=jerk, accel=accel, vel=vel, d=d)
        jerks = prof.get("jerks", [])
        ticks = prof.get("ticks", [])
        t_total = prof.get("t_total", 0.0)

        if t_total <= 0.0 or not ticks:
            return 2

        # --- Interpolation timing
        dt = 1.0 / float(self.INTERP_FREQ)
        # Playback advances SIMULATED time one tick per frame — never
        # wall-clock catch-up: a Python thread stall must slow the sim
        # down, not teleport the pose along the path (the firmware
        # ticks at a fixed rate and can never skip).
        t0 = time.perf_counter()
        pace = simclock.Pacer()
        step = 0
        while True:
            t_sim = step * dt
            if t_sim >= t_total:
                break

            # scalar motion state at this time
            q, v, a = self.traverse(jerks, ticks, q0=0.0, v0=0.0, a0=0.0, t=t_sim)
            s = max(0.0, min(q / d, 1.0))

            # update joints
            self.joints = [c + s * di for c, di in zip(cur, delta)]

            # sleep until next interpolation tick
            step += 1
            sleep_for = pace.next(dt)   # sim time: the speed control scales it
            self._tick_late("jmove", sleep_for, step)
            if sleep_for > 0:
                time.sleep(sleep_for)

        self.joints = tgt[:]
        self._tick_summary("jmove", t0, t_total)

        return 2  # success


    def smove(self, points, vel=100, accel=1000, jerk=4000):
        """
        Move along a cubic spline path defined by a list of joint vectors.
        The current joint position is prepended as the first waypoint, so
        callers pass only the points to move THROUGH (the recipe strips the
        planner's leading current-pose point).
        Returns:
            -1 : error
            2 : success
        """
        # Prepend the current joints as ONE waypoint (a flat concat would
        # mix scalars with waypoint lists and blow up SplinePath).
        points = [list(self.joint())] + [list(p) for p in points]
        # Drop consecutive duplicates — a plan to (or through) the
        # current pose yields zero-length segments that divide by zero
        # inside SplinePath.
        points = [p for i, p in enumerate(points)
                  if i == 0 or any(abs(a - b) > 1e-9 for a, b in zip(p, points[i - 1]))]
        if len(points) < 2:
            return 2   # already there — nothing to do

        # Build the spline path
        path = SplinePath(points)
        d = path.total_len
        if d <= 0.0:
            return 2

        # Create S‑curve profile using the total path length
        prof = self.create_profile(jerk=jerk, accel=accel, vel=vel, d=d)
        jerks = prof.get('jerks', [])
        ticks = prof.get('ticks', [])
        t_total = prof.get('t_total', 0.0)

        if t_total <= 0.0 or not ticks:
            return 2

        dt = 1.0 / float(self.INTERP_FREQ)
        # Simulated-time stepping — see jmove: stalls slow the sim,
        # they never skip the pose along the path.
        t0 = time.perf_counter()
        pace = simclock.Pacer()
        step = 0

        while True:
            t_sim = step * dt
            if t_sim >= t_total:
                break

            # Distance traveled at this time
            q, v, a = self.traverse(jerks, ticks, q0=0.0, v0=0.0, a0=0.0, t=t_sim)
            # q is in [0, d]

            # Get joint positions at that arc length
            pos, _, _ = path.get_curve_data(q)
            self.joints = pos

            step += 1
            sleep_for = pace.next(dt)   # sim time: the speed control scales it
            self._tick_late("smove", sleep_for, step)
            if sleep_for > 0:
                time.sleep(sleep_for)

        # Ensure exact final position
        self.joints = points[-1][:]
        self._tick_summary("smove", t0, t_total)
        return 2

    def jmove_multi_point(self, points, vel=100, accel=1000, jerk=4000):


        if points is None or len(points) == 0:
            return -1

        # Execute waypoint list using jmove() calls
        cur_full = list(self.joint())
        for wp in points:
            wp = list(wp)

            # Keep any extra axes (e.g., rail/other) unchanged unless planner provided them
            wp_full = list(cur_full)
            for i, v in enumerate(wp):
                if i < len(wp_full):
                    wp_full[i] = float(v)
                else:
                    wp_full.append(float(v))

            # Call robot_api.jmove with motion params when supported
            try:
                out = self.jmove(wp_full, vel=vel, accel=accel, jerk=jerk)
            except TypeError:
                out = self.jmove(wp_full)

            if out not in (2, True, None):
                return out

            cur_full = wp_full

        return 2


    def lmove(self, joint, vel=100, accel=1000, jerk=4000, tool_pose=[0, 0, 0, 0, 0, 0], err=None, **kwargs):
        """
        Move from current joint vector to `joint` using an S-curve distance profile.
        Interpolates joint updates at `interp_freq` Hz (default 120).

        The path math (straight TCP line + nearest-branch closed-form
        IK) lives at module level — see ``_xyzj_to_joints`` — shared
        with ``Core.lmove_points``.

        Returns:
            -1 : if any error happens
            2 : if successful
        """
        # --- Setup start/goal
        cur_joints = list(self.joints[:])
        tgt_joints = list(joint)

        # first we set the tool
        self.dorna.kinematic.set_tcp_xyzabc(tool_pose)
        cur_xyz = self.dorna.kinematic.fw(cur_joints[0:6])

        tgt_xyz = self.dorna.kinematic.fw(tgt_joints[0:6])



        # now we form xyz joint vectors
        cur_xyz_joints = [cur_xyz[0], cur_xyz[1], cur_xyz[2], cur_joints[3], cur_joints[4], cur_joints[5], cur_joints[6], cur_joints[7]]
        tgt_xyz_joints = [tgt_xyz[0], tgt_xyz[1], tgt_xyz[2], tgt_joints[3], tgt_joints[4], tgt_joints[5], tgt_joints[6], tgt_joints[7]]

        delta = [t - c for c, t in zip(cur_xyz_joints, tgt_xyz_joints)]
        d = math.sqrt(sum(di * di for di in delta))
        if d <= 0.0:
            return 2  # nothing to do


        # --- Build profile
        prof = self.create_profile(jerk=jerk, accel=accel, vel=vel, d=d)
        jerks = prof.get("jerks", [])
        ticks = prof.get("ticks", [])
        t_total = prof.get("t_total", 0.0)

        if t_total <= 0.0 or not ticks:
            return 2

        # --- Interpolation timing
        dt = 1.0 / float(self.INTERP_FREQ)
        t0 = time.perf_counter()
        pace = simclock.Pacer()
        step = 0


        while True:
            t_sim = step * dt   # simulated time — stalls slow, never skip
            if t_sim >= t_total:
                break

            # scalar motion state at this time
            q, v, a = self.traverse(jerks, ticks, q0=0.0, v0=0.0, a0=0.0, t=t_sim)
            s = max(0.0, min(q / d, 1.0))

            # update joints
            xyz_joints = [c + s * di for c, di in zip(cur_xyz_joints, delta)]
            J = _xyzj_to_joints(xyz_joints, self.joints, tool_pose, self.dorna.kinematic)

            
            if J is None:
                
                return -1  # inverse kinematics failure
            else:
                self.joints = J



            # sleep until next interpolation tick
            step += 1
            sleep_for = pace.next(dt)   # sim time: the speed control scales it
            self._tick_late("lmove", sleep_for, step)
            if sleep_for > 0:
                time.sleep(sleep_for)


        # ensure exact final value
        self.joints = tgt_joints
        self._tick_summary("lmove", t0, t_total)
        return 2  # success

    def cmove(self, pose=[], joint=[], rel=0, tool_pose=[0, 0, 0, 0, 0, 0],
              vel=100, accel=1000, jerk=4000, space=1, turn=0, dim=3, **kwargs):
        """The firmware's cmove: a circular arc from the current pose,
        THROUGH a midpoint, TO a target, on one S-curve over the arc
        length — server/motion.cpp pathType 1. Same signature as
        dorna2.cmove, lmove's shape with two points per list, in the
        order the arc visits them:

            joint = [joint_mid, joint_end]   each [j0..j7]
            pose  = [pose_mid,  pose_end]    each [x, y, z, a, b, c, d, e]

        A shorter vector names only its leading components; the rest
        stay where they are. ``joint`` wins over ``pose`` (the
        firmware's rule). The wire fields themselves (``j0..``,
        ``mj0..``, ``x..``, ``mx..``) are accepted too and win over the
        lists, exactly as dorna2 merges them.

            rel     0 absolute (default) / 1 relative to the current pose
            space   1 (default, the platform's and the firmware's): the
                    circle is in Cartesian x, y, z, the wrist j3..j5 and
                    rail/aux interpolate linearly with the arc, joints
                    solved every tick (like lmove); 0: the circle is
                    drawn in joint space. Runtime.cmove always sends it.
            dim     how many leading components carry the circle (3)
            turn    extra full revolutions before reaching the target (0)
            vel, accel, jerk   the profile over the arc length

        ``tool_pose`` is the sim's stand-in for the controller's current
        tool. It is applied only when it can matter — a pose to solve,
        or a Cartesian circle; a joint-space arc to joint targets never
        touches the kinematics (dorna2.cmove skips its ``tool`` command
        on the same condition). Returns 2, or -1 on a point that has no
        circle or no joint solution, like lmove.
        """
        fields = {}
        if joint:
            mid, end = (list(joint) + [[]])[:2]
            fields.update({f"j{i}": end[i] for i in range(len(end))})
            fields.update({f"mj{i}": mid[i] for i in range(len(mid))})
        elif pose:
            keys = _FW_XYZ_KEYS
            mid, end = (list(pose) + [[]])[:2]
            fields.update({keys[i]: end[i] for i in range(len(end))})
            fields.update({"m" + keys[i]: mid[i] for i in range(len(mid))})
        fields.update(kwargs)
        ik = bool(space)
        cur = [float(v) for v in self.joints[:]]
        kin = self.dorna.kinematic
        needs_pose = ik or any(k in fields for k in _FW_XYZ_KEYS) or any(("m" + k) in fields for k in _FW_XYZ_KEYS)
        if needs_pose:
            kin.set_tcp_xyzabc(tool_pose)
            cur_xyz = list(kin.fw(cur[0:6]))[:6] + cur[6:8]
        else:
            cur_xyz = None
        try:
            tar, tar_xyz = _fw_target_position(fields, "", cur, cur_xyz, rel, kin)
            mid, mid_xyz = _fw_target_position(fields, "m", cur, cur_xyz, rel, kin)
            if ik:
                path = _fw_create_circle(_fw_xyzj(cur_xyz, cur), _fw_xyzj(tar_xyz, tar),
                                         _fw_xyzj(mid_xyz, mid), dim, turn)
            else:
                path = _fw_create_circle(cur, tar, mid, dim, turn)
        except ValueError as ex:
            print(f"[sim] {ex}")
            return -1
        d = path["d"]
        if d <= 0.0:
            return 2

        prof = self.create_profile(jerk=jerk, accel=accel, vel=vel, d=d)
        jerks, ticks, t_total = prof.get("jerks", []), prof.get("ticks", []), prof.get("t_total", 0.0)
        if t_total <= 0.0 or not ticks:
            return 2

        dt = 1.0 / float(self.INTERP_FREQ)
        t0 = time.perf_counter()
        pace = simclock.Pacer()
        step = 0
        while True:
            t_sim = step * dt   # simulated time — stalls slow, never skip
            if t_sim >= t_total:
                break
            q, v, a = self.traverse(jerks, ticks, q0=0.0, v0=0.0, a0=0.0, t=t_sim)
            pt = _fw_circle_traverse(path, min(max(q, 0.0), d))
            if ik:
                J = _xyzj_to_joints(pt, self.joints, tool_pose, self.dorna.kinematic)
                if J is None:
                    print("[sim] cmove: a point on the arc has no joint solution")
                    return -1
                self.joints = J
            else:
                self.joints = pt
            step += 1
            sleep_for = pace.next(dt)   # sim time: the speed control scales it
            if sleep_for > 0:
                time.sleep(sleep_for)

        self.joints = tar
        return 2  # success


    # sleep
    def sleep(self, val=0):
        simclock.sleep(val)
        return 2

    # output — records pin states and honours the sequencing sleeps,
    # mirroring the real controller chain played by dorna2.output(config=).
    def output(self, index=None, val=None, config=None):
        if config is not None:
            for c in config:
                if len(c) > 1 and c[0] is not None and 0 <= c[0] < 16:
                    self._outputs[int(c[0])] = int(c[1])
                if len(c) > 2 and c[2] > 0:
                    self.sleep(c[2])
            return True
        if index is not None and val is not None:
            if 0 <= int(index) < 16:
                self._outputs[int(index)] = int(val)
            return True
        return self._outputs[:]

    def reports_commanded(self):
        """The simulator knows where it was sent (commanded_joint)."""
        return True

    def commanded_joint(self, **kwargs):
        """The position the controller starts its next move from. The
        sim has no following error: commanded = shown."""
        return [float(v) for v in self.joints]

    def tmove(self, samples, dt=0.01, stop_t=0.3, **kwargs):
        """Play one tmove as the controller does (firmware >= 312):
        ``samples`` = [[j0..j7], ...] spaced ``dt`` seconds, followed
        along their uniform cubic B-spline (components/core/tmove/
        follower.py) — the same curve the planner's limits were checked
        on, in the same (n + 1) * dt seconds. ``stop_t`` is the
        controller's halt ramp; the sim plays every motion to its end.
        Returns 2 on success. A first sample that is not the commanded
        position is refused exactly as RobotStation.tmove refuses it —
        the real controller would cover the difference in a
        millisecond."""
        if not samples:
            return 2
        gap = max(abs(float(a) - float(b)) for a, b in zip(self.joints, samples[0]))
        if gap > 0.001:
            raise RuntimeError(
                f"tmove: the first sample is {gap:.6f} away from the controller's commanded position "
                f"(limit 0.001) — refusing to send a jump")
        from .tmove import follower
        step_s = 1.0 / float(self.INTERP_FREQ)
        X = follower.curve(samples, float(dt), step_s)
        t_total = follower.duration(len(samples), float(dt))
        # Simulated-time stepping — see jmove: stalls slow the sim,
        # they never skip the pose along the path.
        t0 = time.perf_counter()
        pace = simclock.Pacer()
        for step in range(1, len(X)):
            self.joints = [float(v) for v in X[step]]
            sleep_for = pace.next(step_s)   # sim time: the speed control scales it
            self._tick_late("tmove", sleep_for, step)
            if sleep_for > 0:
                time.sleep(sleep_for)
        self.joints = [float(v) for v in samples[-1]]
        self._tick_summary("tmove", t0, t_total)
        return 2

    def _fw_profile_cont(self, jerk, accel, vel, d, v0_tick, a0_tick, to_stop):
        """Section profile with carried velocity — Motion::createProfile
        types 1/2 (the cont() wrapper) in the sim's per-tick unit
        convention (see create_profile: user units / FREQ powers, then
        the x1000 resolution scale). vFinal/aFinal come back in
        per-tick units, ready to carry into the next section."""
        F = float(self.FREQ)
        R = 1000.0
        if to_stop and v0_tick == 0.0 and a0_tick == 0.0:
            # Stop-to-stop section: cont() is the carried-velocity
            # engine and returns EMPTY for v0=0/vm=0 — the firmware
            # routes this case to createProfile type 0
            # (Motion::addJMove, combined_profile_type 0). Mirror it.
            prof0 = self.create_profile(jerk=jerk, accel=accel, vel=vel, d=d)
            return {"ticks": list(prof0["ticks"]), "jerks": list(prof0["jerks"]),
                    "vFinal": 0.0, "aFinal": 0.0}
        prof = _fw_cont(a0_tick * R, v0_tick * R,
                        jerk / (F * F * F) * R, accel / (F * F) * R,
                        (0.0 if to_stop else vel / F * R), d * R + 1.0e-6)
        ticks = [int(round(x)) for x in prof["ticks"] if int(round(x)) > 0]
        jerks = [j / R for j, x in zip(prof["jerks"], prof["ticks"]) if int(round(x)) > 0]
        v_final, a_final = prof["vFinal"] / R, prof["aFinal"] / R
        if to_stop or not ticks:   # firmware quirk: empty profile forces vFinal 0
            v_final, a_final = 0.0, 0.0
        return {"ticks": ticks, "jerks": jerks, "vFinal": v_final, "aFinal": a_final}

    def cjmove(self, joints, vajs, corners, err=None, **kwargs):
        """Sim twin of Dorna.cjmove with FIRMWARE fidelity (ports of
        server/motion.cpp): corner curves cut inside every intermediate
        target — the commanded midpoint is never touched — one
        tick-quantized S-curve per section with velocity carried
        across sections, full stop only at the chain end."""
        if not joints:
            return None
        if len(vajs) != len(joints) or len(corners) != len(joints):
            raise ValueError("cjmove: joints, vajs and corners must have the same length")
        targets = [[float(v) for v in p] for p in joints]
        return self._fw_chain_exec(list(self.joints), targets, vajs, corners,
                                   lambda pose, cur: [float(v) for v in pose])

    def clmove(self, joints, vajs, corners, tool_pose=[0, 0, 0, 0, 0, 0], err=None, **kwargs):
        """Sim twin of Dorna.clmove with FIRMWARE fidelity: the chain
        runs in xyzj space ([x, y, z, j3, j4, j5, aux…] — the
        controller's lmove space, straight TCP lines) with corner
        curves in that same space; ONE tool_pose for the whole chain
        (the controller sets the tool once and it persists)."""
        if not joints:
            return None
        if len(vajs) != len(joints) or len(corners) != len(joints):
            raise ValueError("clmove: joints, vajs and corners must have the same length")
        kin = self.dorna.kinematic
        kin.set_tcp_xyzabc(tool_pose)

        def to_xyzj(J):
            f = kin.fw(J[:6])
            return [float(f[0]), float(f[1]), float(f[2]),
                    float(J[3]), float(J[4]), float(J[5])] + [float(v) for v in J[6:]]

        def to_joints(pose, cur):
            return _xyzj_to_joints(pose, cur, tool_pose, kin)

        start = to_xyzj(list(self.joints))
        targets = [to_xyzj([float(v) for v in p]) for p in joints]
        return self._fw_chain_exec(start, targets, vajs, corners, to_joints)

    def _fw_chain_exec(self, start, targets, vajs, corners, to_joints):
        """Firmware-faithful chain playback (Motion::addJMove): section
        k drives [second half of previous corner] + line + [first half
        of own corner] under ONE carried-velocity profile; q maps
        across the concatenated paths exactly like the tick loop in
        the firmware. The sim assumes the whole chain is queued ahead
        (nextReady always true) — on the real robot a starved command
        queue breaks the chain into a stop, which the sim cannot
        show."""
        pts = [start] + [list(p) for p in targets]
        n = len(targets)
        dt = 1.0 / float(self.INTERP_FREQ)
        v_tick, a_tick = 0.0, 0.0
        last_curve = None
        cur_joints = list(self.joints)
        for k in range(n):
            vel, accel, jerk = (float(vajs[k][0]), float(vajs[k][1]), float(vajs[k][2]))
            has_next = k + 1 < n
            paths, d_total, curve = _fw_build_section(pts, corners, k, last_curve)

            prof = self._fw_profile_cont(jerk, accel, vel, d_total, v_tick, a_tick,
                                         to_stop=not has_next)
            duration = sum(prof["ticks"]) / float(self.FREQ)
            t0 = time.perf_counter()
            pace = simclock.Pacer()
            step = 0
            while True:
                t_sim = step * dt   # simulated time — stalls slow, never skip
                final = t_sim >= duration
                q, _, _ = self.traverse(prof["jerks"], prof["ticks"],
                                        q0=0.0, v0=v_tick, a0=a_tick,
                                        t=min(t_sim, duration))
                pose = _fw_path_pose(paths, min(max(q, 0.0), d_total))
                J = to_joints(pose, cur_joints)
                if J is None:
                    return -1  # IK failure mid-line (firmware error -110)
                cur_joints = [float(x) for x in J]
                self.joints = list(cur_joints)
                if final:
                    break
                step += 1
                sleep_for = pace.next(dt)   # sim time: the speed control scales it
                if sleep_for > 0:
                    time.sleep(sleep_for)
            v_tick, a_tick = prof["vFinal"], 0.0
            last_curve = curve
        # land exactly on the final target
        J = to_joints(pts[-1], cur_joints)
        if J is None:
            return -1
        self.joints = [float(v) for v in J]
        return 2

    def raw_output(self, index, val):
        """Sim twin of RobotStation.raw_output — record only, no sleep
        (the caller's IO thread owns the sequencing delays)."""
        if index is not None and 0 <= int(index) < 16:
            self._outputs[int(index)] = int(val)
        return True

    def get_all_output(self, **kwargs):
        return self._outputs[:]

    # motor
    def motor(self, val=None):
        return val

    # ── Axis / homing stubs ────────────────────────────────────────────
    # SDK methods that touch the motor controller. No hardware in sim,
    # so they all return 2 (the SDK's success sentinel) and let
    # higher-level helpers (Core.home_axis_with_stop / Recipe
    # set_axis_with_encoder, the project startup notebooks, etc.) call
    # them unconditionally. set_pid is remembered so get_pid reads it
    # back, as the controller does.
    def set_axis(self, **kwargs):
        return 2

    def set_pid(self, index=None, p=None, i=None, d=None, threshold=None, duration=None, **kwargs):
        pid = self._pid.setdefault(index, [0, 0, 0, 0, 0])
        for n, v in enumerate((p, i, d, threshold, duration)):
            if v is not None:
                pid[n] = v
        return 2

    def get_pid(self, index=None, **kwargs):
        return list(self._pid.get(index, [0, 0, 0, 0, 0]))

    def home_with_stop(self, **kwargs):
        return True

    def home_with_encoder_index(self, **kwargs):
        return True
    
    def is_homed(self, index=6):
        return True