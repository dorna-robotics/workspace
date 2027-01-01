# workspace/recipes/recipe.py

from copy import deepcopy
import hashlib
import json
import math
import threading
import time as _time
from mergedeep import merge
from dorna2 import pose as dorna_pose
from workspace.devices import DeviceDown
from workspace import simclock
from workspace.recipes.gated import gated
from dorna2 import Pose
from workspace.components.probe_calibration import ProbeCalibration
from workspace.components.core.core import _xyzj_to_joints
from workspace.components.core.core import TmoveOffPath
from workspace import recovery
from workspace.runtime import RobotFault



def _start_once(start):
    """A held exit's IO chain as ONE chain: the first call starts it and
    every later call (the blended travel, a flush, the output-order rule)
    gets the same handle. Claimed before it runs, so the chain's own
    _output_async — which applies the output-order rule — does not
    re-enter it."""
    box = {}

    def once():
        if "h" not in box:
            box["h"] = None
            box["h"] = start()
        return box["h"]
    return once

def _seg_dist(p, a, b):
    """Distance from joint vector ``p`` to the segment a→b (joint space)."""
    d = [y - x for x, y in zip(a, b)]
    dd = sum(v * v for v in d)
    t = 0.0 if dd == 0 else max(0.0, min(1.0, sum((q - x) * v for q, x, v in zip(p, a, d)) / dd))
    return math.sqrt(sum((q - (x + t * v)) ** 2 for q, x, v in zip(p, a, d)))


class RecipeError(Exception):
    """Raised when a recipe step fails (bad IK, missing tool, etc.)."""
    pass


class NoPathError(RecipeError):
    """The planner found no collision-free path."""


class Recipe:
    DEFAULTS = dict(
        # ref joints
        target_solid_name="body",
        target_anchor="center",
        target_offset=[0, 0, 50, 0, 180, 0],
        initial_joints=[0, 0, 0, 0, 0, 0, 0, 0],
        # Explicit reference pose (8 joints). When set, boot-time
        # reference IK is SKIPPED and every op anchors its IK branch
        # to exactly this pose — the deterministic way to pin which
        # arm solution a station uses (the construction pose is only
        # a proxy for it, and a proxy can land in the wrong branch).
        ref_joints=None,
        # IK
        left_approach=True,
        base_distance=350,
        rail_step=0,  # step size
        rail_span=0,  # number of tries around that point positive and negative directions
        # Motion type for everything OUTSIDE the planned travel —
        # contact groups, exits, unplanned hops. "jmove" (joint
        # geometry) or "lmove" (straight TCP). Continuity comes from
        # GROUPING: a multi-point group always runs as ONE chain via
        # the continuous twin (lmove group → clmove chain, jmove
        # group → cjmove chain); a single point is a discrete move.
        motion_type="lmove",
        # Per-recipe approach padding override (mm). None → each
        # method's own default. Per-call args still win.
        padding=None,
        # Corner-blend radius (mm) for fused approach motions — a
        # motion-SHAPING knob, independent of path planning (unplanned
        # touches fuse and blend too). 0 → classic discrete motions.
        blend=100.0,
        # Per-recipe has_motion_plan override. Full grammar:
        #   True / [True, "smove"|"tmove"|"cjmove"|"clmove"|"jmove"|"lmove"]
        #   False / [False, "jmove"|"lmove"|"cjmove"|"clmove"]
        # (see _motion_plan_mode). None → defer to the scene's
        # core.has_motion_plan. Per-call args still win.
        has_motion_plan=None,
        # Overlap the approach IO chain with the travel motion. True:
        # the chain runs in a side thread while the robot travels and
        # is joined + pin-verified at the gap stop (fast, but the
        # track-free output frames interleave with the motion
        # commands on the wire). False: the chain completes and
        # verifies BEFORE the motion starts — no interleaving, costs
        # the chain's duration (~1.35 s for a pneumatic gripper).
        io_overlap=True,
        # Cross-verb continuous motion (docs/motion-guide.md §12,
        # phase 1). True: this recipe's verbs DEPOSIT their last exit
        # group as a deferred tail instead of stopping there — the next
        # verb's fold fuses it with its planned travel into ONE chain;
        # any barrier (exit IO, an unfusable path, a failed action)
        # executes it to today's stop instead. A per-call ``fuse``
        # wins.
        #
        # fuse=True means REPLAY FUSION
        # (docs/internal/replay-fusion-plan.md): a seam holds ONLY when
        # a previous classic run recorded that the next motion merges
        # there (core/motion_book.json). Unrecorded seams execute
        # exactly like fuse=False and record themselves; a held seam
        # whose next motion doesn't match its record flushes classic
        # and drops the record. A seam's first pass is therefore
        # ALWAYS classic motion; its second pass fuses — in the next
        # run, or later in the same run if the seam comes round again
        # — and fuses WARM: the classic pass pre-warms the fold and
        # profile caches for the fused chain (_prewarm_fused). Only
        # where proven, which is why ON is a safe default: it never
        # gambles. ``fuse: false`` in recipes.j2 keeps a station
        # permanently classic (a deliberate stop, a read that needs a
        # clear robot).
        fuse=True,
        # The INBOUND side: does anything flow INTO this recipe's
        # approach? ``fuse`` governs what leaves a station, ``fuse_in``
        # what arrives at it. False means NOTHING does: (1) a tail the
        # previous verb left held is flushed (and its pending recording
        # cancelled) before the hop is planned, so the previous exit
        # runs to its normal stop; (2) this recipe's OWN travel is not
        # folded into its approach — the hop lands on the approach's
        # first point and stops, and the approach group then runs as
        # one chain by itself. The reason to want it: certification
        # picks ONE profile for a whole chain, so a station whose
        # approach ends in tight bends (the tool rack) throttles the
        # entire fused travel to the speed of its last corner.
        fuse_in=True,
        # The SHORT HOP: a fused chain runs on ONE certified profile,
        # and on a hop between neighbouring seats the tightest bend —
        # the lift turning into the travel — sets that profile for the
        # whole 40 mm (apc bench: adjacent rack slots certified to
        # accel 138 of 800, "bound by rail accel"). Below this
        # straight-line tool distance (mm, start pose to target) the
        # hop runs exactly as fuse_in=False: the held lift executes as
        # its own move, the travel stops at the approach's first point,
        # the approach runs as one chain. 0 disables it. smove ONLY:
        # the reason is smove's one profile per chain. A tmove is timed
        # point by point along its path, so a tight bend slows the
        # motion at that bend and nowhere else — a short hop joins.
        fuse_min_travel=75,
        # THE SPLIT RULE (core.smove_certify_split): an smove runs one
        # profile for its whole chain, set by its single worst bend.
        # When that profile is throttled below ``split_throttle`` of the
        # requested vel/accel, the chain is cut at the binding knot and
        # the halves certified on their own; the cut is kept only if the
        # total, one stop (``split_stop_s``) included, beats the whole
        # by ``split_min_gain``. At most ``split_max_cuts`` cuts. The
        # whole chain is always a candidate, so nothing is made slower.
        split_throttle=0.5,
        split_min_gain=0.2,
        split_max_cuts=2,
        split_stop_s=0.1,
        # True playback-rate knob: sf asks for the SAME path in 1/sf of
        # the time. Physics fixes the law — vel×sf, accel×sf², jerk×sf³
        # (each time-derivative pulls down another factor of sf). See
        # ``scaled_vaj``. The chain certifier clamps wherever geometry
        # can't deliver, and its [traj] line reports requested/achieved.
        speed_factor=0.5,
        # Corner blend radius for cont-jmove chains (mm/deg in the
        # chain's operating space) — matches the firmware default.
        # The commanded midpoints are never touched: the path cuts
        # inside each corner by min(corner, 0.4 * min(leg lengths)).
        corner=60.0,
        jmove_vaj=[200, 400, 2000],  # [200, 500, 3000],
        lmove_vaj=[600, 900, 3000],
        # Per-joint [vel, accel, jerk] ceilings for SMOVE folds — the
        # spline's global profile is derived so NO joint exceeds its
        # own row (core.smove_certify measures per joint). Rows are
        # j0..j5, rail, aux; sf applies on top (vel*s, accel*s^2,
        # jerk*s^3). Override per recipe in recipes.j2.
        max_vaj_joint=[
            [120, 500, 3000],   # j0
            [150, 500, 3000],   # j1
            [240, 800, 3000],   # j2
            [200, 600, 3000],   # j3
            [240, 800, 3000],   # j4
            [240, 800, 3000],   # j5
            [240, 800, 3000],   # rail
            [200, 600, 3000],   # aux
        ],
        # TMOVE limits ([True, "tmove"]) — two sets, ALWAYS applied
        # together; sf applies on top of both exactly as above.
        #   tmove_vaj_joint  per-joint [vel, accel, jerk], rows j0..j5,
        #                    rail, aux
        #   tmove_vaj_tcp    [vel mm/s, accel mm/s², jerk mm/s³] held on
        #                    EVERY point the flange carries (the tool
        #                    and its load, as attached at that moment)
        # From the dynamics study (2026-12): with 1 kg on the flange no
        # motor passes 2/3 of its pull-out torque in any pose. The
        # joint rows alone do NOT give that — the tool acceleration
        # limit does; raise one only with the other in view.
        tmove_vaj_joint=[
            [225, 1000, 6000],  # j0
            [150, 1000, 6000],  # j1
            [320, 1600, 6000],  # j2
            [200, 600, 3000],   # j3
            [240, 800, 3000],   # j4
            [240, 800, 3000],   # j5
            [600, 1600, 6000],  # rail
            [200, 600, 3000],   # aux
        ],
        tmove_vaj_tcp=[1000, 2000, 8000],
        # ERR LIMITS (controller firmware 313): how far each joint may
        # lag its setpoint during a CHECKED motion before the controller
        # halts it — err0..err5 the arm joints (deg), err6 the rail
        # (mm), err7 aux. A trip stops the robot and asks the operator
        # (workspace.recovery). Checked in touch(): every approach group except
        # the travel (group 0 when travel=True: the fold / tmove), and
        # every exit group that runs there — never the travel, never an
        # exit group held as a fusion tail. Values: the 20-tube falcon
        # run's normal peaks (2026-12-24) x2-3. recipes.j2 ``err:``
        # overrides per key ({err5: 3.0} keeps the rest); a None value
        # = that joint unchecked; ``err: null`` = nothing checked. A
        # recipe sending its own motions passes ``err=`` itself.
        err={"err0": 0.3, "err1": 1.0, "err2": 1.5, "err3": 0.5,
             "err4": 1.5, "err5": 0.5, "err6": 1.5},
        # The robot's moves after a fault (workspace.recovery: Clear, on
        # in / out, the way back after a hand move): one discrete move
        # per waypoint, at this [vel, accel, jerk] (sf on top), no IO.
        back_out_vaj={"lmove": [50, 500, 2000], "jmove": [20, 200, 1000]},
        # calibration
        calibration_name=None,
        calibration=True,
        calibrate_abc=False,
        calibration_targets=None,   # None auto-detects every clb_ anchor
    )

    def __init__(self, workspace, core, component=None, **kwargs):
        """Construct the recipe + IK-validate the scene at boot.

        Merges ``self.DEFAULTS`` with ``kwargs`` (caller wins), wires
        the workspace / core / component references, and **runs IK
        against the component's reference anchor immediately** so a
        misconfigured scene (bad anchors, unreachable poses, missing
        ``clb_*`` calibration targets) raises ``RecipeError`` at
        workspace boot — never silently during a workflow.

        Args:
            workspace: The :class:`Workspace` this recipe lives in.
            core: The :class:`Core` component (robot + kinematics).
            component: The component this recipe drives.
            **kwargs: Any ``DEFAULTS`` key — overrides for IK params
                (``left_approach``, ``base_distance``, …), motion
                (``speed_factor``, ``motion_type``, ``*_vaj``), or
                calibration (``calibration_name``, ``calibrate_abc``,
                …). Unknown keys are merged into the DEFAULTS dict
                but only used if ``DEFAULTS`` declares them.

        Raises:
            RecipeError: If no valid reference joints could be found
                for the component's ``target_solid_name`` /
                ``target_anchor`` / ``target_offset`` at the given
                ``base_distance`` / rail range. Fix the scene yaml or
                widen ``base_distance`` / ``rail_span`` and relaunch.
        """
        # prm
        prm = deepcopy(self.DEFAULTS)  # default
        merge(prm, kwargs)  # self

        # init
        self.workspace = workspace
        self.core = core
        # Behind the gate (recipes/gated.py): every op the recipe calls on
        # its component settles a held motion tail and observes pause.
        self.component = gated(component, self)

        # IK
        self.left_approach = prm["left_approach"]
        self.base_distance = prm["base_distance"]
        self.rail_step = prm["rail_step"]
        self.rail_span = prm["rail_span"]

        # motion
        self.motion_type = prm["motion_type"]
        if self.motion_type not in ("jmove", "lmove"):
            raise RecipeError(
                f"motion_type must be 'jmove' or 'lmove', got {self.motion_type!r}")
        self.padding = prm["padding"]
        self.blend = prm["blend"]
        self.has_motion_plan = prm["has_motion_plan"]
        self.io_overlap = prm["io_overlap"]
        self.fuse = prm["fuse"]
        self.fuse_in = prm["fuse_in"]
        self.fuse_min_travel = float(prm["fuse_min_travel"])
        self.split_throttle = float(prm["split_throttle"])
        self.split_min_gain = float(prm["split_min_gain"])
        self.split_max_cuts = int(prm["split_max_cuts"])
        self.split_stop_s = float(prm["split_stop_s"])
        self.speed_factor = prm["speed_factor"]
        # The profile multipliers [kv, ka, kj] the speed factor stands
        # for: a number s is the physical time-scale [s, s², s³]; a
        # 3-vector is taken as written, one multiplier per term.
        self.vaj_scale = self._vaj_scale(self.speed_factor)
        self.corner = prm["corner"]
        self.jmove_vaj = prm["jmove_vaj"]
        self.lmove_vaj = prm["lmove_vaj"]
        self.max_vaj_joint = [[float(x) for x in row] for row in prm["max_vaj_joint"]]
        self.tmove_vaj_joint = [[float(x) for x in row] for row in prm["tmove_vaj_joint"]]
        self.tmove_vaj_tcp = [float(x) for x in prm["tmove_vaj_tcp"]]
        self.err = dict(prm["err"]) if prm["err"] else None
        self._flight = None        # the travel in flight (_fly)
        self.back_out_vaj = {k: [float(x) for x in v] for k, v in prm["back_out_vaj"].items()}

        # calibration
        self.calibration = prm["calibration"]
        self.calibrate_abc = prm["calibrate_abc"]
        if prm["calibration_name"] is None and component is not None:
            self.calibration_name = f"{self.component.name}_{self.left_approach}_{self.base_distance}_{self.rail_step}_{self.rail_span}"
        else:
            self.calibration_name = prm["calibration_name"]
        self.calibration_targets = prm["calibration_targets"]

        if component is not None:
            if prm["ref_joints"] is not None:
                # Branch pinned by the recipe — no reference IK.
                self.ref_joints = [float(v) for v in prm["ref_joints"]]
            else:
                # find the reference joints used later for every IK
                J, C = self.core.IK(
                    target_solid=self.component.assembly[prm["target_solid_name"]],
                    target_anchor=prm["target_anchor"],
                    target_offset=prm["target_offset"],
                    base_distance=self.base_distance,
                    rail_step=self.rail_step,
                    rail_span=self.rail_span,
                    ref_joints=prm["initial_joints"],
                    left_approach=self.left_approach,
                )
                if C != 2:
                    # SAY WHICH FAILURE IT WAS. The three IK status
                    # codes need three different fixes — a rail-envelope
                    # miss is solved by moving the station or changing
                    # base_distance/rail_span, an unreachable pose by
                    # re-orienting it — and reporting none of them sent
                    # people to re-measure geometry that was already fine.
                    why = {
                        -1: (f"no rail position puts the robot base "
                             f"{self.base_distance} mm from the target within "
                             f"the rail limits — the station is out of the "
                             f"rail envelope"),
                        -2: "the IK solver raised on every attempt",
                        -3: ("the IK solver ran but found no solution for any "
                             "attempt — the pose is unreachable or the "
                             "approach orientation is wrong"),
                    }.get(C, f"IK returned status {C}")
                    raise RecipeError(
                        f"could not find a valid reference joint for "
                        f"{self.component.name}: {why} "
                        f"(anchor={prm['target_anchor']!r}, "
                        f"base_distance={self.base_distance}, "
                        f"rail_step={self.rail_step}, "
                        f"rail_span={self.rail_span}, "
                        f"left_approach={self.left_approach})"
                    )
                self.ref_joints = J
        else:
            # No station component (bare robot handle, device-only
            # recipes): the reference pose is the initial joints — or an
            # explicit ref_joints pin — so every recipe exposes a
            # meaningful pose without a solve.
            src = prm["ref_joints"] if prm["ref_joints"] is not None else prm["initial_joints"]
            self.ref_joints = [float(v) for v in src]

    @property
    def rt(self):
        # Workspace Runtime (pause/stop/resume aware + robot_api proxy + lock)
        return self.workspace.rt

    def gated(self, component):
        """A component this recipe reaches dynamically (the tool on the
        flange, a second component it drives), behind the same gate as
        ``self.component``. Every device op a recipe calls goes through
        a gate — there is no ungated path from a workflow to hardware."""
        return gated(component, self)

    # ── Axis-init helpers ───────────────────────────────────────────────────
    # Bundle the 3-step startup sequence (set_axis + set_pid + a homing
    # call) into a single recipe method. ``axis_cfg`` is the same dict
    # held in ``core.rail_cfg`` / ``feeder.axis_cfg`` and must contain:
    # axis, offset, usem, usee, pprm, tprm, ppre, tpre, p, i, d,
    # duration, threshold. The 1 s settle between SDK calls is via
    # ``rt.delay`` so an operator pause mid-startup is honoured.
    # SimulationAPI stubs each underlying SDK call to return 2
    # immediately, so these helpers work transparently in sim mode
    # too — no special-casing needed here.
    def set_axis_with_stop(self, axis_cfg, dir=-1):
        """Init an axis and home it against a hard stop (rail-style) — the
        robot's own op, Core.home_axis_with_stop (the operator's Home Rail
        runs it too). Returns True iff the axis reports homed afterwards —
        the caller must gate any motion that assumes a homed axis on this
        (return False from the action so the planner retries/replans
        instead of moving on an unhomed rail). Already-homed axes
        short-circuit to True, so calling this every Start is cheap.
        Raises when the axis's PID could not be restored after the homing."""
        return self.core.home_axis_with_stop(axis_cfg, dir=dir)

    def set_axis_with_encoder(self, axis_cfg, dir=-1):
        """Init an axis and home it against an encoder index (feeder-style)."""
        api = self.core.robot_api
        rt = self.rt
        api.set_axis(
            index=axis_cfg["axis"],
            usem=axis_cfg["usem"], usee=axis_cfg["usee"],
            pprm=axis_cfg["pprm"], tprm=axis_cfg["tprm"],
            ppre=axis_cfg["ppre"], tpre=axis_cfg["tpre"],
        )
        rt.delay(1)
        api.set_pid(
            index=axis_cfg["axis"],
            p=axis_cfg["p"], i=axis_cfg["i"], d=axis_cfg["d"],
            duration=axis_cfg["duration"], threshold=axis_cfg["threshold"],
        )
        if not rt.is_homed(index=axis_cfg["axis"]):
            rt.delay(1)
            return api.home_with_encoder_index(
                index=axis_cfg["axis"], val=axis_cfg["offset"], dir=dir
            )


    # ── Solid / tool queries ────────────────────────────────────────────────

    def solid_attached_to_tool(self, tool):
        """Return the solid currently gripped by ``tool`` (at its ``tcp`` anchor), or None."""
        for child in tool.assembly[next(iter(tool.assembly))].children["tcp"]:
            return child["child_solid"]
        return None

    def solid_attached_to_anchor(self, solid, anchor):
        """Return the first child solid attached to ``anchor`` on ``solid``, or None.

        Used to check whether a slot/anchor is occupied (e.g. "is there a tube
        at rack slot A1?").
        """
        try:
            for child in solid.children[anchor]:
                return child["child_solid"]
        except Exception:
            pass
        return None

    def solid_hierarchy(self, parent_solid, parent_anchor, connection_anchor="place"):
        """Return the stack of solids sitting at ``parent_anchor`` of ``parent_solid``.

        Walks down through ``connection_anchor`` (default "place") repeatedly so
        that stacked items (e.g. a tube sitting on a cap sitting in a rack)
        are returned in bottom-up order.

        Returns:
            List of solids, bottom first. Empty if nothing is attached.
        """
        load_list = []
        first_child = self.solid_attached_to_anchor(parent_solid, parent_anchor)
        if first_child is None:
            return load_list
        load_list = [first_child]
        while True:
            child = self.solid_attached_to_anchor(load_list[-1], connection_anchor)
            if child is not None:
                load_list.append(child)
            else:
                return load_list

    # ── Shared helpers ──────────────────────────────────────────────────────

    def _apply_output_config(self, rt, output_list, phase=""):
        """Apply an IO output list: [[config, get_call, set_call], ...].

        MEMORY-LESS by default: the full sequence fires every time, even
        when the tracked ``output_state`` says the actuator is already
        there. The tracked state is software memory, not a hardware
        read — a gripper parked in the tool rack can be closed by hand
        (or an air glitch) without the memory noticing, and skipping
        the open sequence on that belief means descending onto the item
        with closed fingers.

        THE ONE EXCEPTION — entries marked ``"skip_if_state"`` (the
        hold-side tool_enable during a place approach): a chain is a
        SEQUENCE, and refiring one that is not idempotent from its own
        end state (e.g. the tube gripper's open chain pulses a pin) can
        transiently disengage a HELD item mid-carry. There, memory says
        engaged → don't refire; the async barrier still verifies the
        hold pins physically before any contact motion. If memory says
        disengaged, it fires (a re-grip attempt loses nothing).
        """
        self._held_exit_io_first(join=True)
        seq = []
        skipped = 0
        for entry in output_list:
            _config, get_call, set_call = entry[0], entry[1], entry[2]
            if (len(entry) > 3 and entry[3] == "skip_if_state"
                    and get_call is not None and set_call is not None
                    and get_call[0](*get_call[1]) == set_call[1][0]):
                skipped += 1
                continue
            for c in _config:
                if len(c) < 2 or c[0] is None:
                    continue
                delay = float(c[2]) if len(c) > 2 and c[2] else 0.0
                seq.append((int(c[0]), int(c[1]), delay))
            if set_call is not None:
                set_call[0](*set_call[1])
        if output_list:
            # THE io timeline (core/fusion_log.jsonl): mode "sync" =
            # robot stopped for the chain's full duration.
            self.core.fusion_journal(
                "io_fire", owner=type(self).__name__, phase=phase or None,
                mode="sync", pins=[[p, v] for p, v, _ in seq],
                skipped=skipped or None,
                dur=round(sum(d for _, _, d in seq), 3))
        rt.checkpoint()
        # Pin frames go through the normal QUEUE (queue 0) so they stay
        # synced with the motion — a touch-time output must execute
        # after the motion ahead of it. The inter-pin delays are HOST
        # side (_time.sleep) and never queued `sleep` frames: a queued
        # sleep occupies the controller's motion queue, so it delays
        # whatever motion sits behind it and breaks a cont chain's
        # lookahead. Same rule as the overlapped chain — the host owns
        # IO timing everywhere; only pin states go to the controller.
        for pin, val, delay in seq:
            rt.output(config=[[pin, val, 0]])
            if delay > 0:
                simclock.sleep(delay)

    # ── Overlapped approach IO ──────────────────────────────────────────
    # The approach-side IO chain (e.g. opening the gripper: pins with
    # ~1.35s of pneumatic sequencing) can run WHILE the robot travels
    # to the point above the target. Two controller semantics make
    # this work:
    #   * the pin frames go out with queue=1 (BYPASS) via
    #     RobotStation.raw_output — never play(), never the shared
    #     _track slot. queue=0 would enqueue them behind the travel
    #     they are meant to overlap and inject frames between a cont
    #     chain's queued sections.
    #   * because a bypassing frame carries no queued `sleep`, the
    #     HOST owns the inter-pin timing — the side thread sleeps the
    #     config's delays itself, reproducing exactly what the queued
    #     form would have done.
    # Before the descent segment a HARD barrier joins the thread AND
    # verifies the physical pin states — the contact motion cannot
    # start on an unfinished or failed chain. Touch-time IO is NOT
    # overlapped: it goes through the normal queued output(config=…),
    # which is inherently synced with the motion.

    def _held_exit_io_first(self, join):
        """THE output-order rule: outputs go out in the order the verbs
        asked for them. A held tail carries the previous verb's exit IO
        (fired at the blended travel's start); any output this verb sends
        while it is held would overtake it, so the held exit's chain goes
        first. ``join`` waits for it (the queued, synchronous path —
        the lane already orders a background chain behind it).

        Bench, falcon tool rack 2026-12-22: place then pick, blended —
        the pick opened the changer (out2=1, pin in), the place's held
        exit closed it 0.27 s later (out2=0, pin out), and the pick came
        down onto the tool with the pin out: stalled 5 mm high, alarm."""
        held = self.core._motion_tail
        start = held.get("io_start") if held is not None else None
        if start is None:
            return
        h = start()
        if join and h is not None:
            self._output_join(h)

    def _output_async(self, output_list, phase=""):
        """Fire an IO chain in a side thread. Returns a handle for
        ``_output_join``. Memory-less like _apply_output_config."""
        self._held_exit_io_first(join=False)
        api = self.core.robot_api
        seq = []        # flattened [(pin, val, delay), ...]
        expected = {}   # pin -> final commanded value
        setters = []
        skipped = 0
        for entry in output_list:
            _config, get_call, set_call = entry[0], entry[1], entry[2]
            # "skip_if_state" (hold-side chains): don't refire an
            # engaged actuator — a non-idempotent sequence could
            # transiently drop the held item — but DO record its pins
            # as expected, so the barrier still physically verifies the
            # hold before the descent.
            skip_fire = (
                len(entry) > 3 and entry[3] == "skip_if_state"
                and get_call is not None and set_call is not None
                and get_call[0](*get_call[1]) == set_call[1][0]
            )
            if skip_fire:
                skipped += 1
            for c in _config:
                if len(c) < 2 or c[0] is None:
                    continue
                pin, val = int(c[0]), int(c[1])
                delay = float(c[2]) if len(c) > 2 and c[2] else 0.0
                if not skip_fire:
                    seq.append((pin, val, delay))
                expected[pin] = val
            if set_call is not None and not skip_fire:
                setters.append(set_call)
        state = {"exc": None}
        if output_list:
            # THE io timeline: mode "overlap" = fired here, robot free
            # to move; the join barrier line closes the pair.
            self.core.fusion_journal(
                "io_fire", owner=type(self).__name__, phase=phase or None,
                mode="overlap", pins=[[p, v] for p, v, _ in seq],
                skipped=skipped or None,
                dur=round(sum(d for _, _, d in seq), 3))

        # ONE ordered lane for all background chains (core comment):
        # this chain runs only after its predecessor finishes, and the
        # channel's expected-pin ledger advances in submission order.
        core = self.core
        prev_done = core._io_prev_done
        done = threading.Event()
        core._io_prev_done = done
        for pin, val in expected.items():
            core._io_expected[pin] = val

        def _run():
            try:
                if prev_done is not None and not prev_done.wait(timeout=30.0):
                    raise RecipeError("predecessor IO chain never finished")
                for pin, val, delay in seq:
                    api.raw_output(pin, val)
                    if delay > 0:
                        simclock.sleep(delay)
                for set_call in setters:
                    set_call[0](*set_call[1])
            except Exception as ex:  # surfaced at the join barrier
                state["exc"] = ex
            finally:
                done.set()

        t = threading.Thread(target=_run, daemon=True, name="approach-io")
        t.start()
        return {
            "thread": t,
            "done": done,
            "expected": expected,
            "state": state,
            "duration": sum(d for _, _, d in seq),
            "phase": phase,
            "owner": type(self).__name__,
        }

    def _output_join(self, handle):
        """The barrier: block until the chain finished, surface its
        errors, and verify the physical pin states. Raises RecipeError
        before any contact motion can run on a bad chain."""
        if handle is None:
            return
        _t0 = _time.time()

        def _log(ok, reason=None):
            self.core.fusion_journal(
                "io_join" if ok else "io_fail",
                owner=handle.get("owner"), phase=handle.get("phase") or None,
                waited_ms=int((_time.time() - _t0) * 1000),
                reason=reason)

        # Generous timeout: the ordered lane may put predecessors ahead
        # of this chain.
        handle["thread"].join(timeout=handle["duration"] + 35.0)
        if handle["thread"].is_alive():
            _log(False, "chain did not finish in time")
            raise RecipeError("approach IO chain did not finish in time")
        if handle["state"]["exc"] is not None:
            _log(False, str(handle["state"]["exc"]))
            raise RecipeError(f"approach IO chain failed: {handle['state']['exc']}")
        self.rt.checkpoint()
        if not handle["expected"]:
            _log(True)
            return
        states = None
        try:
            states = self.core.robot_api.get_all_output()
        except Exception:
            states = None
        if isinstance(states, dict):  # tolerate {"out3": 1, ...} form
            states = [states.get(f"out{i}") for i in range(16)]
        if not isinstance(states, (list, tuple)):
            _log(False, "could not read output states")
            raise RecipeError(
                "approach IO verification impossible — could not read "
                f"output states (got {type(states).__name__})"
            )
        # Verify against the CHANNEL's latest commanded intent for the
        # pins this chain touched: an ordered successor that already
        # (legitimately) overwrote a shared pin must not fail this
        # chain's barrier — the world matching the newest command IS
        # correct.
        ledger = self.core._io_expected
        bad = {
            pin: {"expected": ledger.get(pin, val), "actual": states[pin]}
            for pin, val in handle["expected"].items()
            if pin < len(states) and states[pin] != ledger.get(pin, val)
        }
        if bad:
            _log(False, f"pin verification failed: {bad}")
            raise RecipeError(f"approach IO verification failed: {bad}")
        _log(True)

    def _calibrate_offset(self, target_solid, target_anchor, offset):
        """Apply calibration correction to a single offset, return corrected offset."""
        pose_in_world = target_solid.pose(anchor=target_anchor, offset=offset)
        corrected_pose_frame = Pose(
            pose=self.core.calibration.interpolate(
                pose_in_world,
                dict_name=self.calibration_name,
                calibrate_abc=self.calibrate_abc,
            )
        )
        anchor_frame = Pose(pose=target_solid.pose(anchor=target_anchor))
        return corrected_pose_frame.pose(in_frame=anchor_frame)

    @simclock.computing             # computes in real time: the sim speed doesn't stretch it
    def _solve_ik(self, target_solid, target_anchor, offset, tool_dict, j5_override=None):
        """Solve IK for a single offset with optional calibration. Returns joint values.

        Calibration corrects the target pose and, where a multi-yaw probe
        calibration stored one, adds the measured wrist correction to j5
        after IK. A j5 pin (``j5_override``, e.g. a tool's ``lock_j5``)
        wins over that correction."""
        dj5 = 0.0
        if self.calibration:
            cal = self.core.calibration
            if cal.has_j5(self.calibration_name):
                dj5 = cal.j5(target_solid.pose(anchor=target_anchor, offset=offset),
                             dict_name=self.calibration_name)
            offset = self._calibrate_offset(target_solid, target_anchor, offset)

        J, C = self.core.IK(
            target_solid=target_solid,
            target_anchor=target_anchor,
            target_offset=offset,
            tool_solid=tool_dict["solid"],
            tool_anchor=tool_dict["anchor"],
            tool_offset=tool_dict["offset"],
            base_distance=self.base_distance,
            rail_step=self.rail_step,
            rail_span=self.rail_span,
            ref_joints=self.ref_joints,
            left_approach=self.left_approach,
        )

        if C != 2:
            raise RecipeError("could not find a valid pose")

        if j5_override is not None:
            # On an infinite-wrist robot the pin is re-based to the
            # nearest 360°-equivalent of the live j5 (same shaft
            # angle, no unwinding); identity on a limited robot.
            J[5] = self.core.unwrap_j5(j5_override)
        elif dj5:
            J[5] = float(J[5]) + dj5

        return J

    def _pin_j5(self, points, j5_override):
        """Force j5 on every TARGET point of an executed path. The
        first point is the robot's live position and stays untouched —
        the wrist rolls to the pinned value over the first segment.
        j5 is the roll about the tool axis, so the pinned path drives
        the same tip trajectory with the wrist held.

        The pin is unwrapped against the live wrist (turn-carry —
        ``core.unwrap_j5``): a canonical pin like the needle gripper's
        ``lock_j5: 0`` names the SHAFT angle, not the firmware
        counter. Stamping the raw 0 onto a wound wrist (after
        decapping) would command a multi-turn unwind to firmware
        zero. Identity on a limited wrist, and idempotent for a pin
        that is already wound (the "keep" mode passes live j5).
        """
        if j5_override is None or not points:
            return points
        pin = self.core.unwrap_j5(j5_override)
        pts = [list(p) for p in points]
        for p in pts[1:]:
            p[5] = pin
        return pts

    # ── deferred motion tail (docs/motion-guide.md §12, phase 1) ─────

    def _cur_joints(self):
        """Live joints, or the frontier of a held motion tail — the
        ONE reference every motion build must use (never rt.joint()
        directly), so a deferred tail keeps downstream IK honest."""
        return self.core._live_joints()

    def _tail_deposit(self, rt, group, target_solid, target_anchor,
                      tool_dict, j5_override, vaj_map, output_exit=None):
        """Hold the verb's LAST exit group as a deferred tail instead of
        executing it. Solved NOW (IK + j5 pin, exactly what execution
        would command); the flush closure replays the group through the
        normal path — the robot has not moved since deposit, so the
        replay reproduces today's motion bit for bit.

        Replay fusion: holds ONLY when the book has this seam. Returns
        (held, arm_key): (True, None) on hold; (False, key) for an
        unrecorded seam — the caller executes the group classically and
        arms ``key`` AFTER it ran; (False, None) when the group didn't
        solve."""
        try:
            pts = [[float(v) for v in self._cur_joints()]]
            for offset in group:
                J = self._solve_ik(target_solid, target_anchor, offset,
                                   tool_dict, j5_override)
                pts.append([float(v) for v in J])
        except Exception:
            return False, None

        # Key on the SOLVED exit targets only — pts[0] is the live
        # encoder reading and differs every real run (see book_key).
        key = self.core.book_key(type(self).__name__, pts[1:])
        sig = self.core.book_lookup(key)
        if sig is None:
            self.core.book_candidate(key, pts)   # for run 1's pre-warm
            return False, key

        tp = [0, 0, 0, 0, 0, 0]
        if tool_dict and tool_dict.get("solid") and tool_dict.get("anchor"):
            tp = tool_dict["solid"].pose(anchor=tool_dict["anchor"],
                                         in_frame=self.core.robot_flange,
                                         offset=tool_dict["offset"])

        # Deferred exit IO: rides with the tail, fired as a BACKGROUND
        # chain when the fused motion starts and joined + pin-verified
        # at its end — same overlap contract as approach IO. Any
        # clearance lead the station needs is a declared delay row in
        # its own IO config. The FLUSH path uses the same lane-ordered
        # fire+join — a synchronous apply here raced the next verb's
        # already-in-flight approach chain on the lane (bench: the
        # {pin: expected 1, actual 0} verification failure returned).
        io_sync = None
        exit_io = None
        if output_exit:
            io_sync = lambda: self._apply_output_config(rt, output_exit,
                                                        phase="exit-sync")
            exit_io = _start_once(lambda: self._output_async(
                output_exit, phase="exit-deferred"))

        def _flush():
            io_h = exit_io() if exit_io else None
            self._run_exit(lambda: self._move_along_path(
                rt, group, target_solid, target_anchor, tool_dict=tool_dict,
                j5_override=j5_override, vaj_map=vaj_map), lambda: pts, 1, tp)
            if io_h is not None:
                self._output_join(io_h)

        tail = {
            "points": pts,
            "motion_class": self.motion_type,
            "tool_pose": [float(v) for v in tp],
            "owner": type(self).__name__,
            "flush_fn": _flush,
            "book_key": key,
            "book_sig": sig,
            "start_xyz": self._tool_world_xyz(tp),   # for _hop_mm (fallback)
            "target_xyz": [float(v) for v in target_solid.pose(anchor=target_anchor)[:3]],
        }
        if output_exit:
            tail["io_start"] = exit_io
            tail["io_join"] = lambda h: self._output_join(h)
            tail["io_sync"] = io_sync
        self.core.tail_deposit(tail)
        return True, None

    def _tail_deposit_lift(self, rt, J, vaj, owner=None, tool_pose=None):
        """Hold a single pre-solved lift/hop target as a deferred tail —
        for motions that don't go through ``touch``'s exit machinery
        (the decapper's post-screw lift, retract's direct lmove). The
        flush closure replays the exact lmove the verb would have run.

        Replay fusion: held ONLY when the book has this seam; an
        unrecorded seam executes the lmove classically HERE and arms
        the recording afterwards (arming after the motion so the lift
        itself cannot cancel it at the gate)."""
        J = [float(v) for v in J]
        vel, accel, jerk = vaj
        tp = [float(v) for v in (tool_pose or [0, 0, 0, 0, 0, 0])]
        who = owner or type(self).__name__
        pts = [[float(v) for v in self._cur_joints()], list(J)]

        # Key on the OWNER alone: a lift's target is solved relative
        # to the live tool pose (the screw's end, the current hover) —
        # encoder-contaminated, so any point in the key re-records
        # every occurrence and never matches (bench book: seven
        # near-duplicate decap-lift rows, identical partner). The
        # partner list does the discriminating: arriving targets are
        # absolute station solves, matched exactly; wrong-occurrence
        # holds flush classic and learn — converging, never gambling.
        key = self.core.book_key(who, [])
        sig = self.core.book_lookup(key)
        if sig is None:
            self._move(rt, "lmove", J, "lift", (vel, accel, jerk), tool_pose=tp)
            self.core.book_candidate(key, pts)   # for run 1's pre-warm
            self.core.book_arm(key)
            return

        def _flush():
            self._move(rt, "lmove", J, "lift", (vel, accel, jerk), tool_pose=tp)

        self.core.tail_deposit({
            "points": pts,
            "motion_class": "lmove",
            "tool_pose": tp,
            "owner": who,
            "flush_fn": _flush,
            "book_key": key,
            "book_sig": sig,
            "start_xyz": self._tool_world_xyz(tp),   # for _hop_mm
        })

    def _tail_deposit_chain(self, rt, points, primitive, vaj_map, motion_plan_kwargs, io=None, carried=None):
        """Hold a WHOLE planned hop (park, direct planned moves) as a
        deferred tail — its arrival has no settle semantics, so the hop
        rides into the next fold instead of stopping at its target.
        Planner waypoints are straight joint segments, so the chain
        carries jmove class. ``io`` carries a merged tail's deferred
        exit IO forward: (io_start, io_join, io_sync); ``carried`` =
        that merged tail (whose motion its legs are).

        Replay fusion: holds ONLY when the book has this seam. Returns
        (held, arm_key) — an unrecorded seam returns (False, key): the
        caller executes the hop classically and arms ``key`` AFTER it
        ran."""
        pts = [[float(v) for v in p] for p in points]
        who = f"{type(self).__name__} planned hop"

        # Key on the hop's FINAL target only: pts[0] is live encoders
        # and the intermediate waypoints are the sampling planner's —
        # both vary; the destination is the hop's identity.
        key = self.core.book_key(who, [pts[-1]])
        sig = self.core.book_lookup(key)
        if sig is None:
            self.core.book_candidate(key, pts)   # for run 1's pre-warm
            return False, key

        def _flush():
            self._hop(lambda: self._fly(rt, pts, vaj_map["jmove"], primitive, io=io,
                                        padding=motion_plan_kwargs.get("padding")),
                      pts[-1], motion_plan_kwargs)

        tail = {
            "points": pts,
            "motion_class": "jmove",
            "tool_pose": [0, 0, 0, 0, 0, 0],
            "owner": who,
            "flush_fn": _flush,
            "book_key": key,
            "book_sig": sig,
            "start_xyz": self._tool_world_xyz([0, 0, 0, 0, 0, 0]),   # for _hop_mm
        }
        if io:
            tail["io_start"], tail["io_join"] = io[0], io[1]
            tail["io_sync"] = io[2]
        if carried:
            tail["owners"] = carried["owners"] + [(recovery.owner(), pts[-1])]
        self.core.tail_deposit(tail)
        return True, None

    def _prewarm_fused(self, rec, fold_base, points, planned, vaj_map, measured,
                       blend, padding):
        """Run 1 just RECORDED a seam (its tail ran classic, this fold
        followed). Build the chain run 2 will splice — tail + this fold
        — and put it in the fold cache under the seam-keyed row and in
        the profile cache, so run 2 fuses WARM instead of computing
        both on its first fused pass (bench: run 2 spent 3.2 s on folds
        and certification that run 3 then found cached). Runs after
        the classic motion returned, so it delays nothing; never
        raises.

        THE CHAIN STORED IS THE CHAIN A LIVE MERGE WOULD SEND: the
        splice is blended, seam included, before it is stored. Without
        that every pre-warmed row carried the raw corner where the
        held lift meets the travel — 81 to 109 degrees on the bench
        (bna, 2026-09-23, 118 of 118 rows) — and run 2 rode a spline
        through it at speed while run 1, stopping at the lift top,
        never had the corner at all."""
        try:
            key, tail_pts = rec
            if not tail_pts or len(tail_pts) < 2:
                return
            _t0 = _time.perf_counter()
            spliced = [list(q) for q in tail_pts] + [list(q) for q in points[1:]]
            if planned == "smove":
                blended = self.core.blend_points(
                    spliced, blend, tool_pose=measured["tool_pose"], from_idx=1,
                    padding=padding)
                if blended is not None:
                    spliced = blended
            self.core.fold_cache_put(json.dumps([fold_base, str(key)]), spliced, measured)
            chain = self.core.chain_sliver_dedup(
                [[float(v) for v in tail_pts[0]]] + [list(q) for q in spliced[1:]])
            # (a tmove chain has no smove profile to certify — its
            # trajectory is solved, checked and cached by
            # core.tmove_plan when the fused chain first runs)
            if len(chain) >= 2 and planned != "tmove":
                vel, accel, jerk = self.scaled_vaj(vaj_map["jmove"])
                # The split rule's certifies too, so run 2 finds them warm.
                self.core.smove_certify_split(
                    chain, vel, accel, jerk, joint_caps=self.scaled_caps(),
                    throttle=self.split_throttle, min_gain=self.split_min_gain,
                    max_cuts=self.split_max_cuts, stop_s=self.split_stop_s,
                    owner=type(self).__name__)
            ms = round((_time.perf_counter() - _t0) * 1000)
            print(f"[fusion] pre-warmed the fused chain for the next run ({ms} ms)")
            self.core.fusion_journal("prewarm", owner=type(self).__name__,
                                     pts=len(spliced), ms=ms)
        except Exception as ex:
            print(f"[fusion] pre-warm skipped: {ex}")

    def _fuse_tail_points(self, tail, points, primitive):
        """Splice a held tail onto the front of a fold path — ONE fused
        chain. ``points[0]`` is the frontier (== the tail's endpoint)
        and the tail is already exit-pinned, so the splice is exact.
        The tail rides as BARE knots for every primitive — exit legs
        only need to run NEAR their line, so no 5 mm densify (user
        decision; matches how cjmove/clmove always carried tails)."""
        return [list(p) for p in tail["points"]] + [list(p) for p in points[1:]]

    def _wire_verb(self, verb, anchor=None):
        """Verb entry: one fusion-journal line + the wire-attribution
        context (core.wire_context) that stamps every robot_log row
        with this verb's vid + tag until the next verb — "which
        command belongs to what" answered by a join on vid."""
        tag = f"{type(self).__name__}.{verb}"
        if anchor is not None:
            tag += f"({anchor})"
        vid = self.core.wire_context(tag)
        self.core.fusion_journal(
            "verb", verb=verb, recipe=type(self).__name__,
            anchor=None if anchor is None else str(anchor), vid=vid)

    # ── fold cache key (core/fold.json — see core's block comment) ───

    def _tool_world_xyz(self, tool_pose):
        """Where the tool point ``tool_pose`` (flange frame) is in the
        world RIGHT NOW — the robot's live pose, no held frontier."""
        self.core.update_pose()
        flange = self.core.robot_flange.pose("output")
        return [float(v) for v in dorna_pose.transform_pose(
            [float(v) for v in tool_pose], from_frame=flange,
            to_frame=[0, 0, 0, 0, 0, 0])[:3]]

    def _hop_judge(self, tool_pose, blend, padding):
        """``path -> seconds``: what a planned hop would cost on the
        wire, through the same pipeline that will send it — the corner
        blend, then the split rule's certified time. core.motion_plan
        judges the planner's path against its monotone re-profile with
        this, so the faster of the two is stored and the rule can never
        make a hop slower."""
        vel, accel, jerk = self.scaled_vaj(self.jmove_vaj)
        caps = self.scaled_caps()
        tp = [float(v) for v in (tool_pose or [0, 0, 0, 0, 0, 0])]

        def judge(path):
            pts = [[float(v) for v in q] for q in path]
            if blend and blend > 0:
                bl = self.core.blend_points(pts, blend, tool_pose=tp, from_idx=1, padding=padding)
                if bl is not None:
                    pts = bl
            pieces = self.core.smove_certify_split(
                pts, vel, accel, jerk, joint_caps=caps,
                throttle=self.split_throttle, min_gain=self.split_min_gain,
                max_cuts=self.split_max_cuts, stop_s=self.split_stop_s,
                owner=type(self).__name__, journal=False)
            return sum(float(i["t"]) for _, _, i in pieces if i) + self.split_stop_s * (len(pieces) - 1)
        return judge

    def _hop_mm(self, target_solid, target_anchor, path, tool_dict):
        """Straight-line distance (mm) of the hop ``fuse_min_travel``
        judges: ANCHOR TO ANCHOR — the previous verb's target anchor
        (recorded in the held tail as ``target_xyz`` when it was
        deposited) to this verb's target anchor, no grip offsets, no
        lift heights, no gaps: two neighbouring rack slots 40 mm apart
        read 40. With nothing held, or a tail that knows no target (a
        planned hop), the tool's position at deposit or its live
        position stands in for the previous anchor. None when either
        end cannot be read (the hop is then treated as long)."""
        try:
            self.core.update_pose()
            end = target_solid.pose(anchor=target_anchor)[:3]
            tail = self.core._motion_tail
            if tail is not None and tail.get("target_xyz") is not None:
                start = tail["target_xyz"]
            elif tail is not None and tail.get("start_xyz") is not None:
                start = tail["start_xyz"]
            elif tool_dict and tool_dict.get("solid") and tool_dict.get("anchor"):
                start = tool_dict["solid"].pose(anchor=tool_dict["anchor"],
                                                offset=tool_dict["offset"])[:3]
            else:
                start = self.core.robot_flange.pose("output")[:3]
            return math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(start, end)))
        except Exception:
            return None

    @staticmethod
    def _fold_plan_sig(kwargs):
        """Deterministic signature of motion_plan kwargs: sorted items,
        floats rounded — so {"padding": 120.0} equals {"padding": 120}."""
        def _r(v):
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)):
                return round(float(v), 3)
            if isinstance(v, (list, tuple)):
                return [_r(x) for x in v]
            return str(v) if v is not None else None
        return sorted([str(k), _r(v)] for k, v in kwargs.items())

    def _fold_measured(self, tool_pose, j5_override):
        """The fold request's MEASURED inputs (core.FOLD_MEASURED): the
        tool's flange pose (a held item's grasp) and the j5 pin ("keep"
        is the live wrist). Never part of the key — matched within
        tolerance in the rows."""
        return {"tool_pose": [float(v) for v in tool_pose],
                "pin": None if j5_override is None else float(j5_override)}

    def _fold_cache_key(self, path, target_solid, target_anchor, tool_dict,
                        j5_override, plan_on, planned, motion_plan_kwargs, blend):
        """Exact identity of a fold REQUEST, as a JSON string — every
        input the pipeline's output depends on except the two that
        carry measurement noise, matched within a tolerance by
        fold_cache_get instead: the live start pose and the tool's
        flange pose (a held item sits 0.05-0.15 mm differently in the
        gripper every grab; keyed to the micron, a third of a bench's
        fold rows were unrepeatable — apc, 2026-09-23). Every float is
        rounded AND normalised: ``-0.0`` and ``0.0`` are one number to
        Python and two strings to JSON, and that alone split 1368 keys
        of the same bench.

          * the target (owning component, the anchor's world pose, the
            anchor name) and the requested offsets,
          * the tool (owning component, anchor, offset),
          * the j5 pin, planner mode + primitive + kwargs, blend radius,
          * the planner's joint-weight metric,
          * the IK context (approach side, base distance, rail sweep,
            canonical-j5 ref joints — the solve's branch selectors),
          * the calibration state (name, abc flag, content hash — the
            key is pre-IK, so recalibration must retire rows here; the
            ik/path caches key on post-calibration values instead).

        The held tail's seam identity is NOT part of this base key —
        the caller appends it (or "") when composing the stored key,
        because spliced points embed their tail and a row is only
        valid for the exact seam it was built on.

        None → this fold is uncacheable (unserializable input) and
        runs the classic pipeline."""
        def _r(v, n=3):
            return round(float(v), n) + 0.0      # + 0.0: -0.0 -> 0.0
        try:
            calib_sig = ""
            if self.calibration:
                cal = self.core.calibration
                calib_sig = hashlib.sha1(json.dumps(
                    [cal.calibration_data, cal.calibration_delta],
                    sort_keys=True, separators=(",", ":"),
                ).encode()).hexdigest()[:16]
            tool_solid = tool_dict.get("solid")
            ref = self.core._unheld([float(v) for v in self.ref_joints])   # j7 held: not keyed
            if self.core.j5_infinite and len(ref) > 5:
                ref[5] = self.core._wrap180(ref[5])
            return json.dumps([
                # Solid .name is None on assembly solids — the owning
                # COMPONENT is the identity, and the anchor's live
                # world pose pins the geometry (twin components share
                # everything else; runtime scene mutation can move a
                # target without touching the scene stamp).
                str(getattr(target_solid, "component", "") or ""),
                [_r(v) for v in target_solid.pose(anchor=target_anchor)],
                str(target_anchor),
                [[_r(v) for v in off] for off in path],
                str(getattr(tool_solid, "component", "") or "") if tool_solid else "",
                str(tool_dict.get("anchor") or ""),
                [_r(v) for v in (tool_dict.get("offset") or [0, 0, 0, 0, 0, 0])],
                # Pinned or not — the pin's VALUE is a measured input
                # (_fold_measured), never keyed.
                j5_override is not None,
                bool(plan_on), str(planned),
                _r(blend),
                self._fold_plan_sig(motion_plan_kwargs),
                [_r(v) for v in self.core.JOINT_WEIGHTS],
                bool(self.left_approach), _r(self.base_distance),
                _r(self.rail_step), int(self.rail_span),
                [_r(v, 1) for v in ref],
                str(self.calibration_name), bool(self.calibrate_abc),
                calib_sig,
            ], separators=(",", ":"))
        except Exception:
            return None

    def _tool_lock_j5(self):
        """The mounted tool's declared ``lock_j5`` (degrees), or None.

        A tool whose hardware needs the wrist roll pinned during
        vertical entry/exit — the needle gripper's stripper-weight rods
        clash with j4 / the robot body unless j5 stays at 0 — declares
        ``lock_j5`` in its scene entry. ``immerse`` / ``retract`` read
        it here and pin every joint target they execute. Explicit
        ``approach_j5`` / ``exit_j5`` kwargs at the call site win.
        """
        try:
            tool = self.core.current_tool()
        except Exception:
            return None
        v = getattr(tool, "lock_j5", None)
        try:
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    def _padding(self, padding, default=80):
        """Resolve an approach padding: per-call > recipe (recipes.j2
        kwargs) > the calling method's own default. 80 mm (was 50):
        longer approach/exit legs allow bigger corner fillets
        (radius caps at 0.4x the shorter leg), so the smove certifier
        clears the station-entry bends at higher speed."""
        if padding is not None:
            return padding
        if self.padding is not None:
            return self.padding
        return default

    def _exit_clearance(self, exit, padding):
        """Resolve the ``exit`` knob for pick/place settings:

            True       exit leg at the shared ``padding`` clearance
            False      no exit leg
            number>0   exit leg at THAT clearance (mm) — the approach
                       keeps ``padding``, so a careful high approach can
                       pair with a short pull-off (e.g. ``exit=10``)

        Returns the clearance in mm, or ``None`` for "no exit leg".
        ``exit=0`` is rejected: ``0`` conventionally means "off" in this
        codebase (``save_img`` etc.), so a zero-clearance exit must be
        impossible to author by accident. The bool check comes first —
        ``bool`` is a subclass of ``int``."""
        if isinstance(exit, bool):
            return padding if exit else None
        clearance = float(exit)
        if clearance <= 0:
            raise RecipeError(
                f"exit={exit!r} is ambiguous — pass exit=False to skip the "
                f"exit leg, or a positive clearance in mm")
        return clearance

    @staticmethod
    def _vaj_scale(speed_factor):
        """``[kv, ka, kj]`` from a ``speed_factor``: a number ``s`` is
        the physical time-scale ``[s, s², s³]``; a 3-vector is the
        three multipliers as written. Anything else is a RecipeError —
        a speed is never guessed."""
        try:
            if isinstance(speed_factor, (list, tuple)):
                if len(speed_factor) != 3:
                    raise RecipeError(f"speed_factor: a vector must be [vel, accel, jerk] "
                                      f"multipliers, got {speed_factor!r}")
                k = [float(v) for v in speed_factor]
            else:
                s = float(speed_factor)
                k = [s, s * s, s * s * s]
        except (TypeError, ValueError):
            raise RecipeError(f"speed_factor: a number or [vel, accel, jerk] multipliers, "
                              f"got {speed_factor!r}")
        if any(v <= 0 for v in k):
            raise RecipeError(f"speed_factor: multipliers must be positive, got {speed_factor!r}")
        return k

    def scaled_vaj(self, vaj):
        """Apply ``speed_factor``: with a number it is a true time-scale
        — vel×s, accel×s², jerk×s³; with a 3-vector ``[kv, ka, kj]``
        each term is multiplied as written (``vaj_scale``).

        Playing the identical path in 1/s of the time requires exactly
        the cubic law — q(s·t) differentiates to s·v, s²·a, s³·j.
        Scaling all three by s (the old behaviour) under-scales
        acceleration, so on short accel-limited legs (v = √(a·leg)) the
        felt speedup was only √s: sf 1→1.5 measured 1.22×, which
        operators correctly read as "nothing changed". The vector form
        exists for the operator who wants exactly that freedom — say a
        gentler jerk with the same cruise — and takes it explicitly.
        The chain certifier remains authoritative — it clamps to what
        the firmware model can actually execute and reports requested
        vs achieved on every [traj] line.
        """
        kv, ka, kj = self.vaj_scale
        return [vaj[0] * kv, vaj[1] * ka, vaj[2] * kj]

    def scaled_caps(self):
        """``max_vaj_joint`` under the speed factor — the per-joint caps
        the certifier holds a chain to, scaled like every profile."""
        kv, ka, kj = self.vaj_scale
        return [[r[0] * kv, r[1] * ka, r[2] * kj] for r in self.max_vaj_joint]

    def scaled_tmove_limits(self):
        """``(tmove_vaj_joint, tmove_vaj_tcp)`` under the speed factor —
        both sets, scaled like every profile."""
        kv, ka, kj = self.vaj_scale
        return ([[r[0] * kv, r[1] * ka, r[2] * kj] for r in self.tmove_vaj_joint],
                [self.tmove_vaj_tcp[0] * kv, self.tmove_vaj_tcp[1] * ka, self.tmove_vaj_tcp[2] * kj])

    PLANNED_MOTIONS = ("smove", "tmove", "cjmove", "clmove", "jmove", "lmove")
    UNPLANNED_MOTIONS = ("jmove", "lmove", "cjmove", "clmove")

    @staticmethod
    def _motion_plan_mode(flag):
        """Normalize a ``has_motion_plan`` value to
        ``(plan, unplanned, planned)``.

        One grammar owns both decisions — whether to plan, and which
        primitive executes. Planned side (travel through the planner's
        waypoints):

            True / [True,"smove"] → spline through the fold (bare
                                    knots + validated fillets)
            [True, "tmove"]       → ONE pre-timed trajectory through
                                    the fold: bare knots, every sharp
                                    corner one degree-5 curve, timed
                                    inside tmove_vaj_joint AND
                                    tmove_vaj_tcp (core.tmove_plan;
                                    controller firmware 311 or newer)
            [True, "cjmove"]      → cont-jmove chain: BARE knots, one
                                    continuous motion, firmware corner
                                    blends (midpoints never touched)
            [True, "clmove"]      → cont-lmove chain: bare knots,
                                    straight TCP lines between them
            [True, "jmove"]       → DISCRETE: one jmove per knot,
                                    full stop at every waypoint
            [True, "lmove"]       → discrete: one lmove per knot

        Unplanned side (no planning, no midpoints — one direct hop):

            False / [False,"jmove"] → direct jmove
            [False, "lmove"]        → direct lmove
            [False, "cjmove"]       → ≡ [False, "jmove"]: a chain of
                                      ONE target is a discrete move by
                                      construction (the last chain
                                      section always runs cont=0)
            [False, "clmove"]       → ≡ [False, "lmove"]
        """
        if isinstance(flag, (list, tuple)):
            plan = bool(flag[0]) if len(flag) else False
            motion = flag[1] if len(flag) > 1 else None
            if plan:
                planned = motion if motion is not None else "smove"
                if planned not in Recipe.PLANNED_MOTIONS:
                    raise RecipeError(
                        f"has_motion_plan planned motion must be one of {Recipe.PLANNED_MOTIONS}, got {planned!r}"
                    )
                return True, "jmove", planned
            unplanned = motion if motion is not None else "jmove"
            if unplanned not in Recipe.UNPLANNED_MOTIONS:
                raise RecipeError(
                    f"has_motion_plan motion must be one of {Recipe.UNPLANNED_MOTIONS}, got {unplanned!r}"
                )
            # single-target chain ≡ discrete move — normalize
            unplanned = {"cjmove": "jmove", "clmove": "lmove"}.get(unplanned, unplanned)
            return False, unplanned, "smove"
        return bool(flag), "jmove", "smove"

    def _execute_motion_planned(self, rt, J, vaj_map, use_planning=False, motion_plan_kwargs={}, tool_dict=None, j5_override=None):
        """Execute a single motion — with optional motion planning for collision avoidance.

        ``use_planning`` accepts the full ``has_motion_plan`` grammar —
        see :meth:`_motion_plan_mode`. When planning is off, the hop
        runs as the named motion type (default jmove; lmove uses
        ``tool_dict`` for the tool pose when provided).

        Forgiving constraints: when ``motion_plan_kwargs`` carries
        planner constraints (gravity_vec, …) and the constrained
        problem has no solution, the hop is re-planned WITHOUT them —
        the default planner, still fully collision-checked — and the
        concession is announced via ``rt.step`` (never silent). Only an
        unconstrained failure raises: that is a genuine reachability /
        collision problem, not a constraint one.
        """
        use_planning, unplanned, planned = self._motion_plan_mode(use_planning)
        # Deferred-tail merge (motion-guide §12): a planned chain hop
        # (park, direct planned moves) fuses a held tail exactly like
        # the fold does — the tail rides in front of the planner's
        # waypoints as one chain. Anything unfusable flushes first.
        # fuse_in=False: this station refuses inbound tails — flush
        # (disarming the pending record too) BEFORE the note below
        # would make this hop the seam's recorded partner.
        if not self.fuse_in:
            self.core.tail_flush(reason=f"{type(self).__name__} fuse_in=False")
        # Replay fusion: a planned hop is a merge-capable site — record
        # the armed seam's partner BEFORE the settle below (its target
        # J is already solved by the caller).
        if (self.core._book_pending is not None and use_planning
                and planned in ("smove", "tmove", "cjmove", "clmove")):
            self.core.book_note(planned, [float(v) for v in J])

        fuse_tail = None
        merged = None                           # the tail this hop carries (its recovery needs it)
        if use_planning and planned in ("smove", "tmove", "cjmove", "clmove"):
            fuse_tail = self.core.tail_peek()   # peek + claim — frontier stays armed
        if fuse_tail is None:
            self.core.tail_flush(reason="direct hop can't fuse", disarm=False)
        if use_planning:
            _tp = [0, 0, 0, 0, 0, 0]
            if tool_dict and tool_dict.get("solid") and tool_dict.get("anchor"):
                _tp = tool_dict["solid"].pose(anchor=tool_dict["anchor"], in_frame=self.core.robot_flange,
                                              offset=tool_dict["offset"])
            points = self.core.motion_plan(
                joint=J, judge=self._hop_judge(_tp, self.blend, motion_plan_kwargs.get("padding", 10)),
                **motion_plan_kwargs)
            if not points and motion_plan_kwargs:
                rt.step("motion constraints unsatisfiable for this hop — replanning unconstrained")
                points = self.core.motion_plan(joint=J)
            if not points:
                raise NoPathError("no proper path was found")
            # j5_override pins the goal already (it came through
            # _solve_ik); the planner's intermediate waypoints are
            # pinned here so a locked wrist stays locked for the whole
            # hop, not just at its end.
            points = self._pin_j5([list(p) for p in points], j5_override)
            # Replay fusion: verify a held tail against its record
            # before splicing (recording happened before the peek).
            if (fuse_tail is not None
                    and not self.core.book_check(fuse_tail, planned, points[-1])):
                print(f"[fusion] book mismatch: {fuse_tail.get('owner')} "
                      f"tail flushes classic")
                self.core.book_learn(fuse_tail.get("book_key"),
                                     planned, points[-1])
                self.core.tail_flush(reason="book mismatch")
                fuse_tail = None
            if fuse_tail is not None:
                points = self._fuse_tail_points(fuse_tail, points, planned)
                merged = self.core.tail_consume()
                print(f"[fusion] merge: {fuse_tail.get('owner')} + "
                      f"{type(self).__name__} planned hop -> one {planned} chain")
                self.core.fusion_journal("merge", owner=fuse_tail.get("owner"),
                                         consumer=f"{type(self).__name__} planned hop",
                                         primitive=planned)
            merged_io = None
            if fuse_tail is not None and fuse_tail.get("io_start"):
                merged_io = (fuse_tail["io_start"], fuse_tail["io_join"],
                             fuse_tail.get("io_sync"))
            arm_key = None
            if (self.fuse and planned in ("smove", "tmove", "cjmove", "clmove")
                    and rt._is_workflow_thread()):
                # The hop itself can defer: arrival at a travel target
                # has no settle semantics, so the whole chain rides
                # into the next fold. Held ONLY when the book has this
                # seam (replay fusion); unrecorded seams run classic
                # below and arm the recording afterwards. Operator-
                # thread calls always execute NOW.
                held, arm_key = self._tail_deposit_chain(
                    rt, points, planned, vaj_map,
                    motion_plan_kwargs, io=merged_io, carried=merged)
                if held:
                    return
            self._fly(rt, points, vaj_map["jmove"], planned, io=merged_io, tail=merged,
                      padding=motion_plan_kwargs.get("padding"))
            if arm_key:
                self.core.book_arm(arm_key)
        else:
            td = tool_dict if tool_dict is not None else {"solid": None, "anchor": None, "offset": [0, 0, 0, 0, 0, 0]}
            if (self.fuse and unplanned == "lmove"
                    and rt._is_workflow_thread()):
                # A direct lmove hop (retract's lift, hover phases) is a
                # pure travel endpoint — it defers like the planned hops
                # do, and the next fold or planned hop merges it.
                tp = [0, 0, 0, 0, 0, 0]
                if td.get("solid") and td.get("anchor"):
                    tp = td["solid"].pose(anchor=td["anchor"],
                                          in_frame=self.core.robot_flange,
                                          offset=td["offset"])
                self._tail_deposit_lift(
                    rt, J, self.scaled_vaj(vaj_map["lmove"]),
                    owner=f"{type(self).__name__} direct hop", tool_pose=tp)
                return
            self._fly(rt, [self._cur_joints(), J], vaj_map[unplanned], unplanned, tool_pose=self._tool_pose(td))

    def _move_along_path(self, rt, path, target_solid, target_anchor, tool_dict, j5_override, vaj_map, has_motion_plan=False, first_approach=False, motion_plan_kwargs={}, blend=0.0, err=None):
        """Execute a sequence of IK-solved motions along path offsets.

        has_motion_plan / first_approach: only the first step of an approach
        may use path planning.
        motion_plan_kwargs: extra args passed to core.motion_plan() (padding, gravity_vec, etc.)
        blend: corner-fillet radius (mm) — a motion-SHAPING knob,
        independent of planning. When > 0 and more offsets follow the
        first, the WHOLE approach fuses into one smove: the first hop
        comes from the planner when planning is on, else it is the same
        segment the discrete jmove/lmove would have driven; the rest
        rides as BARE knots (one target per offset, like cjmove — no
        5 mm sampling) and every sharp corner gets a G1 Bezier fillet.
        blend: 0 → classic discrete motions, exactly as before. The
        contact descent is never part of ``path`` here — touch() keeps
        it as its own slow lmove.
        err: the err limits of the group's lmove / jmove sends (touch
        decides which groups are checked); None → unchecked.
        """
        plan_on, unplanned, planned = self._motion_plan_mode(
            has_motion_plan if has_motion_plan is not None else False)
        plan_on = plan_on and first_approach

        # Deferred-tail barrier / merge (docs/motion-guide.md §12):
        # only the fold can absorb a held tail — PEEK here (the
        # frontier must stay armed for the IK/planning below) and
        # consume at the successful splice; every other path executes
        # the tail to its normal stop before moving.
        fuse_tail = None
        merged = None          # the tail this travel carries (its recovery needs it)
        refuse = None
        if first_approach:
            if not self.fuse_in:
                refuse = f"{type(self).__name__} fuse_in=False"
            elif self.fuse_min_travel > 0 and planned == "smove":
                hop = self._hop_mm(target_solid, target_anchor, path, tool_dict)
                if hop is not None and hop < self.fuse_min_travel:
                    refuse = (f"{type(self).__name__} hop {hop:.0f} mm < "
                              f"fuse_min_travel {self.fuse_min_travel:g}")
                    self.core.fusion_journal("short-hop", owner=type(self).__name__,
                                             mm=round(hop), min=self.fuse_min_travel)
        if refuse:
            # This station refuses inbound tails (fuse_in=False), or
            # the hop is shorter than fuse_min_travel (see DEFAULTS):
            # the previous exit runs to its stop and its pending
            # recording is cancelled, so the peek below finds nothing
            # to merge and the fold's book_note has nothing to record.
            self.core.tail_flush(reason=refuse)
            if len(path) > 1:
                # ... and its own TRAVEL is not folded into the approach
                # either: the hop lands on the group's first point and
                # STOPS; the group then runs as ONE chain through its
                # continuous twin (grouping is continuity), exactly like
                # every other multi-point group. Nothing flows into this
                # station's approach — not the previous exit, not its
                # own travel. (A merged tail's deferred IO cannot exist
                # here — the tail was just flushed — so nothing rides.)
                J0 = self._solve_ik(target_solid, target_anchor, path[0], tool_dict, j5_override)
                rt.checkpoint()
                self._execute_motion_planned(rt, J0, vaj_map, use_planning=has_motion_plan,
                                             motion_plan_kwargs=motion_plan_kwargs,
                                             tool_dict=tool_dict, j5_override=j5_override)
                pts = [[float(v) for v in rt.joint()]]
                for offset in path[1:]:
                    pts.append([float(v) for v in self._solve_ik(target_solid, target_anchor, offset, tool_dict, j5_override)])
                rt.checkpoint()
                tp = None
                if tool_dict and tool_dict.get("solid") and tool_dict.get("anchor"):
                    tp = tool_dict["solid"].pose(anchor=tool_dict["anchor"],
                                                 in_frame=self.core.robot_flange,
                                                 offset=tool_dict["offset"])
                chain = "cjmove" if self.motion_type == "jmove" else "clmove"
                self._run_path_motion(rt, pts, vaj_map[self.motion_type], chain, tool_pose=tp,
                                      padding=motion_plan_kwargs.get("padding", 10))
                return
        if (first_approach and len(path) > 1 and blend and blend > 0
                and planned in ("smove", "tmove", "cjmove", "clmove")):
            fuse_tail = self.core.tail_peek()      # peek + claim
        elif (first_approach and len(path) == 1 and plan_on
                and planned in ("smove", "tmove", "cjmove", "clmove")):
            # Single-point planned travel (above, hover phases): the
            # classic loop routes it through _execute_motion_planned,
            # which merges the tail itself — keep the frontier armed.
            fuse_tail = self.core.tail_peek()
        if fuse_tail is None:
            self.core.tail_flush(reason="next motion is not a fusable travel fold",
                                 disarm=False)

        if not first_approach and len(path) > 1:
            # Grouping IS continuity: a multi-point non-travel group
            # (contact class, exits) always runs as ONE chain, via the
            # continuous twin of the motion type — lmove → clmove
            # (TCP-straight sections), jmove → cjmove (joint-straight).
            # Single points stay discrete via the motion type; the
            # grammar's planned primitive governs the travel alone.
            pts = [[float(v) for v in rt.joint()]]
            for offset in path:
                J = self._solve_ik(target_solid, target_anchor, offset, tool_dict, j5_override)
                pts.append([float(v) for v in J])
            rt.checkpoint()
            tp = None
            if tool_dict and tool_dict.get("solid") and tool_dict.get("anchor"):
                tp = tool_dict["solid"].pose(anchor=tool_dict["anchor"],
                                             in_frame=self.core.robot_flange,
                                             offset=tool_dict["offset"])
            chain = "cjmove" if self.motion_type == "jmove" else "clmove"
            self._run_path_motion(rt, pts, vaj_map[self.motion_type], chain, tool_pose=tp,
                                  padding=motion_plan_kwargs.get("padding", 10), err=err)
            return

        if first_approach and len(path) > 1 and blend and blend > 0:
            tool_pose = [0, 0, 0, 0, 0, 0]
            if tool_dict["solid"] and tool_dict["anchor"]:
                tool_pose = tool_dict["solid"].pose(
                    anchor=tool_dict["anchor"],
                    in_frame=self.core.robot_flange,
                    offset=tool_dict["offset"],
                )

            # ── fold cache (core/fold.json — see core's block comment):
            # the finished product of everything below — solves, plan,
            # pin, splice, blend — is deterministic per request + start,
            # so a repeat verb hands its points straight to certify.
            # The stored key = [base request, held seam identity or ""]:
            # spliced rows embed their tail, so they only ever serve
            # the exact seam they were built on.
            _fold_base = self._fold_cache_key(
                path, target_solid, target_anchor, tool_dict,
                j5_override, plan_on, planned, motion_plan_kwargs, blend)
            if fuse_tail is not None and not fuse_tail.get("book_key"):
                _fold_base = None   # unkeyable seam — classic, uncached
            _meas = self._fold_measured(tool_pose, j5_override)
            points = None
            cached = False
            pending_io = None
            _rec = None
            _learned = None   # a held seam that met a new partner (book_learn)
            # The unblended fold, set only when this fold is computed
            # fresh: a cache hit hands back the blended product, and a
            # seam recorded on one is NOT pre-warmed — its first fused
            # pass merges live (raw fold + tail, blended once) and is
            # cached from then on. One fresh fold beats a kinked row.
            _points_raw = None
            _t_ik0 = _t_plan = _t_sample = _t_blend = 0.0
            if _fold_base is not None:
                if fuse_tail is not None:
                    # The row's first point is the tail's deposit pose —
                    # where the robot physically stands right now.
                    _start = [float(v) for v in fuse_tail["points"][0]]
                    _tk = str(fuse_tail["book_key"])
                else:
                    _start = [float(v) for v in self._cur_joints()]
                    _tk = ""
                hit = self.core.fold_cache_get(
                    json.dumps([_fold_base, _tk]), _start, _meas)
                if hit is not None:
                    # Still the merge-capable site: note + verify from
                    # the row's final target (row invariant: p[-1] IS
                    # the fold's solved final target) — no early solve,
                    # no ik-cache pollution.
                    _rec = self.core.book_note(planned, hit[-1])
                    if fuse_tail is not None:
                        if self.core.book_check(fuse_tail, planned, hit[-1]):
                            merged = self.core.tail_consume()
                            print(f"[fusion] merge: {fuse_tail.get('owner')} + "
                                  f"{type(self).__name__} travel -> one {planned} chain")
                            self.core.fusion_journal(
                                "merge", owner=fuse_tail.get("owner"),
                                consumer=type(self).__name__,
                                primitive=planned, cached=True)
                            if fuse_tail.get("io_start"):
                                pending_io = (fuse_tail["io_start"],
                                              fuse_tail["io_join"])
                            fuse_tail = None
                        else:
                            # Mismatch: this row embeds the held tail —
                            # flush classic (drops the record), learn the
                            # new partner, and retry the tail-free row
                            # from the flushed stop.
                            print(f"[fusion] book mismatch: "
                                  f"{fuse_tail.get('owner')} tail flushes classic")
                            self.core.book_learn(fuse_tail.get("book_key"),
                                                 planned, hit[-1])
                            _learned = (fuse_tail.get("book_key"),
                                        [list(q) for q in fuse_tail["points"]])
                            self.core.tail_flush(reason="book mismatch")
                            fuse_tail = None
                            hit = self.core.fold_cache_get(
                                json.dumps([_fold_base, ""]),
                                [float(v) for v in self._cur_joints()], _meas)
                if hit is not None:
                    rt.checkpoint()
                    points = hit
                    cached = True

            if points is None:
                _t_ik0 = _time.perf_counter()
                J0 = self._solve_ik(target_solid, target_anchor, path[0], tool_dict, j5_override)
                _t_ik0 = _time.perf_counter() - _t_ik0
                rt.checkpoint()

                # First hop → smove waypoints, planned or not.
                _t0 = _time.perf_counter()
                if plan_on:
                    points = self.core.motion_plan(
                        joint=J0, judge=self._hop_judge(tool_pose, blend, motion_plan_kwargs.get("padding", 10)),
                        **motion_plan_kwargs)
                    if not points and motion_plan_kwargs:
                        rt.step("motion constraints unsatisfiable for this hop — replanning unconstrained")
                        points = self.core.motion_plan(joint=J0)
                    if not points:
                        raise NoPathError("no proper path was found")
                    points = [list(p) for p in points]
                    _t_plan = _time.perf_counter() - _t0
                else:
                    # Unplanned first hop: bare knots either way — the
                    # lmove/jmove distinction only matters for discrete
                    # execution, not for knots feeding a fold.
                    cur = [float(v) for v in self._cur_joints()]
                    points = [cur, [float(v) for v in J0]]

                _t1 = _time.perf_counter()
                for offset in path[1:]:
                    J = self._solve_ik(target_solid, target_anchor, offset, tool_dict, j5_override)
                    # BARE knots for EVERY primitive — one target per
                    # approach offset, no 5 mm sampling (user decision:
                    # smove acts like cjmove/clmove, only the motion
                    # type differs — approach legs run NEAR their
                    # line, corners still get validated fillets).
                    points.append([float(v) for v in J])
                _t_sample = _time.perf_counter() - _t1
                # Pin BEFORE blending so the fillets are generated (and
                # validated) on the wrist-locked path, not corrected
                # after the fact. The pin covers only THIS verb's part
                # — a spliced tail is already exit-pinned.
                points = self._pin_j5(points, j5_override)
                # Replay fusion: this fold is a merge-capable site.
                # Record the armed seam's partner from the fold's OWN
                # solved points — never a separate early solve: solves
                # must happen at their classic moments (an early solve
                # of path[-1] before motion_plan minted a different
                # branch into the ik cache — bench-caught). The
                # pending survives the pre-peek settle because those
                # flushes pass disarm=False. Then verify a held tail
                # against its record; a mismatch flushes classic and
                # drops the record (tail_flush does both).
                _rec = self.core.book_note(planned, points[-1])
                if (fuse_tail is not None
                        and not self.core.book_check(fuse_tail, planned,
                                                     points[-1])):
                    print(f"[fusion] book mismatch: {fuse_tail.get('owner')} "
                          f"tail flushes classic")
                    self.core.book_learn(fuse_tail.get("book_key"),
                                         planned, points[-1])
                    _learned = (fuse_tail.get("book_key"),
                                [list(q) for q in fuse_tail["points"]])
                    self.core.tail_flush(reason="book mismatch")
                    fuse_tail = None
                _spliced = ""
                if fuse_tail is not None:
                    # THE SPLICE: held tail + travel + first group, one
                    # chain. Consume only now — every earlier failure
                    # path leaves the tail held for a clean flush.
                    _spliced = str(fuse_tail.get("book_key") or "")
                    points = self._fuse_tail_points(fuse_tail, points, planned)
                    merged = self.core.tail_consume()
                    print(f"[fusion] merge: {fuse_tail.get('owner')} + "
                          f"{type(self).__name__} travel -> one {planned} chain")
                    self.core.fusion_journal("merge", owner=fuse_tail.get("owner"),
                                             consumer=type(self).__name__,
                                             primitive=planned,
                                             plan_ms=round(_t_plan * 1000),
                                             sample_ms=round(_t_sample * 1000))
                    if fuse_tail.get("io_start"):
                        pending_io = (fuse_tail["io_start"], fuse_tail["io_join"])
                    fuse_tail = None
                # The UNBLENDED fold, for the pre-warm: the chain run 2
                # splices is blended ONCE, tail and fold together, as a
                # live merge blends — a second pass over already-filleted
                # geometry leaves slivers and kinks (sim: 38-65 deg in
                # joint space where the classic chain had 3).
                _points_raw = [list(q) for q in points]
                # (tmove keeps its knots BARE here: core.tmove_plan owns
                # its corner rule — one degree-5 curve per sharp corner,
                # same radius, same collision gate — when the path is
                # sent; _run_path_motion below hands it ``blend``.)
                if planned == "smove":
                    # Corner blending: G1 Bezier fillets on EVERY sharp
                    # corner of the fused path — travel and approach
                    # alike, detected by geometry. Each fillet is
                    # validated once at creation against the slimmed
                    # envelope: an arc may not introduce a collision the
                    # sharp corner didn't have (see core.blend_points).
                    _t2 = _time.perf_counter()
                    blended = self.core.blend_points(
                        points, blend, tool_pose=tool_pose, from_idx=1,
                        padding=motion_plan_kwargs.get("padding", 10))
                    _t_blend = _time.perf_counter() - _t2
                    if blended is not None:
                        points = blended
                if _fold_base is not None:
                    self.core.fold_cache_put(
                        json.dumps([_fold_base, _spliced]), points, _meas)

            if cached:
                print(f"[fold] cache hit ({len(points)} pts)")
                self.core.fusion_journal(
                    "fold", consumer=type(self).__name__,
                    cached=True, pts=len(points))
            else:
                print(f"[fold] ik0 {_t_ik0*1000:.0f} ms, plan {_t_plan*1000:.0f} ms, "
                      f"sample {_t_sample*1000:.0f} ms, blend {_t_blend*1000:.0f} ms "
                      f"({len(points)} pts)")
                self.core.fusion_journal(
                    "fold", consumer=type(self).__name__,
                    ik0_ms=round(_t_ik0 * 1000),
                    plan_ms=round(_t_plan * 1000),
                    sample_ms=round(_t_sample * 1000),
                    blend_ms=round(_t_blend * 1000), pts=len(points))
            self._fly(rt, points, vaj_map["jmove"], planned, tool_pose=tool_pose, io=pending_io,
                      tail=merged, covers=len(path), blend=blend,
                      padding=motion_plan_kwargs.get("padding", 10))
            # Pre-warm what the NEXT run will splice: a seam recorded
            # now (book_note) and a held seam that just learned this
            # partner (book_learn) alike — without the second, every
            # multi-partner seam (one decap lift, 28 cap slots) folded
            # fresh on its first fused run (bench, 2026-09-23).
            if fuse_tail is None and _fold_base is not None and _points_raw is not None:
                for rec in (_rec, _learned):
                    if rec is not None:
                        self._prewarm_fused(rec, _fold_base, _points_raw, planned, vaj_map,
                                            _meas, blend, motion_plan_kwargs.get("padding", 10))
            return
            # Unplanned first-hop sampling failed — nothing executed
            # yet; fall through to the fully classic sequence.

        # Classic sequence: only the planned first hop can merge a held
        # tail (_execute_motion_planned settles it either way); every
        # other step flushes before moving.
        for i, offset in enumerate(path):
            J = self._solve_ik(target_solid, target_anchor, offset, tool_dict, j5_override)
            rt.checkpoint()
            if i == 0 and first_approach:
                self._execute_motion_planned(rt, J, vaj_map, use_planning=has_motion_plan, motion_plan_kwargs=motion_plan_kwargs, tool_dict=tool_dict, j5_override=j5_override)
            else:
                self.core.tail_flush(reason="classic sequence")
                self._do_motion(rt, J, tool_dict, vaj_map, err=err)

    def _tool_pose(self, tool_dict):
        """The tool's pose in the flange frame for ``tool_dict``
        ({"solid", "anchor", "offset"}); the flange itself when unset."""
        if tool_dict and tool_dict.get("solid") and tool_dict.get("anchor"):
            return tool_dict["solid"].pose(anchor=tool_dict["anchor"],
                                           in_frame=self.core.robot_flange,
                                           offset=tool_dict["offset"])
        return [0, 0, 0, 0, 0, 0]

    # ── After a robot fault (workspace.recovery) ─────────────────────
    # The recipe describes the motion that stopped (recovery.Stop) and
    # acts on the answer; what happens in between is the action's
    # FaultRecovery. Every robot motion of the recipe layer is sent
    # through one of four: touch's groups, _fly (a travel), _run_exit (an
    # exit group), _move (a single move).

    def _drive_point(self, J, motion, tool_pose=None, err=None):
        """One recovery move to ``J`` (back_out_vaj); raises RobotFault."""
        rt = self.rt
        vel, accel, jerk = self.scaled_vaj(self.back_out_vaj[motion])
        prm = {"joint": [float(v) for v in J], "vel": vel, "accel": accel, "jerk": jerk}
        if motion == "lmove":
            prm["tool_pose"] = [float(v) for v in (tool_pose or [0, 0, 0, 0, 0, 0])]
        if err:
            prm["err"] = err
        with rt.raising():
            getattr(rt, motion)(**prm)

    def _plan_to(self, J, motion_plan_kwargs={}):
        """A planned, collision-checked way to ``J`` from where the robot
        stands, one jmove per waypoint (the straight joint lines the
        planner checked). Raises recovery.NoPath / RobotFault."""
        points = self.core.motion_plan(joint=list(J), **motion_plan_kwargs)
        if not points and motion_plan_kwargs:
            points = self.core.motion_plan(joint=list(J))
        if not points:
            raise recovery.NoPath()
        for q in points[1:]:
            self._drive_point(q, "jmove")

    def _straight_up(self):
        """The joints one padding straight above where the robot stands,
        along the tool, the wrist kept — the way out of a twist once the
        cap is let go (Stop.go_out)."""
        tool = self.core.current_tool()
        body = tool.assembly[next(iter(tool.assembly))]
        with self.core.tree_at_reference():
            J, C = self.core.IK(
                target_solid=body, target_anchor="tcp", target_offset=[0, 0, -self._padding(None), 0, 0, 0],
                tool_solid=body, tool_anchor="tcp", tool_offset=[0, 0, 0, 0, 0, 0],
                base_distance=self.base_distance, rail_step=self.rail_step, rail_span=self.rail_span,
                ref_joints=self.ref_joints, left_approach=self.left_approach)
        if C != 2:
            raise RecipeError("could not find valid joints straight above the station")
        J[5] = float(self._cur_joints()[5])
        return [float(v) for v in J]

    def _stop(self, fault, kind, *, motion="lmove", tool_pose=None, err=None, motion_plan_kwargs={}, **k):
        """The interrupted motion for the action's recovery."""
        return recovery.Stop(self, fault, kind,
                             drive=lambda J: self._drive_point(J, motion, tool_pose, err),
                             plan_to=lambda J: self._plan_to(J, motion_plan_kwargs), **k)

    @staticmethod
    def _seg_at(H, W, lo=1, hi=None):
        """k: the segment W[k-1] -> W[k] nearest the joints ``H``, k in
        [lo, hi)."""
        hi = len(W) if hi is None else hi
        return min(range(lo, hi), key=lambda k: _seg_dist(H, W[k - 1], W[k]))

    def _move(self, rt, verb, J, kind, vaj, tool_pose=None, err=None, **prm):
        """One single robot move (``verb``: lmove / jmove / cmove) to the
        absolute target ``J``, recovered on this line. ``kind``: dive /
        lift / turn / twist (workspace.recovery). Resume sends the same
        move again — the target is absolute, so it finishes it; a cmove
        (``J`` = [middle, end]) goes back to its start and draws the
        circle again."""
        start = [float(v) for v in self._cur_joints()]
        prm.update(joint=[list(q) for q in J] if verb == "cmove" else [float(v) for v in J],
                   vel=vaj[0], accel=vaj[1], jerk=vaj[2])
        if verb != "jmove":
            prm["tool_pose"] = [float(v) for v in (tool_pose or [0, 0, 0, 0, 0, 0])]
        if err:
            prm["err"] = err
        while True:
            rt.checkpoint()
            try:
                with rt.raising():
                    getattr(rt, verb)(**prm)
                return
            except RobotFault as fault:
                way = {"dive": dict(out=[start], free=start, cleared=recovery.AGAIN),
                       "turn": dict(out=[], free=start, cleared=recovery.AGAIN),
                       "twist": dict(out=None)}.get(kind)
                if way is None:        # lift: the way out is the move itself
                    out = [prm["joint"]]
                    way = dict(out=out, on=out, free=prm["joint"], cleared=recovery.DONE)
                motion = "jmove" if verb == "cmove" else verb
                if recovery.recover(self._stop(
                        fault, kind, motion=motion, tool_pose=prm.get("tool_pose"), err=err, **way)) == recovery.DONE:
                    return
                if verb == "cmove":
                    self._move(rt, "jmove", start, "turn", vaj)

    def _run_exit(self, run, W, lo, tool_pose, err=None, hi=None, motion_plan_kwargs={}):
        """Run an exit group (``run``), recovered: ``W()`` = the exit's
        commanded waypoints from where it began, asked for only when a
        fault needs them; the group's own segments are [lo, hi). -> True when it ran, False when the recovery drove the
        robot out through every waypoint left."""
        try:
            with self.rt.raising():
                run()
            return True
        except RobotFault as fault:
            W = W()
            out = W[self._seg_at(recovery.stopped_at(self.rt), W, lo, hi):]
            recovery.recover(self._stop(
                fault, "exit", out=out, on=out, free=W[-1], cleared=recovery.DONE,
                motion=self.motion_type, tool_pose=tool_pose, err=err, motion_plan_kwargs=motion_plan_kwargs))
            return False

    def _waypoints(self, groups, target_solid, target_anchor, tool_dict, j5_override):
        """Every target of ``groups``, solved as the motion solves them."""
        return [[float(v) for v in self._solve_ik(target_solid, target_anchor, o, tool_dict, j5_override)]
                for g in groups for o in g]

    def _run_exit_group(self, rt, exit, gi, start, target_solid, target_anchor, tool_dict, j5_override,
                        vaj_map, has_motion_plan, err, motion_plan_kwargs):
        """touch's exit group ``gi``, recovered (_run_exit)."""
        W = lambda: [start] + self._waypoints(exit, target_solid, target_anchor, tool_dict, j5_override)
        lo = 1 + sum(len(g) for g in exit[:gi])
        return self._run_exit(lambda: self._move_along_path(
            rt, exit[gi], target_solid, target_anchor, tool_dict=tool_dict, j5_override=j5_override,
            vaj_map=vaj_map, has_motion_plan=has_motion_plan, err=err),
            W, lo, self._tool_pose(tool_dict), err=err, hi=lo + len(exit[gi]),
            motion_plan_kwargs=motion_plan_kwargs)

    def _fly(self, rt, points, vaj, primitive, *, tool_pose=None, padding=None, blend=0.0,
             io=None, tail=None, covers=1):
        """Send a TRAVEL (_run_path_motion) with what its recovery needs:
        ``tail`` the held exit it carries, ``io`` that exit's outputs
        (start, join, ...), ``covers`` how many approach points it runs
        through. A fault leaves ``self._flight`` set: _fly_rest finishes
        it, _land closes it."""
        self._flight = {"rt": rt, "points": [list(p) for p in points], "full": [list(p) for p in points],
                        "vaj": vaj, "primitive": primitive, "sent": [], "tail": tail, "covers": covers,
                        "io": (io[1], io[0]()) if io else None,
                        "prm": {"tool_pose": tool_pose, "padding": padding, "blend": blend}}
        self._fly_rest()

    def _fly_rest(self):
        """(What is left of) the travel in ``self._flight``."""
        f = self._flight
        if f["primitive"] != "tmove" and f["sent"]:
            # the waypoints still ahead (a tmove keeps its own curve: core.tmove_rest)
            H = [float(v) for v in self.rt.joint()]
            f["points"] = [H] + f["points"][self._seg_at(H, f["points"]):]
        self._run_path_motion(f["rt"], f["points"], f["vaj"], f["primitive"], sent=f["sent"], **f["prm"])
        self._land()

    def _land(self):
        """The travel is over (flown, or given up for a new one): the
        outputs of the exit it carried are finished exactly once."""
        f, self._flight = self._flight, None
        if f and f["io"]:
            join, h = f["io"]
            join(h)

    def _travel_stop(self, fault, W=None, motion_plan_kwargs={}):
        """The interrupted travel for the recovery -> (stop, back): Clear
        leads out of the station the robot is still in — on through the
        exit this travel carries, or back to the first approach point
        (``back`` True: the robot then stands there). ``W`` = the
        waypoints of the approach group it runs into, W[0] = its start."""
        f = self._flight
        H, X, tail = recovery.stopped_at(self.rt), f["full"], f["tail"]
        k = self._seg_at(H, X)
        near = lambda q: min(range(len(X)), key=lambda i: math.dist(X[i], q))
        if tail is not None and k <= near(tail["points"][-1]):
            P = tail["points"]
            stop = self._stop(fault, "travel", out=P[self._seg_at(H, P):], motion=tail["motion_class"],
                              tool_pose=tail["tool_pose"], motion_plan_kwargs=motion_plan_kwargs)
            # the exit is the motion of the action that held it
            stop.leaf = next(leaf for leaf, end in tail["owners"] if k <= near(end))
            return stop, False
        if W is not None and f["covers"] > 1 and k > near(W[1]):
            return self._stop(fault, "travel", out=W[1:self._seg_at(H, W, 2)][::-1], free=W[1],
                              motion=self.motion_type, tool_pose=f["prm"]["tool_pose"],
                              motion_plan_kwargs=motion_plan_kwargs), True
        return self._stop(fault, "travel", motion_plan_kwargs=motion_plan_kwargs), False

    def _hop(self, run, target, motion_plan_kwargs={}):
        """A travel outside touch (park, a held hop), recovered; planned
        again it is a discrete way to ``target`` (_plan_to)."""
        stop = None
        while True:
            try:
                with self.rt.raising():
                    run()
                return
            except RobotFault as fault:
                if self._flight is None:                       # a fault on the new way
                    stop = self._stop(fault, "travel", motion_plan_kwargs=motion_plan_kwargs)
                    recovery.recover(stop)
                    continue
                stop, _ = self._travel_stop(fault, motion_plan_kwargs=motion_plan_kwargs)
                if recovery.recover(stop) == recovery.REST:
                    run = self._fly_rest
                    continue
            except TmoveOffPath:
                pass                                           # too far from the path to finish it
            except recovery.NoPath:
                recovery.current().no_way(stop)
                continue
            self._land()
            run = lambda: self._plan_to(target, motion_plan_kwargs)

    def _do_motion(self, rt, J, tool_dict, vaj_map, motion_type=None, err=None):
        """Dispatch a single motion step based on ``motion_type`` (or
        the recipe's ``self.motion_type`` when not given); ``err`` =
        its err limits (lmove / jmove only)."""
        motion_type = motion_type or self.motion_type
        if err and motion_type not in ("lmove", "jmove"):
            raise RecipeError(f"err limits are for lmove / jmove, not {motion_type}")
        ek = {"err": err} if err else {}
        if motion_type == "lmove":
            tool_pose = [0, 0, 0, 0, 0, 0]
            if tool_dict["solid"] and tool_dict["anchor"]:
                tool_pose = tool_dict["solid"].pose(
                    anchor=tool_dict["anchor"],
                    in_frame=self.core.robot_flange,
                    offset=tool_dict["offset"],
                )
            vel, accel, jerk = self.scaled_vaj(vaj_map["lmove"])
            rt.lmove(joint=J, vel=vel, accel=accel, jerk=jerk, tool_pose=tool_pose, **ek)
        elif motion_type == "jmove":
            vel, accel, jerk = self.scaled_vaj(vaj_map["jmove"])
            rt.jmove(joint=J, vel=vel, accel=accel, jerk=jerk, **ek)
        else:
            vel, accel, jerk = self.scaled_vaj(vaj_map["jmove"])
            getattr(rt, motion_type)(joint=J, vel=vel, accel=accel, jerk=jerk)

    def _run_path_motion(self, rt, points, vaj, primitive="smove", tool_pose=None, padding=None, blend=0.0, err=None, sent=None):
        """Execute a planned/fused waypoint path (first point = current
        pose) — the ONE chokepoint for every planned path a recipe
        sends. ``primitive`` comes from the has_motion_plan grammar:

            smove   → one spline through all points (single global
                      S-curve, jerk cap included)
            tmove   → one pre-timed trajectory from the controller's
                      commanded position: core.tmove_plan rounds the
                      corners (radius ``blend`` — the fold passes its
                      own, as it blends smove; 0 = bare knots) and
                      times the path inside both tmove limit sets.
                      ``sent`` (the travel's list, _fly) not empty: it
                      was interrupted — what is left of the same curve
                      is sent (core.tmove_rest)
            cjmove  → cont-jmove chain, per-section (vel, accel) from
                      the TOPP-RA profile, firmware corner blends
            clmove  → cont-lmove chain (straight TCP lines), same
                      per-section profile extraction
            jmove   → discrete: one jmove per knot, stop at each
            lmove   → discrete: one lmove per knot, stop at each

        ``err``: err limits on every lmove / jmove sent (the four
        lmove / jmove primitives; a travel smove / tmove is never
        checked — passing err with one is a RecipeError).
        """
        if err and primitive not in ("cjmove", "clmove", "jmove", "lmove"):
            raise RecipeError(f"err limits are for lmove / jmove groups, not a {primitive} travel")
        ek = {"err": err} if err else {}
        vel, accel, jerk = self.scaled_vaj(vaj)
        tp = tool_pose if tool_pose is not None else [0, 0, 0, 0, 0, 0]
        if primitive == "tmove":
            caps, tcp_limits = self.scaled_tmove_limits()
            if sent:
                samples, dt = self.core.tmove_rest(sent[-1], self.core.TMOVE_DT, caps, tcp_limits, tool_pose=tp)
            else:
                pts = [self.core.tmove_start(points[0])] + [list(p) for p in points[1:]]
                samples, dt = self.core.tmove_plan(
                    pts, caps, tcp_limits, blend, tool_pose=tp, padding=padding)
            if not samples:
                return
            if sent is not None:
                sent.append(samples)
            rt.tmove(samples, dt=dt, stop_t=self.core.TMOVE_STOP_T)
            return
        if sent is not None:
            sent.append(True)
        if primitive == "cjmove":
            # Chain parameters derived from the firmware's own execution
            # model and certified against it — see core.chain_prm.
            pts, vajs, corners, stops = self.core.chain_prm(
                points, vel, accel, jerk, corner_cap=self.corner, padding=padding)
            if len(pts) < 2:
                return
            self._emit_chain(rt, "cjmove", pts, vajs, corners, stops, err=err)
            return
        if primitive == "clmove":
            # Same firmware-derived treatment as cjmove — corners,
            # curvature speed bounds, braking passes and certification
            # — computed in the chain's own xyzj space (x,y,z + wrist
            # + aux: the controller's lmove space, so corner radii and
            # speeds are mm-true). Collision validation of the cuts is
            # skipped (padding=None): exit corridors are recipe-owned
            # clearance, exactly as their discrete lmoves were.
            kin = self.core.dorna.kinematic
            kin.set_tcp_xyzabc(tp)

            def _to_xyzj(J):
                f = kin.fw(J[:6])
                return [float(f[0]), float(f[1]), float(f[2]),
                        float(J[3]), float(J[4]), float(J[5])] + [float(v) for v in J[6:]]

            xp = [_to_xyzj([float(v) for v in q]) for q in points]
            xpts, vajs, corners, stops = self.core.chain_prm(
                xp, vel, accel, jerk, corner_cap=self.corner, padding=None, label="clmove")
            if len(xpts) < 2:
                return
            # chain_prm works in xyzj and may MERGE knots (encoder
            # ghosts) or INSERT them (cruise/brake splits), so its
            # output rarely matches the input one-for-one. Convert its
            # points back to joint targets — the same nearest-branch
            # solve the controller does for an lmove — instead of
            # abandoning the certified parameters. Falling back here
            # was silently sending most clmove travel uncertified,
            # because a split knot alone changed the count.
            targets, cur, fail_i = [], [float(v) for v in points[0]], None
            for i, q in enumerate(xpts[1:], 1):
                J = _xyzj_to_joints(q, cur, tp, kin)
                if J is None:
                    fail_i = i
                    break
                J = [float(v) for v in J]
                targets.append(J)
                cur = J
            if fail_i is None:
                self._emit_chain(rt, "clmove", [points[0]] + targets, vajs, corners, stops, tool_pose=tp, err=err)
                return
            # IK genuinely failed on the chain geometry — fall back to
            # the classic DISCRETE lmoves over the original targets.
            # A fallback must be incapable of overspeeding: the old
            # section_vels chain fed chord-space speeds to the firmware
            # as joint-class params (a diagonal move's chord exceeds
            # every single-joint cap) and alarmed the robot on the
            # bench. Discrete lmoves at the recipe's lmove vaj are the
            # pre-chain behavior — always within caps.
            print(f"[traj] clmove chain: knot {fail_i}/{len(xpts) - 1} IK failed — "
                  f"discrete-lmove fallback (certified chain abandoned)")
            for p in points[1:]:
                rt.checkpoint()
                rt.lmove(joint=list(p), vel=vel, accel=accel, jerk=jerk, tool_pose=tp, **ek)
            return
        if primitive in ("jmove", "lmove"):
            for p in points[1:]:
                rt.checkpoint()
                if primitive == "jmove":
                    rt.jmove(joint=list(p), vel=vel, accel=accel, jerk=jerk, **ek)
                else:
                    rt.lmove(joint=list(p), vel=vel, accel=accel, jerk=jerk, tool_pose=tp, **ek)
            return
        # Certified like chains, but per JOINT: the global profile is
        # derived from the recipe's max_vaj_joint table (sf-scaled) so
        # no joint exceeds its own row over the exact spline
        # (core.smove_certify — warm replays from traj.json).
        #
        # THE CHAIN THAT IS CERTIFIED IS THE CHAIN THAT IS SENT.
        # points[0] is the fold-TIME start; a cached fold row replays
        # with the robot standing ~1e-5 deg away from it (landing
        # noise), so rebase the head on the LIVE pose and drop sliver
        # knots (chain_sliver_dedup) BEFORE certify + send. The
        # executor prepends its own live pose to the spline, and a
        # near-duplicate head knot makes the start tangent point
        # along pure noise — same bytes, different path (bench:
        # mount/park arcs bulging up to 50 mm, varying run to run).
        chain = self.core.chain_sliver_dedup(
            [[float(v) for v in self._cur_joints()]] + [list(p) for p in points[1:]])
        if len(chain) < 2:
            return   # every knot within sliver tolerance — already there
        _tc = _time.perf_counter()
        pieces = self.core.smove_certify_split(
            chain, vel, accel, jerk, joint_caps=self.scaled_caps(),
            throttle=self.split_throttle, min_gain=self.split_min_gain,
            max_cuts=self.split_max_cuts, stop_s=self.split_stop_s,
            owner=type(self).__name__)
        _ts = _time.perf_counter()
        _cert_ms = round((_ts - _tc) * 1000)
        for n, (piece, (vel, accel, jerk), info) in enumerate(pieces):
            rt.checkpoint()
            _t1 = _time.perf_counter()
            rt.smove(piece[1:], vel=vel, accel=accel, jerk=jerk)
            _send_ms = (_time.perf_counter() - _t1) * 1000
            print(f"[fold] certify {_cert_ms if n == 0 else 0} ms, send "
                  f"{_send_ms:.0f} ms" + (f" (piece {n + 1}/{len(pieces)})" if len(pieces) > 1 else ""))
            # Journaled AFTER the motion returns: motion start = this
            # event's ts - send_ms (completes the verb->fold->send
            # kickstart timeline in core/fusion_log.jsonl). ``bind``
            # says which joint set this piece's profile and where.
            bind = (info or {}).get("bind") or {}
            req = (info or {}).get("req") or [None, None]
            self.core.fusion_journal(
                "send", owner=type(self).__name__, primitive="smove",
                certify_ms=_cert_ms if n == 0 else 0, send_ms=round(_send_ms),
                piece=f"{n + 1}/{len(pieces)}" if len(pieces) > 1 else None,
                vaj=[round(vel), round(accel), round(jerk)],
                throttle=(round(min(vel / req[0], accel / req[1]), 3) if req[0] and req[1] else None),
                bound=(f"{bind.get('joint')} {bind.get('kind')} at {bind.get('arc', bind.get('frac', 0)):.0%}"
                       if bind else None),
                t_cert=(round(info["t"], 2) if info else None))

    def _emit_chain(self, rt, primitive, pts, vajs, corners, stops, tool_pose=None, err=None):
        """Send a chain, split at its internal STOPS.

        A knot the planner could not blend is a velocity discontinuity
        — there is no speed at which the robot can pass through it — so
        it is a chain BOUNDARY: the sub-chain before it decelerates to
        rest (its last section carries cont=0), the next sub-chain
        accelerates away. That is the firmware's own semantics, and it
        is why nothing here ever needs a crawl speed to survive a
        corner it cannot round."""
        targets = [list(p) for p in pts[1:]]
        start = 0
        for k in range(len(targets)):
            if not (stops[k] or k == len(targets) - 1):
                continue
            seg_c = list(corners[start:k + 1])
            seg_c[-1] = 0.0                      # sub-chain ends stopped
            kw = {"joints": targets[start:k + 1],
                  "vajs": [list(v) for v in vajs[start:k + 1]],
                  "corners": seg_c}
            if primitive == "clmove":
                kw["tool_pose"] = tool_pose if tool_pose is not None else [0, 0, 0, 0, 0, 0]
            if err:
                kw["err"] = err
            rt.checkpoint()
            getattr(rt, primitive)(**kw)
            start = k + 1

    def _build_io_config(self, tool, component, trigger_io):
        """Build the four IO building-block lists for pick / place.

        ``trigger_io`` grammar (explicit, like has_motion_plan):

            True         both sides — the classic behavior
            False        no IO at all
            "component"  station side only — jaws open/close, the TOOL
                         IS NEVER TOUCHED (a decapper place that keeps
                         the gripper closed on the cap for the screw)
            "tool"       tool side only

        Returns:
            Tuple ``(tool_enable, tool_disable, component_enable,
            component_disable)``. Each element is a list of
            ``[config, get_call, set_call]`` triples ready for
            ``_apply_output_config``. The caller composes them into
            ``output_approach`` / ``output_touch`` per the operation:

            - **pick**: approach = ``tool_disable + component_enable``,
              touch = ``tool_enable + component_disable``.
            - **place**: approach = ``component_disable + tool_enable``,
              touch = ``component_enable + tool_disable``.

            Unwanted sides come back as empty lists.
        """
        if not trigger_io:
            return [], [], [], []
        if trigger_io not in (True, "component", "tool"):
            raise RecipeError(
                f"trigger_io must be True, False, 'component' or 'tool', got {trigger_io!r}")
        want_tool = trigger_io in (True, "tool")
        want_component = trigger_io in (True, "component")

        component_enable = []
        component_disable = []
        if want_component and getattr(component, "output_state", False):
            component_enable = [[
                component.output_enable,
                (component.output_state, ()),
                (component.output_state, (1,)),
            ]]
            component_disable = [[
                component.output_disable,
                (component.output_state, ()),
                (component.output_state, (0,)),
            ]]

        tool_enable = []
        tool_disable = []
        if want_tool and getattr(tool, "output_state", False):
            tool_enable = [[
                tool.output_enable,
                (tool.output_state, ()),
                (tool.output_state, (1,)),
            ]]
            tool_disable = [[
                tool.output_disable,
                (tool.output_state, ()),
                (tool.output_state, (0,)),
            ]]

        return tool_enable, tool_disable, component_enable, component_disable

    def _resolve_attached_component(self, anchor="place", solid_name="body"):
        """Return ``(component, solid_name)`` for the item attached to this
        recipe's ``self.component.assembly[solid_name]`` at ``anchor``.

        Common indirection pattern for recipes whose component is a holder
        (pipetting site, dosing site, rack adapter) and the actual motion
        target is whatever's sitting on it.

        Raises:
            RecipeError: If nothing is attached at the anchor.
        """
        attached = self.solid_attached_to_anchor(self.component.assembly[solid_name], anchor)
        if attached is None:
            raise RecipeError(f"no component attached at {solid_name}/{anchor}")
        component = self.workspace.components[attached.component]
        resolved_solid_name = next(k for k, v in component.assembly.items() if v is attached)
        return component, resolved_solid_name

    def _get_tool_and_load_height(self):
        """Get the current tool, load_list attached to it, and height_load.

        Returns (tool, load_list, height_load).
        """
        tool = self.core.current_tool()
        if tool is None:
            raise RecipeError("no tool attached to the robot")
        load_list = [self.solid_attached_to_tool(tool)]
        if load_list[-1] is not None:
            load_list += self.solid_hierarchy(parent_solid=load_list[0], parent_anchor="place", connection_anchor="place")
            height_load = abs(
                dorna_pose.transform_pose(
                    [0, 0, 0, 0, 0, 0],
                    from_frame=load_list[0].pose("center"),
                    to_frame=load_list[-1].pose("top"),
                )[2]
            )
        else:
            height_load = 0
        return tool, load_list, height_load

    def _compute_pick_heights(self, component, solid_name, anchor, tool, load_list, tool_tcp_z_offset=0, tool_tip_z_offset=0, top_anchor="top"):
        """Compute heights for pick operations. Returns (height_load, height_container, height_tool, pose_offset, tool_body)."""
        height_load = 0
        grab_z = 0.0
        pose_offset = dorna_pose.Pose(pose=[0, 0, 0, 0, 0, 0])
        if load_list:
            height_load = abs(
                dorna_pose.transform_pose(
                    [0, 0, 0, 0, 0, 0],
                    from_frame=load_list[0].pose("center"),
                    to_frame=load_list[-1].pose("top"),
                )[2]
            )
            pose_vec = dorna_pose.transform_pose(
                [0, 0, 0, 0, 0, 0],
                from_frame=load_list[0].pose("center"),
                to_frame=component.assembly[solid_name].pose(anchor),
            )
            pose_offset = dorna_pose.Pose(pose=pose_vec)
            grab_z = float(pose_vec[2])

        height_container = abs(
            dorna_pose.transform_pose(
                [0, 0, 0, 0, 0, 0],
                from_frame=component.assembly[solid_name].pose(top_anchor),
                to_frame=component.assembly[solid_name].pose(anchor), # "place"
            )[2]
        )
        # FRAME RULE: every approach/exit offset built from
        # ``pose_offset`` is applied at the GRAB frame, and
        # ``height_load`` is already grab-relative — but the container
        # rim height above is ANCHOR-relative. A load attached to its
        # slot with a z offset (apc's disc stacks: the item rides
        # ``grab_z`` above the anchor) would have that offset counted
        # twice, parking the gap/pad stops stack-height too high
        # (bench-measured: 72 mm above the disc instead of rim + gap).
        # Re-express the rim in the grab frame; clamped at 0 because a
        # rim below the grab point is not an obstacle. Zero-offset
        # attaches (every bna rack) have grab_z = 0 — identical values.
        height_container = max(height_container - grab_z, 0)

        tool_body = tool.assembly[next(iter(tool.assembly))]
        height_tool = abs(
            dorna_pose.transform_pose(
                [0, 0, tool_tip_z_offset - tool_tcp_z_offset, 0, 0, 0],
                from_frame=tool_body.pose("tip"),
                to_frame=tool_body.pose("tcp"),
            )[2]
        )

        return height_load, height_container, height_tool, pose_offset, tool_body

    def _screw_motion(self, tool, pitch, total_twist, max_rotation, direction,
                      lmove_vaj, jmove_vaj, j5_start=None, rebite=True,
                      first_turn=0, first_turn_scale=1.0, err=None):
        """Chunked screw/unscrew motion around the tool TCP's Z-axis.

        ``j5_start=None`` — RELATIVE mode: the screw runs from wherever
        the wrist currently is (the live j5), with no staging rotation.
        This is the natural mode for the infinite wrist; a limited
        wrist passes an explicit ``j5_start`` (±max_rotation/2) so each
        chunk has winding room within ±180°.

        Each chunk rotates j5 by ``direction * chunk`` degrees while z
        advances by ``direction * pitch * chunk / max_rotation``. Between
        chunks, j5 rewinds to ``j5_start`` so the gripper can re-bite.
        The gripper is engaged during each screw lmove and released during
        the rewind jmove. After the final chunk no rewind happens — the
        caller is responsible for the exit motion and the final gripper state.

        ``rebite=False`` — the infinite-wrist (``core.j5_infinite``)
        mode: ONE continuous lmove drives the whole twist, j5 and z
        advancing together as a single helix — no chunks, no rewinds,
        the grip never released. ``max_rotation`` then only scales the
        z math (the thread advances ``pitch`` mm per ``max_rotation``
        degrees, same as the chunked path), it no longer splits the
        motion.

        Chunk order: for ``direction = -1`` (unscrew) the small remainder
        chunk runs first (small initial nudge, then full chunks); for
        ``direction = +1`` (screw in) the order is reversed (full chunks
        first, small finish last). Adjust by passing chunks yourself if
        you need a different pattern.

        Args:
            tool: Tool component on the robot — must expose
                ``output_enable``, ``output_disable``, ``output_state``.
            pitch: Thread pitch (mm per 360°).
            total_twist: Total rotation to apply (degrees, positive).
            max_rotation: Maximum j5 swing per chunk (degrees).
            direction: +1 (screw in) or -1 (unscrew).
            lmove_vaj: [vel, accel, jerk] for the screw lmoves.
            jmove_vaj: [vel, accel, jerk] for the rewind jmoves.
            err: err limits for the screw lmoves and rewind jmoves
                (None: unchecked) — the caller's explicit choice.
            j5_start: j5 value the robot rewinds to between chunks.
            first_turn, first_turn_scale: the first ``first_turn`` degrees
                run at ``first_turn_scale`` x the lmove velocity (accel
                and jerk unchanged) — a cap breaking free of its seal
                wants the slow start. One-shot: the helix is split at
                ``first_turn`` into two lmoves, the grip held through
                both, z and j5 continuous. Chunked: every chunk that
                STARTS inside the first turn runs slow (no chunk is
                split — a split would add a release and a re-bite).
                0 (default): one speed throughout.

        Returns:
            The final joint vector reached (copy), or None if no chunks ran.

        Raises:
            RecipeError: If IK can't find a valid configuration for a chunk.
        """
        rt = self.rt
        # A screw is a precision motion — never fused; flush any tail.
        self.core.tail_flush(reason="screw motion")
        tool_body = tool.assembly[next(iter(tool.assembly))]
        total_twist = int(total_twist)

        if j5_start is None:
            # Relative: screw from the wrist's angle, zero staging — where
            # it was sent (core._live_joints), not the encoder reading.
            j5_start = float(self._cur_joints()[5])
        else:
            # A wound wrist reaches an explicit start via its nearest
            # equivalent — same shaft angle, no unwinding (identity on
            # a limited robot).
            j5_start = self.core.unwrap_j5(j5_start)

        if rebite:
            # build chunk list: [remainder, max, max, ...] — each chunk
            # bounded by the gripper's re-bite swing.
            chunks = ([total_twist % max_rotation] if total_twist % max_rotation else []) + \
                     [max_rotation] * (total_twist // max_rotation)
            if direction > 0:
                chunks = chunks[::-1]
        else:
            # One-shot: the WHOLE twist as a single lmove — one
            # continuous helix, j5 and z advancing together. The z
            # total is identical to the chunked path (pitch scaled by
            # twist/max_rotation); the firmware already rotates j5
            # hundreds of degrees within one lmove on the chunked path,
            # so a single longer one is the same mechanism, not a new
            # assumption.
            chunks = [total_twist]
            if 0 < int(first_turn) < total_twist:
                chunks = [int(first_turn), total_twist - int(first_turn)]

        # The velocity of each chunk: slow while it starts inside the first
        # turn, the lmove velocity after.
        vels, done_deg = [], 0
        for chunk in chunks:
            slow = int(first_turn) > 0 and done_deg < int(first_turn)
            vels.append(lmove_vaj[0] * (float(first_turn_scale) if slow else 1.0))
            done_deg += chunk

        # pre-solve joint list so any IK failure aborts before motion.
        # The chunks are offsets off the tool's own pose: taken where the
        # robot was sent (core.tree_at_reference), not where the encoders
        # read, so the same screw solves to the same joints every run.
        with self.core.tree_at_reference():
            joint_list = []
            z_offset = 0
            wound = 0
            for chunk in chunks:
                z_offset += direction * pitch * chunk / max_rotation
                J, C = self.core.IK(
                    target_solid=tool_body,
                    target_anchor="tcp",
                    target_offset=[0, 0, z_offset, 0, 0, 0],
                    tool_solid=tool_body,
                    tool_anchor="tcp",
                    tool_offset=[0, 0, 0, 0, 0, 0],
                    base_distance=self.base_distance,
                    rail_step=self.rail_step,
                    rail_span=self.rail_span,
                    ref_joints=self.ref_joints,
                    left_approach=self.left_approach,
                )
                if C != 2:
                    raise RecipeError("could not find valid joints for screw motion")
                if rebite:
                    J[5] = j5_start + direction * chunk
                else:
                    wound += direction * chunk
                    J[5] = j5_start + wound
                joint_list.append(J[:])

        # execute: gripper on during screw, off during rewind (one-shot
        # mode never releases and never rewinds)
        for i in range(len(joint_list)):
            if tool.output_state() != 1:
                rt.checkpoint()
                rt.output(config=tool.output_enable)
                tool.output_state(1)

            self._move(rt, "lmove", joint_list[i], "twist", (vels[i], lmove_vaj[1], lmove_vaj[2]), err=err)

            if rebite and i < len(joint_list) - 1:
                if tool.output_state() != 0:
                    rt.checkpoint()
                    rt.output(config=tool.output_disable)
                    tool.output_state(0)

                J_start = joint_list[i][:]
                J_start[5] = j5_start
                self._move(rt, "jmove", J_start, "twist", jmove_vaj, err=err)

        return joint_list[-1][:] if joint_list else None

    # ── Core motion ─────────────────────────────────────────────────────────

    def touch(
        self,
        target_solid,
        target_anchor,
        approach=[],
        travel=True,
        output_approach=[],
        approach_tool={"solid": None, "anchor": None, "offset": [0, 0, 0, 0, 0, 0]},
        approach_j5=None,
        output_touch=[],
        actions=[],
        sleep=0,
        attach=[
            None,
            {
                "parent": None,
                "parent_anchor": None,
                "child_anchor": None,
                "offset": [0, 0, 0, 0, 0, 0],
                "offset_frame": "parent",
            },
        ],
        exit_tool={"solid": None, "anchor": None, "offset": [0, 0, 0, 0, 0, 0]},
        exit=[],
        exit_j5=None,
        output_exit=[],
        has_motion_plan=None,
        motion_plan_kwargs={},
        blend=None,
        fuse=None,
        err=None,
        **kwargs,
    ):
        """Universal motion primitive used by pick/place/above/stand/immerse/retract.

        MOTION GROUPS — the protocol:
            * ``approach`` and ``exit`` are lists of GROUPS. A group is
              ONE continuous motion — the robot never stops inside it.
            * A boundary between groups is a full stop with a named
              purpose: the IO verify barrier, a speed-class change, or
              a process action. A stop that serves none of these is a
              bug — merge the groups.
            * The planned TRAVEL hop is implicit: it is the entry into
              the first approach group (``travel=False`` keeps that
              hop direct and unplanned — set by the builders when
              ``approach=False``; the immerse dive relies on it).
            * ``output_approach`` IO overlaps the FIRST group and is
              joined + pin-verified at its end. With a single group
              there is no boundary to verify at, so the chain completes
              BEFORE motion starts. Contact never begins on an
              unverified chain.
            * The last approach group runs the touch speed class
              (per-point lmoves / lmove-class chain) when more than
              one group exists; every other group and all exit groups
              run their class the same way. Exit groups never plan.

        Flow: approach groups → output_touch IO, actions, sleep,
        attach → exit groups → output_exit IO.

        Builders (``pick_setting`` / ``place_setting``) construct the
        groups: ``soft_approach=True`` puts the contact point in its
        own final group (stop + verify at the gap); ``False`` folds it
        into the previous group (one continuous motion to touch);
        ``approach=False`` emits ``[[contact]]`` with ``travel=False``.

        Normally you won't call ``touch`` directly — call ``pick``/``place``/``above``/
        ``stand`` which build the parameter dict via ``pick_setting`` / ``place_setting``.

        Args:
            target_solid: Solid that owns the target anchor.
            target_anchor: Name of the anchor on ``target_solid``.
            approach: List of groups (each a list of [x,y,z,a,b,c]
                offsets). The last point of the last group is the
                contact pose.
            travel: Whether the first group's first hop is the planned
                travel (True) or a direct unplanned motion (False).
            exit: List of groups after touch-down / attach.
            has_motion_plan: If True, use ``core.motion_plan`` for the first hop.
                Defaults to ``self.core.has_motion_plan``.
            motion_plan_kwargs: Dict forwarded to ``core.motion_plan``
                (e.g. padding, gravity_vec) when planning is on.
            blend: Corner-fillet radius (mm) for the fused approach —
                independent of planning. None → the recipe's ``blend``
                (recipes.j2 kwargs, default 75). 0 → classic discrete
                motions.
            err: The err limits for this touch's checked groups (see
                DEFAULTS ``err``). None → the recipe's; ``{}`` → none.
                Checked: every approach group but the travel (group 0
                when ``travel``), every exit group run here — not a
                group held as a fusion tail. A trip, like an alarm in
                any motion, stops on that line and asks the operator
                (workspace.recovery).
            **kwargs: Absorbs unused keys from pick_setting/place_setting output dicts.

        Returns:
            True on success.
        """
        rt = self.rt
        if err is None:
            err = self.err
        # "keep" — pin j5 at its CURRENT angle for this whole touch: the
        # roll-doesn't-matter pin for round payloads (tubes, caps) on
        # the infinite wrist, where IK would otherwise "correct" the
        # wrist back to the anchor's nominal roll after a screw op.
        # Resolved to a number here, once, so every downstream consumer
        # (_solve_ik, planner-point pinning) sees a plain float.
        if isinstance(approach_j5, str) and approach_j5 == "keep":
            approach_j5 = float(self._cur_joints()[5])
        if isinstance(exit_j5, str) and exit_j5 == "keep":
            exit_j5 = float(self._cur_joints()[5])
        if has_motion_plan is None:
            has_motion_plan = (self.has_motion_plan if self.has_motion_plan is not None
                               else self.core.has_motion_plan)
        if blend is None:
            blend = self.blend
        vaj_map = {
            "jmove": self.jmove_vaj,
            "lmove": self.lmove_vaj,
        }

        # ── The stop rule ───────────────────────────────────────────────
        # A touch stops ONLY where physics demands it: at contact — and,
        # for soft approaches, at the gap point, because the deliberate
        # slow insertion IS the feature being asked for. All required
        # state — fingers open, hold engaged, clamp set — is established
        # and PHYSICALLY PIN-VERIFIED before the motion starts (the same
        # fire + join + verify machinery, run serially): state chains
        # are position-independent, so "fingers open before descending"
        # is satisfied a fortiori by "fingers open before moving at
        # all". Nothing fires IO mid-motion, so the verified state
        # cannot change in software before touchdown.
        #
        #   soft_approach=True  → one fused smove to the gap point,
        #                         then the contact leg as its own slow
        #                         lmove (its speed class is the point).
        #   soft_approach=False → one fused motion all the way to touch
        #                         (the S-curve decelerates to zero
        #                         there anyway).
        #   approach=False      → contact leg only, as before.
        approach = [list(g) for g in approach if g]
        exit = [list(g) for g in exit if g]
        # Resolve fuse HERE — it governs IO shape below, not just the
        # exit deposit.
        if fuse is None:
            fuse = self.fuse
        # IO chain: overlapped UNDER the first group when a boundary
        # exists to verify at (the join + physical pin verification IS
        # the first group boundary). Single group -> no boundary ->
        # the chain completes and pin-verifies BEFORE any motion.
        # Either way, contact never starts on an unverified chain.
        #
        # fuse=False MEANS DISCRETE: the verb behaves as if fusion
        # never existed — IO applies synchronously at its classic
        # place, robot stopped, never overlapped (bench: the changer
        # latch visibly re-opened as the next motion started).
        io_handle = None
        if output_approach:
            if len(approach) > 1 and self.io_overlap and fuse:
                io_handle = self._output_async(output_approach,
                                               phase="approach")
            else:
                self._output_join(self._output_async(output_approach,
                                                     phase="approach-sync"))
        # The approach's commanded waypoints for the recovery: W[0] =
        # where the touch starts, then every approach point, solved only
        # when a fault needs them.
        start_pose = [float(v) for v in rt.joint()]
        W = lambda: [start_pose] + self._waypoints(approach, target_solid, target_anchor, approach_tool, approach_j5)
        # A robot fault is recovered on the line where it stopped
        # (workspace.recovery). ``retry``: the robot stands on the first
        # approach point (the start pose when nothing travels) and the
        # approach runs again without the travel. ``rest``: what is left
        # of the interrupted travel. Nothing of the touch has happened
        # yet, so doing an approach again repeats nothing.
        retry = rest = False
        stop = None
        try:
            gi = 0
            while gi < len(approach):
                first = gi == 0
                travels = first and travel and not retry
                path = approach[gi][1:] if (first and travel and retry) else approach[gi]
                try:
                    with rt.raising():
                        if rest:
                            covers = self._flight["covers"]
                            self._fly_rest()
                            path, travels = path[covers:], False
                        if path:
                            self._move_along_path(
                                rt, path, target_solid, target_anchor,
                                tool_dict=approach_tool,
                                j5_override=approach_j5,
                                vaj_map=vaj_map,
                                has_motion_plan=has_motion_plan,
                                first_approach=travels,
                                motion_plan_kwargs=motion_plan_kwargs,
                                blend=blend,
                                err=None if (first and travel and not retry) else err,
                            )
                    rest = False
                except (RobotFault, NoPathError, TmoveOffPath) as fault:
                    rest = False
                    if isinstance(fault, NoPathError):
                        if stop is None:
                            raise               # planned for the first time: not a recovery
                        recovery.current().no_way(stop)
                    elif isinstance(fault, TmoveOffPath):
                        self._land()            # too far from the path to finish it: planned again
                    elif self._flight is not None:
                        w = W()
                        stop, back = self._travel_stop(fault, w[:len(approach[0]) + 1], motion_plan_kwargs)
                        if recovery.recover(stop) == recovery.REST:
                            rest = True
                            continue
                        self._land()
                        retry = back
                    else:
                        w = W()
                        ends = [1]
                        for g in approach:
                            ends.append(ends[-1] + len(g))
                        lo = max(ends[gi], 2) if travel and ends[gi + 1] > 2 else ends[gi]
                        k = self._seg_at(recovery.stopped_at(rt), w, lo, ends[gi + 1])
                        free = 1 if travel else 0
                        stop = self._stop(fault, "approach", out=w[free:k][::-1], free=w[free],
                                          on=w[k:ends[gi + 1]], motion=self.motion_type, err=err,
                                          tool_pose=self._tool_pose(approach_tool),
                                          motion_plan_kwargs=motion_plan_kwargs)
                        if recovery.recover(stop) == recovery.DONE:
                            if first and io_handle is not None:
                                self._output_join(io_handle)
                                io_handle = None
                            gi += 1
                            continue
                        retry = True
                    if io_handle is not None:
                        # contact never starts on an unverified chain
                        self._output_join(io_handle)
                        io_handle = None
                    gi = 0
                    continue
                if first and io_handle is not None:
                    self._output_join(io_handle)
                    io_handle = None
                gi += 1
        finally:
            # An IO chain must NEVER outlive its touch. If the approach
            # failed (planner/IK error, abort, pause-kill), the side
            # thread would keep writing pins with its inter-pin sleeps
            # into whatever runs next — a half-finished open sequence
            # landing on top of the next touch's close, both track-free
            # (queue 0), last writer wins per pin. That is the classic
            # "the gripper ignored the open" desync. Drain it here; the
            # original exception still propagates.
            if io_handle is not None:
                _h, io_handle = io_handle, None
                _h["thread"].join(timeout=_h["duration"] + 5.0)

        # output touch
        self._apply_output_config(rt, output_touch, phase="touch")

        # sleep + actions
        rt.checkpoint()
        rt.delay(sleep)
        undone = None
        for func, args, kwargs in actions:
            rt.checkpoint()
            try:
                if func(*args, **kwargs) is False:
                    raise RecipeError(f"{func.__qualname__}: the device refused, it was not done")
            except (DeviceDown, RecipeError) as ex:
                undone = ex             # the arm comes out first, then it is raised
                break

        # attach — unless the device call that lets the item go (no output
        # does: ``eject_tip``) never happened
        if undone is not None and not output_touch:
            attach = None
        if isinstance(attach, (list, tuple)) and len(attach) == 2 and attach[0] is not None:
            attach[0].attach_to(**attach[1])

        # exit groups — the last group's terminal pose is the NEXT
        # hop's start: the recipe padding must park it OUTSIDE the
        # plan-padded station box, or the next planner start is
        # invalid (the [plan] START diagnostic names this when a
        # padding is set too low).
        # Same resolution as padding: per-call > recipe (recipes.j2 /
        # class DEFAULTS).
        exit_io_deferred = False
        exit_start = [float(v) for v in rt.joint()] if exit else None
        for gi, group in enumerate(exit):
            # Deferred tail (docs/motion-guide.md §12 + replay fusion,
            # docs/internal/replay-fusion-plan.md): the LAST exit group
            # holds ONLY when the book has recorded that the next
            # motion merges here. An unrecorded seam executes
            # classically and arms the recording AFTER its motion ran
            # (so the exit itself cannot cancel it at the gate).
            arm_key = None
            if fuse and gi == len(exit) - 1:
                held, arm_key = self._tail_deposit(rt, group, target_solid,
                                                   target_anchor, exit_tool,
                                                   exit_j5, vaj_map,
                                                   output_exit=output_exit)
                if held:
                    exit_io_deferred = bool(output_exit)
                    break
                if arm_key is None:
                    print(f"[fusion] no hold: {type(self).__name__} exit "
                          f"group did not solve — executing normally")
            ran = self._run_exit_group(rt, exit, gi, exit_start, target_solid, target_anchor,
                                       exit_tool, exit_j5, vaj_map, has_motion_plan, err, motion_plan_kwargs)
            if not ran:
                break                  # recovered: the robot is out, the touch goes on
            if arm_key:
                self.core.book_arm(arm_key)

        # output exit — unless it rides with the deferred tail (fired
        # async at the fused chain's start, joined at its end).
        if not exit_io_deferred:
            self._apply_output_config(rt, output_exit, phase="exit")

        if undone is not None:
            raise undone
        return True

    # ── Pick / Place settings ───────────────────────────────────────────────

    def pick_setting(
        self,
        anchor,
        solid_name="body",
        component=None,
        approach=True,
        actions=[],
        exit=True,
        attachment=True,
        trigger_io=True,
        padding=None,
        gap=2,
        tool_tcp_z_offset=0,
        tool_tip_z_offset=0,
        soft_approach=True,
        soft_exit=True,
        compliant=True,
        axis_offset=None,
        top_anchor="top",
        **kwargs,
    ):
        """Compute the motion-parameter dict that ``pick`` (and friends) feed to ``touch``.

        ``top_anchor`` names the container rim the item is lifted clear of
        (``height_container``): the component's ``top`` by default; a
        multi-slot container passes its slot's own rim (a hotel shelf's
        ``top_<level>``).

        Call this directly when you need to tweak the returned fields before
        running the motion (see subclass overrides in ``adapter.py``, ``hotel.py``).
        Otherwise use ``pick``.

        Args:
            anchor: Target anchor name on the component (e.g. "place", "A1").
            solid_name: Which assembly solid owns the anchor (default "body").
            component: Component to target. Defaults to ``self.component``.
            approach: If True, build approach waypoints from padding/gap.
                Set False for a direct one-shot motion (no planning, no hover).
            actions: List of ``(fn, args, kwargs)`` called during the touch phase.
                One that returns False (refused) or raises DeviceDown /
                RecipeError: the arm comes out, then the touch raises.
            exit: True — exit path retracting to ``padding`` clearance;
                False — no exit path; a NUMBER (mm) — exit path at that
                clearance instead of ``padding`` (the approach keeps
                ``padding``), for a short pull-off after a careful
                approach, e.g. ``exit=10``. Clearance is above
                ``max(height_load, height_container)``, so a small
                number still clears a tall stack. ``exit=0`` raises —
                use False.
            attachment: If True, attach the picked solid to the tool at touch-down.
            trigger_io: If True, build tool/component enable-disable IO lists
                (``output_approach`` / ``output_touch``).
            padding: Safe-height above the target (mm) for approach and exit.
            gap: Clearance above the load used as the soft-approach waypoint (mm).
            tool_tcp_z_offset: Shift TCP by this Z (mm). Negative = drive deeper;
                e.g. ``-5`` for suction cups, ``-2`` for decappers.
            tool_tip_z_offset: Shift tool tip (tip-to-TCP length) by this Z (mm).
            soft_approach: If True, insert a second approach waypoint just above
                the load for a vertical final descent (recommended for racks).
            soft_exit: If True (default), the pull-off to the gap
                height is its OWN exit group — a short TRUE lmove
                ending at a stop — before the lift to clearance. The
                mirror of ``soft_approach``; under fusion only the
                lift above the gap ever fuses, so the delicate
                extraction leg stays TCP-straight on every run.
            compliant: How the grabbed item seats on the tool, which decides
                whether ``tool_tcp_z_offset`` shifts the item's *attach*
                position:
                  * True (default) — compliant tool (suction cup, soft
                    gripper): the item seats on the tool face regardless of
                    how far the tool over-drove, so the attach offset is just
                    ``height_load`` and ``tool_tcp_z_offset`` only affects the
                    motion (the over-travel is absorbed, not transferred).
                  * False — rigid grab (pin, chuck that bottoms out): the
                    over-drive really moves the item, so it's folded into the
                    attach offset (``height_load + tool_tcp_z_offset``).
                ``tool_tcp_z_offset`` drives the motion identically either
                way; this flag only changes where the item ends up attached.
            axis_offset: ``[dx, dy]`` mm — the target's vertical axis moved
                sideways, in the ANCHOR's frame: every pose built here
                (contact, approach, exit) shifts by it, so they stay on one
                vertical line. None / ``[0, 0]`` builds exactly the on-axis
                poses. Set only by the dip verbs, from a dip site's
                ``dip_offset`` (``recipes/dip.py``).
            **kwargs: Absorbed. Per-call overrides (``has_motion_plan``,
                ``motion_plan_kwargs``, …) act for that call only — the
                calling verb forwards them to ``touch``; nothing here
                ever writes to the recipe instance.

        Returns:
            Dict with keys: target_solid, target_anchor, approach
            (motion groups), travel, contact, exit (motion groups),
            output_approach, approach_tool, output_touch, actions,
            sleep, attach, exit_tool, exit_path, output_exit, height_tool,
            height_load, height_container, load_list, tool, pose_offset.
        """
        padding = self._padding(padding)
        component = component or self.component

        if self.ref_joints is None:
            raise RecipeError("no reference joints defined")

        tool = self.core.current_tool()
        if tool is None:
            raise RecipeError("no tool attached to the robot")

        # items stacked at this anchor
        load_list = self.solid_hierarchy(
            parent_solid=component.assembly[solid_name], parent_anchor=anchor, connection_anchor="place"
        )

        # heights
        height_load, height_container, height_tool, pose_offset, tool_body = self._compute_pick_heights(
            component, solid_name, anchor, tool, load_list,
            tool_tcp_z_offset=tool_tcp_z_offset, tool_tip_z_offset=tool_tip_z_offset,
            top_anchor=top_anchor,
        )

        # The axis moved sideways (a dip site's dip_offset): the grab
        # frame's position shifts in the ANCHOR's frame — its x / y —
        # with its orientation untouched, so every pose below rides the
        # offset axis. Zero builds nothing new: the on-axis poses exactly.
        if axis_offset is not None:
            dx, dy = (float(v) for v in axis_offset)
            if dx or dy:
                v = pose_offset.pose(offset=[0, 0, 0, 0, 0, 0])
                pose_offset = dorna_pose.Pose(pose=[v[0] + dx, v[1] + dy] + list(v[2:]))

        # target offset
        contact = pose_offset.pose(offset=[0, 0, height_load, 0, 0, 0])

        # Motion groups (see touch): soft_approach owns the boundary
        # before the contact group; approach=False means no travel
        # corridor — the contact hop runs direct and unplanned.
        approach_groups = [[contact]]
        if approach:
            a_pad = pose_offset.pose(offset=[0, 0, max(height_load, height_container) + padding, 0, 0, 0])
            if soft_approach:
                # The gap stop follows the ONE soft-boundary semantic:
                # the lowest ENTERING EDGE stops ``gap`` above the
                # highest obstacle. Picking, the hand is empty, so the
                # edge is the TOOL TIP and the obstacle is the container
                # rim or the load top, whichever is higher —
                # ``height_tool`` converts that tip clearance into the
                # grab-point coordinates the offset positions. The old
                # load-only form buried the stop INSIDE a tall container
                # holding a short load (apc discs in their holder tubes:
                # the "stop" sat down the tube and the approach read as
                # one continuous plunge — bench, replay-recorded). Loads
                # that stand proud of the rim (bna's amber tubes) pick
                # the load side of the max: identical to the old value.
                # Place's gap needs no tool term — there the entering
                # edge is the CARRIED LOAD's bottom, which
                # ``height_container + gap`` already positions.
                a_gap = pose_offset.pose(offset=[0, 0, max(height_load, height_container) + height_tool + gap, 0, 0, 0])
                approach_groups = [[a_pad, a_gap], [contact]]
            else:
                approach_groups = [[a_pad, contact]]

        exit_groups = []
        exit_clearance = self._exit_clearance(exit, padding)
        if exit_clearance is not None:
            # The FINAL height keeps the max: the carried load must end
            # above the neighbouring stacks and outside the plan-padded
            # station box (the next travel starts here — see the exit
            # docstring's START-invalid warning). Only the slow leg
            # (e_gap) is rim-referenced.
            e_top = pose_offset.pose(offset=[0, 0, max(height_load, height_container) + exit_clearance, 0, 0, 0])
            if soft_exit:
                # Careful extraction: the pull-off runs until the held
                # load's bottom just clears the container rim
                # (height_container + gap — exit offsets position the
                # ATTACHED LOAD, so this is the walls-cleared point),
                # as its OWN GROUP — a short TRUE lmove ending at a
                # stop — then the normal lift. TWO groups, not one:
                # packed together ([[gap, top]]) the whole exit
                # deposited under fusion and the next fold's spline +
                # blend fillet curved the extraction leg INSIDE the
                # slot — the bench "tube rubs the wall on the way out,
                # but only sometimes" (only fused runs; classic runs
                # were straight). Split, the extraction leg executes
                # classically every run and only the lift group may
                # deposit — which is what the promise above always
                # meant.
                e_gap = pose_offset.pose(offset=[0, 0, height_container + gap, 0, 0, 0])
                exit_groups = [[e_gap], [e_top]]
            else:
                exit_groups = [[e_top]]

        # IO config
        output_approach = []
        output_touch = []
        output_exit = []
        if trigger_io:
            tool_enable, tool_disable, component_enable, component_disable = self._build_io_config(tool, component, trigger_io)
            output_approach = tool_disable + component_enable
            output_touch = tool_enable + component_disable

        # attachment
        attach = [
            None,
            {"parent": None, "parent_anchor": None, "child_anchor": None, "offset": [0, 0, 0, 0, 0, 0], "offset_frame": "parent"},
        ]
        exit_tool = {
            "solid": tool_body,
            "anchor": "tcp",
            "offset": [0, 0, tool_tcp_z_offset, 0, 180, 0],
        }
        if attachment:
            # A compliant tool (suction/soft) seats the item on its face no
            # matter how far it over-drove, so the over-travel does NOT shift
            # the item's attach position — drop tool_tcp_z_offset from the
            # offset. A rigid grab folds it in (the over-drive really moves
            # the item). The motion itself used tool_tcp_z_offset either way.
            attach_z = height_load + (0 if compliant else tool_tcp_z_offset)
            attach = [
                load_list[0],
                {
                    "parent": tool_body,
                    "parent_anchor": "tcp",
                    "child_anchor": "center",
                    "offset": [0, 0, attach_z, 0, 180, 0],
                    "offset_frame": "parent",
                },
            ]
            exit_tool = {"solid": load_list[0], "anchor": "center", "offset": [0, 0, 0, 0, 0, 0]}

        return {
            "target_solid": component.assembly[solid_name],
            "target_anchor": anchor,
            "approach": approach_groups,
            "travel": bool(approach),
            "contact": contact,
            "output_approach": output_approach,
            "approach_tool": {
                "solid": tool_body,
                "anchor": "tcp",
                "offset": [0, 0, tool_tcp_z_offset, 0, 180, 0],
            },
            "output_touch": output_touch,
            "actions": actions,
            "sleep": 0,
            "attach": attach,
            "exit_tool": exit_tool,
            "exit": exit_groups,
            "output_exit": output_exit,
            "height_tool": height_tool,
            "height_load": height_load,
            "height_container": height_container,
            "load_list": load_list,
            "tool": tool,
            "pose_offset": pose_offset,
        }

    def pick(
        self,
        anchor,
        solid_name="body",
        component=None,
        approach=True,
        actions=[],
        exit=True,
        attachment=True,
        trigger_io=True,
        padding=None,
        gap=2,
        tool_tcp_z_offset=0,
        tool_tip_z_offset=0,
        # True: the gap-point stop gives the approach a group boundary,
        # so the gripper-open IO fires DURING the travel (io_overlap)
        # and join+verifies at the gap — in the air, before descent —
        # instead of serializing ~1.5 s of IO at a standstill.
        soft_approach=True,
        compliant=True,
        **kwargs,
    ):
        """Pick the item at ``anchor``: approach, close gripper, attach, exit.

        Wraps ``pick_setting(...)`` → ``touch(...)``. See ``pick_setting``
        for parameter meanings and tool-specific tips.

        Required state:
            A tool must already be attached to the robot. The item
            picked is whatever's stacked at the anchor — found by
            walking the kinematic tree from
            ``component.assembly[solid_name]`` at ``anchor``.

        Tool Z offsets (``tool_tcp_z_offset`` / ``tool_tip_z_offset``)
        are along the **tool's Z axis** — which typically points into
        the workpiece — so negative drives deeper (e.g. ``-5`` for a
        suction cup that needs to seat).

        ``soft_approach=True`` inserts a second approach waypoint just
        above the load for a vertical final descent. Recommended for
        dense racks — the straight-down move avoids hitting
        neighbouring slots.

        ``compliant`` (default True) controls whether ``tool_tcp_z_offset``
        shifts where the item attaches: True for suction/soft tools (the
        item seats on the tool face, over-drive ignored); False for rigid
        grabs (over-drive folded into the attach offset). See
        ``pick_setting`` for the full explanation.

        Raises:
            RecipeError: If no tool is attached
                (``"no tool attached to the robot"``).
            IndexError: If the anchor is empty (no item to attach)
                AND ``attachment`` is True (the default). For empty
                anchors use ``above`` / ``stand`` instead, or pass
                ``attachment=False`` for a "pretend pick" (motion + IO
                without attaching anything to the tool).

        Example:
            >>> rcp["tube_rack"].pick(anchor="A1")
            >>> rcp["tube_rack"].pick(anchor="A1", soft_approach=True)  # dense rack
            >>> rcp["tube_rack"].pick(anchor="A1", tool_tcp_z_offset=-5)  # suction cup
        """
        self._wire_verb("pick", anchor)
        pick_prm = self.pick_setting(
            anchor, solid_name,
            component=component, approach=approach, actions=actions,
            exit=exit, attachment=attachment, trigger_io=trigger_io,
            padding=padding, gap=gap,
            tool_tcp_z_offset=tool_tcp_z_offset, tool_tip_z_offset=tool_tip_z_offset,
            soft_approach=soft_approach, compliant=compliant, **kwargs,
        )
        if not pick_prm:
            raise RecipeError("pick_setting failed — could not compute pick parameters")
        return self.touch(**pick_prm, **kwargs)

    def place_setting(
        self,
        anchor,
        solid_name="body",
        component=None,
        offset=[0, 0, 0, 0, 0, 0],
        approach=True,
        actions=[],
        exit=True,
        attachment=True,
        trigger_io=True,
        padding=None,
        gap=2,
        load_anchor="center",
        gravity_offset=1,
        soft_approach=True,
        soft_exit=False,
        top_anchor="top",
        **kwargs,
    ):
        """Compute the motion-parameter dict for ``place`` / friends.

        ``top_anchor``: the container rim the load is lowered past
        (``height_container``) — see ``pick_setting``.

        Mirror of ``pick_setting`` for the reverse direction: assumes the
        gripper already holds the load (``solid_attached_to_tool``) and plans
        waypoints to release it at ``anchor``.

        Args:
            anchor: Destination anchor on the component.
            solid_name: Assembly solid owning the anchor (default "body").
            component: Component to target. Defaults to ``self.component``.
            offset: [x, y, z, a, b, c] applied to the target pose.
            approach: If True, build approach waypoints from padding/gap.
            actions: ``(fn, args, kwargs)`` list run during the touch phase.
            exit: True — exit path retracting to ``padding`` clearance;
                False — no exit path; a NUMBER (mm) — exit path at that
                clearance instead of ``padding`` (the approach keeps
                ``padding``), e.g. ``exit=10`` for a short pull-off.
                ``exit=0`` raises — use False.
            attachment: If True, transfer the held solid to the destination
                anchor on touch-down (so it "lives" there afterwards).
            trigger_io: If True, build tool/component enable-disable IO lists.
            padding: Safe-height above the target (mm).
            gap: Clearance used as the soft-approach waypoint (mm).
            load_anchor: Anchor on the held solid used as its reference point
                (default "center").
            gravity_offset: Z-offset (mm) at touch-down. Positive = release
                slightly above target (typical for 2/4-finger grippers).
                Negative = drive deeper (typical for suction cups with leveler).
                See ``docs/parameter-guidelines.md`` for guidance.
            soft_approach: If True, insert a second approach waypoint just
                above the target for a vertical final descent. Recommended
                for racks.
            **kwargs: Absorbed — see ``pick_setting``; never written to
                the recipe instance.

        Returns:
            Dict consumed by ``touch`` — same shape as ``pick_setting`` output.
        """
        padding = self._padding(padding)
        component = component or self.component

        if self.ref_joints is None:
            raise RecipeError("no reference joints defined")

        tool = self.core.current_tool()
        if tool is None:
            raise RecipeError("no tool attached to the robot")

        # hierarchy of items attached to the tool
        load_list = [self.solid_attached_to_tool(tool)]
        if load_list[-1] is None:
            raise RecipeError("no item in the gripper")
        load_list += self.solid_hierarchy(parent_solid=load_list[0], parent_anchor="place", connection_anchor="place")

        # height load
        height_load = abs(
            dorna_pose.transform_pose(
                [0, 0, 0, 0, 0, 0],
                from_frame=load_list[0].pose(load_anchor),
                to_frame=load_list[-1].pose("top"),
            )[2]
        )

        # height container
        height_container = max(
            -dorna_pose.transform_pose(
                offset,
                from_frame=component.assembly[solid_name].pose(anchor),
                to_frame=component.assembly[solid_name].pose(top_anchor),
            )[2],
            0,
        )

        # height tool
        tool_body = tool.assembly[next(iter(tool.assembly))]
        height_tool = abs(
            dorna_pose.transform_pose(
                [0, 0, 0, 0, 0, 0],
                from_frame=tool_body.pose("tcp"),
                to_frame=tool_body.pose("tip"),
            )[2]
        )

        # Motion-group ingredients (groups assembled after the
        # gravity target below — see touch for the protocol).
        a_pad = a_gap = None
        if approach:
            a_pad = dorna_pose.transform_pose([0, 0, max(height_load, height_container) + padding, 0, 0, 0], from_frame=offset, to_frame=[0, 0, 0, 0, 0, 0])
            if soft_approach:
                a_gap = dorna_pose.transform_pose([0, 0, height_container + gap, 0, 0, 0], from_frame=offset, to_frame=[0, 0, 0, 0, 0, 0])

        exit_groups = []
        exit_clearance = self._exit_clearance(exit, padding)
        if exit_clearance is not None:
            # The max stays (same rule as pick): the exit must clear
            # the JUST-RELEASED stack and end outside the plan-padded
            # box — at the scale height_container is ~0 and a
            # rim-only lift parked the tool beside the 95 mm tube
            # (bench: planner start-invalid on the next pick).
            e_top = dorna_pose.transform_pose([0, 0, max(height_load, height_container) + exit_clearance, 0, 0, 0], from_frame=offset, to_frame=[0, 0, 0, 0, 0, 0])
            if soft_exit:
                # Mirror of pick_setting's soft exit — OFF by default
                # for places (the released item stays; the empty tool's
                # lift is rarely delicate). Opt in per call/recipe.
                # Same two-group split as pick: the pull-off leg must
                # never ride a fused spline.
                e_gap = dorna_pose.transform_pose([0, 0, height_container + gap, 0, 0, 0], from_frame=offset, to_frame=[0, 0, 0, 0, 0, 0])
                exit_groups = [[e_gap], [e_top]]
            else:
                exit_groups = [[e_top]]

        # IO config
        output_approach = []
        output_touch = []
        output_exit = []
        if trigger_io:
            tool_enable, tool_disable, component_enable, component_disable = self._build_io_config(tool, component, trigger_io)
            # Hold-side chain: while CARRYING, never refire an
            # already-engaged tool — a non-idempotent enable sequence
            # could transiently disengage the held item mid-travel. The
            # barrier verifies the hold pins physically instead (see
            # _apply_output_config / _output_async).
            tool_enable_hold = [t + ["skip_if_state"] for t in tool_enable]
            output_approach = component_disable + tool_enable_hold
            output_touch = component_enable + tool_disable

        # attachment
        attach = [
            None,
            {"parent": None, "parent_anchor": None, "child_anchor": None, "offset": [0, 0, 0, 0, 0, 0], "offset_frame": "parent"},
        ]
        exit_tool = {"solid": load_list[0], "anchor": load_anchor, "offset": [0, 0, 0, 0, 0, 0]}
        if attachment:
            attach = [
                load_list[0],
                {
                    "parent": component.assembly[solid_name],
                    "parent_anchor": anchor,
                    "child_anchor": load_anchor,
                    "offset": offset,
                    "offset_frame": "parent",
                },
            ]
            exit_tool = {
                "solid": tool_body,
                "anchor": "tcp",
                "offset": [0, 0, 0, 0, 180, 0],
            }

        # gravity compensation
        contact = offset[:]
        contact[2] += gravity_offset

        approach_groups = [[contact]]
        if approach:
            approach_groups = [[a_pad, a_gap], [contact]] if soft_approach else [[a_pad, contact]]

        return {
            "target_solid": component.assembly[solid_name],
            "target_anchor": anchor,
            "approach": approach_groups,
            "travel": bool(approach),
            "contact": contact,
            "output_approach": output_approach,
            "approach_tool": {"solid": load_list[0], "anchor": load_anchor, "offset": [0, 0, 0, 0, 0, 0]},
            "output_touch": output_touch,
            "actions": actions,
            "sleep": 0,
            "attach": attach,
            "exit_tool": exit_tool,
            "exit": exit_groups,
            "output_exit": output_exit,
            "height_tool": height_tool,
            "height_load": height_load,
            "height_container": height_container,
            "load_list": load_list,
            "tool": tool,
        }

    def place(
        self,
        anchor,
        solid_name="body",
        component=None,
        offset=[0, 0, 0, 0, 0, 0],
        approach=True,
        actions=[],
        exit=True,
        attachment=True,
        trigger_io=True,
        padding=None,
        gap=2,
        load_anchor="center",
        gravity_offset=1,
        soft_approach=True,
        **kwargs,
    ):
        """Place the held item at ``anchor``: approach, release, detach, exit.

        Wraps ``place_setting(...)`` → ``touch(...)``. See ``place_setting``
        for parameter meanings and gripper-specific tips.

        Required state:
            The robot must already be holding an item (found via
            ``solid_attached_to_tool``). The destination is the named
            anchor on the component.

        ``gravity_offset`` is the Z-offset applied at touch-down
        (mm). **Positive** = release slightly above the target
        (typical for 2/4-finger grippers — let gravity finish the
        placement). **Negative** = drive deeper (suction cups with a
        mechanical leveller). Default ``1`` mm.

        ``gravity_offset`` is in the **target's frame** (after any
        rotation in ``offset``). If you rotate the target 180° about
        a horizontal axis, the sign of Z flips relative to the world
        — validate on a real bench.

        ``soft_approach=True`` adds a near-target waypoint above the
        destination for a vertical final descent. Recommended for
        racks.

        Raises:
            RecipeError: If no tool is attached, or if the tool is
                empty (``"no item in the gripper"``).

        Gotcha:
            Destination occupancy is not checked. If something is
            already at the anchor, the new item is attached on top
            of the existing stack (which is usually wrong). Check
            via ``solid_attached_to_anchor`` first if you need
            exclusivity.

        Example:
            >>> rcp["tube_rack"].place(anchor="A1")
            >>> rcp["tube_rack"].place(anchor="A1", soft_approach=True)  # racks
            >>> rcp["tube_rack"].place(anchor="A1", gravity_offset=-10)  # suction elbow
        """
        self._wire_verb("place", anchor)
        # sleep (s): wait after the release at the touch, before the exit
        # lift (e.g. a slow pneumatic gripper still opening). Default 0.
        sleep = kwargs.pop("sleep", None)
        place_prm = self.place_setting(
            anchor=anchor, solid_name=solid_name,
            component=component, offset=offset, approach=approach,
            actions=actions, exit=exit, attachment=attachment,
            trigger_io=trigger_io, padding=padding, gap=gap,
            load_anchor=load_anchor, gravity_offset=gravity_offset,
            soft_approach=soft_approach, **kwargs,
        )
        if not place_prm:
            raise RecipeError("place_setting failed — could not compute place parameters")
        if sleep is not None:
            place_prm["sleep"] = float(sleep)
        return self.touch(**place_prm, **kwargs)

    # ── High-level motions ──────────────────────────────────────────────────
    def above(self, anchor, solid_name="body", component=None, padding=50, tool_tcp_z_offset=0, tool_tip_z_offset=0, **kwargs):
        """Hover ``padding`` mm above ``anchor`` — no touch, no attach, no IO.

        Uses ``pick_setting`` to compute the safe-above waypoint and stops
        there. Useful as a pre-positioning step before inspection,
        manual work, or a confirmation moment before ``pick``/``place``.
        Runs a planned ``smove`` if ``core.has_motion_plan`` is on,
        otherwise a plain ``jmove``.

        ``padding`` is measured from the **top of whatever's at the
        anchor**: the top of the stacked load if loaded, the anchor
        itself if empty. Empty anchors work — ``above`` doesn't
        require an item to be there.

        A tool must be attached to the robot (for the IK frame),
        but the anchor's load and the tool's held item are
        independent — the tool's load is ignored for the
        destination's height math.

        Args:
            anchor: Target anchor on the component.
            padding: Height above the container/load top (mm).
            tool_tcp_z_offset, tool_tip_z_offset: Tool Z shifts —
                see ``pick_setting``. Negative drives the TCP /
                tip along the tool's Z axis (typically deeper).
            **kwargs: Forwarded to ``pick_setting`` / ``touch``.

        Raises:
            RecipeError: If no tool is attached
                (``"no tool attached to the robot"``).

        Example:
            >>> rcp["inspector_1"].above("place", padding=80)  # 80mm above the inspector
            >>> rcp["tube_rack"].above("A1")                   # 50mm above whatever's at A1
        """
        self._wire_verb("above", anchor)
        # A tool that declares ``lock_j5`` keeps its wrist pinned for the
        # WHOLE dip cycle — the hover included, so the dive and the lift
        # never carry a wrist roll. ONE rule for every dip site (needle,
        # probe, whatever comes next); a per-call ``approach_j5`` wins.
        lock = self._tool_lock_j5()
        if lock is not None:
            kwargs.setdefault("approach_j5", lock)
        pick_prm = self.pick_setting(
            anchor, solid_name,
            component=component, actions=[], exit=False,
            attachment=False, trigger_io=False, padding=padding,
            tool_tcp_z_offset=tool_tcp_z_offset, tool_tip_z_offset=tool_tip_z_offset,
            **kwargs,
        )
        if not pick_prm:
            raise RecipeError("above failed — could not compute pick parameters")
        pick_prm.pop("pose_offset", None)
        pick_prm["approach"] = [pick_prm["approach"][0][0:1]]
        return self.touch(**pick_prm, **kwargs)

    def stand(self, anchor, offset=[0, 0, 0, 0, 0, 0], solid_name="body", component=None, tool_tcp_z_offset=0, tool_tip_z_offset=0, **kwargs):
        """Move to a single pose at ``offset`` relative to ``anchor``'s frame.

        Pure positioning primitive — no approach waypoints, no touch-down,
        no attach, no IO.

        **Frame of reference for ``offset``**: ``offset`` is interpreted in
        the frame returned by ``pick_setting`` as ``pose_offset``. That
        frame is:

        - The **anchor's own frame** when nothing is stacked at the
          anchor — XYZ from the anchor itself, ABC rotates relative to
          the anchor. This is the common case.
        - The **load's ``center`` frame** when something IS stacked at
          the anchor. If the load was placed without rotation (tube
          sits straight up in a slot), the load's frame and the
          anchor's frame are aligned, so the offset behaves
          identically. If the load was placed with a rotation (e.g. a
          tube held at a 30° tilt), the offset rides the load's tilted
          axes, NOT the bare anchor's — same call, different world-frame
          result depending on what's there and how it's mounted.

        Args:
            anchor: Target anchor on the component.
            offset: [x, y, z, a, b, c] in mm + degrees, interpreted in
                the frame described above. ABC is a rotation vector in
                degrees (not radians). Default = stand exactly at the
                anchor.
            tool_tcp_z_offset, tool_tip_z_offset: Tool Z shifts —
                negative drives along the tool's Z (typically into the
                workpiece).
            **kwargs: Forwarded to pick_setting / touch.

        Example:
            >>> rcp["inspector_1"].stand("place", offset=[0, 0, 30, 0, 0, 0])
            >>> rcp["inspector_1"].stand("place", offset=[10, 0, 50, 0, 0, 45])
        """
        self._wire_verb("stand", anchor)
        pick_prm = self.pick_setting(
            anchor, solid_name,
            component=component, actions=[], exit=False,
            attachment=False, trigger_io=False,
            tool_tcp_z_offset=tool_tcp_z_offset, tool_tip_z_offset=tool_tip_z_offset,
            **kwargs,
        )
        if not pick_prm:
            raise RecipeError("stand failed — could not compute parameters")
        pose_offset = pick_prm.pop("pose_offset")
        pick_prm["approach"] = [[pose_offset.pose(offset=offset)]]
        return self.touch(**pick_prm, **kwargs)

    def rotate(self, rotation=90, joint="j5", limit=[-175, 175], vaj=[500, 3000, 15000], **kwargs):
        """Rotate a single joint by ``rotation`` degrees (default j5 ±175°).

        Wraps around ``limit`` so the resulting joint stays in range.

        Args:
            rotation: Degrees to add (can be negative).
            joint: Joint identifier — string ``"j0".."j7"`` (operator-
                friendly, matches robot UI labels) OR integer index.
                ``"J5"``, ``"j5"``, and ``5`` all resolve to the same
                joint.
            limit: [min, max] joint range used for wrap-around.
            vaj: [velocity, accel, jerk] for the jmove.

        Raises:
            RecipeError: If ``joint`` isn't a recognised form, or the
                resolved index is out of range for the live joint vector.
        """
        rt = self.rt

        # Accept "j5" / "J5" / 5 forms. Defensive parse so a typo like
        # "jx" raises a clear error instead of crashing inside int().
        if isinstance(joint, int):
            joint_index = joint
        elif (
            isinstance(joint, str)
            and len(joint) >= 2
            and joint[0] in ("j", "J")
            and joint[1:].isdigit()
        ):
            joint_index = int(joint[1:])
        else:
            raise RecipeError(
                f"rotate: invalid joint {joint!r} — pass 'j5' or 5"
            )

        # where the robot was sent, not the encoder reading (core._live_joints)
        current_joint = self._cur_joints()
        if not 0 <= joint_index < len(current_joint):
            raise RecipeError(
                f"rotate: joint index {joint_index} out of range "
                f"(robot has {len(current_joint)} joints)"
            )
        new_joint = current_joint[:]
        if joint_index == 5 and getattr(self.core, "j5_infinite", False):
            # Infinite wrist: NEVER wrap — the shaft winds freely, and
            # wrapping would command the long unwind back into
            # [limit] (a +90 near the edge became a -270 spin). The
            # turn-carry invariant holds: the target stays within one
            # turn of live.
            new_joint[joint_index] = new_joint[joint_index] + rotation
        else:
            new_joint[joint_index] = (new_joint[joint_index] + rotation + limit[1]) % abs(limit[1] - limit[0]) + limit[0]

        self._move(rt, "jmove", new_joint, "turn", vaj)
        rt.delay(0.1)
        return True

    def vibrate(self, pattern=[[2.5, 0, 0], [-2.5, 0, 0]], cnt=5, vaj=[300, 10000, 20000],
                primitive="jmove", **kwargs):
        """Oscillate the robot flange through a small Cartesian pattern.

        Useful for shaking a tip free, loosening a seal, or mixing.
        After ``cnt`` repeats the robot returns to its starting joint
        configuration so the motion is non-displacing.

        Args:
            pattern: List of [x, y, z] offsets (mm) in the flange's
                **output frame** — not the world, not the tool. The
                robot sweeps through them in order. If the wrist is
                rotated relative to vertical, an ``[x, 0, 0]`` pattern
                shakes along the flange's local X, which may not be
                forward in the world frame.
            cnt: Repeat count.
            vaj: [velocity, accel, jerk] for each jmove. The default
                uses high jerk for the snappy shake feel.
            primitive: ``"jmove"`` (default) — the pattern's points are
                visited one jmove each, ``cnt`` times over. ``"cmove"``
                — the pattern is exactly TWO offsets, ``[middle, end]``,
                and the shake is ONE circular arc from the current pose
                through the middle to the end, ``cnt`` extra full
                revolutions on the way (the firmware's ``turn``); the
                same vaj governs the arc. The arc is drawn in Cartesian
                space AT THE FLANGE (tool frame all zeros — nothing is
                looked up from the held tool), so the pattern's radius is
                what the flange traces; the wrist drifts linearly from
                the start pose to the end pose over the arc, so a long
                tool's tip wanders a little more (sim, bna pH probe:
                6 mm for a 2 mm pattern; a joint-space arc through the
                same poses would have swung it 18 mm). ``"rail"`` — the
                shake is the RAIL ALONE: ``pattern`` is a list of rail
                offsets in mm from the current carriage position (e.g.
                ``[3, -3]``), visited one jmove each, ``cnt`` times over,
                every arm joint held exactly where it is; no IK. Each
                offset must stay inside the rail's travel. All
                primitives end with a jmove back to the starting joints.

        Solved at the CURRENT pose — rail fixed for ``jmove`` / ``cmove``
        (arm seeded from the live joints), arm fixed for ``rail`` — so it
        is the same shake through any recipe; the recipe only contributes
        ``speed_factor`` and ``left_approach``.

        Raises:
            RecipeError: If IK fails for any waypoint in the pattern.
        """
        rt = self.rt
        # SETTLE FIRST. Under motion fusion the previous verb's exit lift
        # may be a held tail: the robot is still at the grip point while
        # the IK's live pose is the frontier it has not reached (measured
        # after a fused pick: 25 mm of rail between the two). Shaking
        # from there would jerk the payload out of the slot along a
        # joint-space path and RETURN it into the slot afterwards. Flush
        # the tail; everything below is then the settled pose.
        self.core.tail_flush(reason="vibrate: shake from the settled pose")
        current_joint = self._cur_joints()   # where it was sent, not the encoder reading
        vel, accel, jerk = self.scaled_vaj(vaj)

        if primitive == "rail":
            axis = self.core.rail_cfg["axis"]
            r0 = float(current_joint[axis])
            joint_list = []
            for off in pattern:
                if isinstance(off, (list, tuple)) or not isinstance(off, (int, float)):
                    raise RecipeError(f"vibrate(primitive='rail'): the pattern is a list of rail "
                                      f"offsets in mm, got {off!r}")
                r = r0 + float(off)
                if not (self.core.rail_min <= r <= self.core.rail_max):
                    raise RecipeError(f"vibrate(primitive='rail'): offset {off} mm puts the rail at "
                                      f"{r:.1f}, outside [{self.core.rail_min}, {self.core.rail_max}]")
                J = [float(v) for v in current_joint]
                J[axis] = r
                joint_list.append(J)
            for J in cnt * joint_list + [current_joint]:
                self._move(rt, "jmove", J, "turn", (vel, accel, jerk))
            return True

        pattern = [
            dorna_pose.transform_pose(
                p + self.core.assembly["robot_flange"].pose("output")[3:],
                from_frame=[0, 0, 0, 0, 0, 0],
                to_frame=[0, 0, 0] + self.core.assembly["robot_flange"].pose("output")[3:],
            )
            for p in pattern
        ]

        joint_list = []
        for p in pattern:
            # IN PLACE, WHATEVER RECIPE THIS IS CALLED ON. A shake is a
            # local perturbation of the pose the robot is in: the rail
            # stays put (base_distance=None makes core.IK solve at the
            # current rail value) and the arm branch is seeded from the
            # live joints, never from this recipe's station distance or
            # reference pose. With the station parameters, a shake
            # through any recipe but the one whose station the robot
            # stood at asked for a rail position the arm was not at — no
            # solution, or a rail move dressed as a shake (bna, 2026-09-10).
            J, C = self.core.IK(
                target_solid=self.core.assembly["robot_flange"],
                target_anchor="output",
                target_offset=p,
                tool_solid=None,
                tool_anchor=None,
                tool_offset=[0, 0, 0, 0, 0, 0],
                base_distance=None,
                rail_step=0,
                rail_span=0,
                left_approach=self.left_approach,
                ref_joints=None,
            )
            if C == 2:
                joint_list.append(J)
            else:
                raise RecipeError(f"vibrate: no IK solution for offset {p[:3]} at the current pose (code {C})")

        if primitive == "cmove":
            if len(joint_list) != 2:
                raise RecipeError(f"vibrate(primitive='cmove'): the pattern is [middle, end], "
                                  f"two offsets — got {len(joint_list)}")
            # The circle is drawn at the FLANGE: tool frame all zeros,
            # explicitly — the pattern is a flange pattern (user
            # decision, 2026-09-18), nothing is read from the held tool.
            self._move(rt, "cmove", [joint_list[0], joint_list[1]], "turn", (vel, accel, jerk),
                       turn=int(cnt), space=1)
            self._move(rt, "jmove", current_joint, "turn", (vel, accel, jerk))
            return True
        if primitive != "jmove":
            raise RecipeError(f"vibrate: primitive must be 'jmove', 'cmove' or 'rail', got {primitive!r}")
        joint_list = cnt * joint_list
        joint_list.append(current_joint)
        for J in joint_list:
            self._move(rt, "jmove", J, "turn", (vel, accel, jerk))
        return True

    def park(self, joint, has_motion_plan=None, motion_plan_kwargs={}, **kwargs):
        """Move the robot to a known ``joint`` configuration — typically the
        safe parking pose, invoked from a ``trigger="park"`` Action.

        Uses :py:meth:`_execute_motion_planned` so the move honors
        :pyattr:`speed_factor`, dispatches to ``core.motion_plan`` +
        ``rt.smove`` when planning is on (collision-aware), and falls
        back to a plain ``rt.jmove`` otherwise. A ``rt.checkpoint()`` is
        issued first so the operator can still Pause / Resume on the
        way to the park pose. The motion uses ``self.jmove_vaj`` scaled
        by ``self.speed_factor``.

        Args:
            joint: Target joint vector (degrees). May be shorter than
                the robot's full joint vector — the missing trailing
                entries are filled from ``core._live_joints()``
                (where the robot was sent) so the auxiliary axes (rail,
                second rail, …) stay put. Same pattern as
                :py:meth:`rotate`, which overrides a single index.
            has_motion_plan: If ``True``, plan a collision-free path
                via ``core.motion_plan``; if ``False``, a single
                ``jmove``. If ``None`` (default), follows
                ``core.has_motion_plan``.
            motion_plan_kwargs: Forwarded to ``core.motion_plan``
                (padding, gravity_vec, etc.) when planning is on.

        Example:
            >>> rcp["robot"].park(joint=[0, 0, 90, 0, 90, 0])     # 6 joints — aux axes unchanged
            >>> rcp["robot"].park(joint=PARK_JOINTS, has_motion_plan=True,
            ...                   motion_plan_kwargs={"padding": 30})
        """
        self._wire_verb("park")
        rt = self.rt

        if has_motion_plan is None:
            has_motion_plan = (self.has_motion_plan if self.has_motion_plan is not None
                               else self.core.has_motion_plan)

        # Overlay the caller's target onto the live joints so a partial
        # vector (e.g. just the 6 robot joints) leaves the auxiliary
        # axes — rail position, second rail, etc — where they are. Same
        # idea as ``rotate`` keeping the rest of the pose before
        # overriding a single index — where the robot was sent
        # (core._live_joints), not the encoder reading.
        target = list(self._cur_joints())
        target[:len(joint)] = list(joint)
        # Infinite-wrist robots reach the park roll via the nearest
        # equivalent — a wound wrist parks where it is, mod 360.
        target[5] = self.core.unwrap_j5(target[5])

        vaj_map = {
            "jmove": self.jmove_vaj,
            "lmove": self.lmove_vaj,
        }

        rt.checkpoint()
        self._hop(lambda: self._execute_motion_planned(
            rt, target, vaj_map,
            use_planning=has_motion_plan,
            motion_plan_kwargs=motion_plan_kwargs,
        ), target, motion_plan_kwargs)
        return True

    def _dip_solve(self, anchor, solid_name, component, tool_z, j5_override,
                   axis_tol, verb, **kwargs):
        """Shared solve + contract check for immerse/retract.

        Returns (J, tool_pose): the joint target that puts the held
        tool's TIP at ``tool_z`` relative to the load-height reference
        over ``anchor``, and the tool pose the lmove must carry.

        THE AXIS CONTRACT: the tip must already be on the target's
        vertical axis — within ``axis_tol`` mm laterally, frontier-
        aware (a deferred motion's endpoint counts as where we are).
        A dip from off-axis is an approach/setup error, and executing
        it would drag the tip diagonally through the vessel — so it
        raises LOUDLY instead. (Bench: the IK rail-baseline bug put a
        hover 25 mm off axis; this check turns that class of fault
        into an error message instead of bent hardware.)"""
        prm = self.pick_setting(
            anchor, solid_name,
            component=component, actions=[], approach=False, exit=False,
            attachment=False, trigger_io=False,
            tool_tcp_z_offset=tool_z, tool_tip_z_offset=tool_z,
            **kwargs,
        )
        if not prm:
            raise RecipeError(f"{verb} failed — could not compute parameters")
        J = self._solve_ik(prm["target_solid"], prm["target_anchor"],
                           prm["contact"], prm["approach_tool"], j5_override)

        cur = [float(v) for v in self._cur_joints()]
        kin = self.core.dorna.kinematic
        kin.set_tcp_xyzabc([0, 0, 0, 0, 0, 0])
        pc = kin.fw(cur[:6])
        pt = kin.fw([float(v) for v in J[:6]])
        dx = float(pt[0]) - float(pc[0])
        dy = float(pt[1]) - float(pc[1])
        if self.core.has_rail:
            aux = self.core.rail_cfg["axis"]
            dx += float(J[aux]) - cur[aux]
        lat = (dx * dx + dy * dy) ** 0.5
        if lat > axis_tol:
            raise RecipeError(
                f"{verb} refused: the tip is {lat:.1f} mm off the target's "
                f"vertical axis (tolerance {axis_tol}) — position with "
                f"above(anchor, padding=...) first; {verb} only moves "
                f"straight along the axis")

        tp = [0, 0, 0, 0, 0, 0]
        tool = prm["approach_tool"]
        if tool.get("solid") and tool.get("anchor"):
            tp = tool["solid"].pose(anchor=tool["anchor"],
                                    in_frame=self.core.robot_flange,
                                    offset=tool["offset"])
        return J, [float(v) for v in tp]

    @staticmethod
    def _dip_reject_dead_kwargs(verb, kwargs):
        """The 2026-08 redesign: immerse/retract are pure single-motion
        dip verbs. Fail LOUD on the retired parameters so an un-migrated
        caller gets a migration message, never a silently different
        motion."""
        for dead in ("padding", "approach", "hover"):
            if dead in kwargs:
                raise RecipeError(
                    f"{verb}() no longer takes {dead!r} — approach with "
                    f"above(anchor, padding=...) (padding measured from the "
                    f"payload top to the tool tip), then {verb}(dist=...) "
                    f"moves ONLY straight along the axis")

    def immerse(self, dist=0, anchor="place", solid_name="body", component=None,
                vaj=None, axis_tol=5.0, fuse=False, **kwargs):
        """Put the held tool's TIP exactly ``dist`` mm BELOW the top of
        the payload at ``anchor`` — ONE straight vertical lmove, at the
        dip speed, executed NOW.

        ``dist`` is measured from the payload TOP: 0 = tip at the top,
        positive = into the vessel, negative = above it. Nothing else
        moves the reference — no padding, no hover, no stacking.

        THE DIVE IS ALL THIS VERB DOES. Getting over the target is the
        approach verb's job — ``above(anchor, padding=...)`` (planned
        travel, fused, padding measured from the same payload top to
        the same tip). Staging is the caller's composition::

            site.above("A1", padding=50)   # planned hover, 50 over the top
            site.immerse(dist=-2)          # slow straight leg to 2 over
            site.immerse(dist=50)          # slow straight leg to depth

        Every call is one motion; there are no hidden stops.

        The dive executes IMMEDIATELY — never deferred: a process
        motion must be at its pose before the next device call runs
        (the pump doses where the needle actually is, not where a held
        tail says it will be).

        CONTRACT: the tip must already be on the target's vertical
        axis (within ``axis_tol`` mm) — see ``_dip_solve``.

        ``vaj`` ([vel, accel, jerk], sf-scaled like every other motion)
        applies to THIS leg only when given; unset, the leg runs at the
        recipe's ``lmove_vaj`` like any other lmove. A tool with
        ``lock_j5`` gets the wrist roll pinned; ``approach_j5=``
        overrides per call.
        """
        self._dip_reject_dead_kwargs("immerse", kwargs)
        # ``fuse`` is accepted so the dip verbs take the same argument,
        # but a dive has only one honest value. Deferring it would leave
        # the needle at the hover while the pump doses, so True is
        # REFUSED rather than silently ignored — the one thing worse
        # than a missing knob is one that does nothing.
        if fuse:
            raise RecipeError(
                "immerse(fuse=True): a dive is never deferred — the pump "
                "doses where the needle IS, so holding it would dose at the "
                "hover. Omit it, or pass fuse=False; retract() is the dip "
                "verb that may defer.")
        lock = self._tool_lock_j5()
        j5 = kwargs.pop("approach_j5", lock)
        _, _, height_load = self._get_tool_and_load_height()
        J, tp = self._dip_solve(anchor, solid_name, component,
                                height_load - dist, j5, axis_tol,
                                "immerse", **kwargs)
        vel, accel, jerk = self.scaled_vaj(vaj if vaj is not None else self.lmove_vaj)
        self._move(self.rt, "lmove", J, "dive", (vel, accel, jerk), tool_pose=tp)
        return True

    def retract(self, dist=0, anchor="place", solid_name="body", component=None,
                vaj=None, axis_tol=5.0, fuse=False, **kwargs):
        """Put the held tool's TIP exactly ``dist`` mm ABOVE the top of
        the payload at ``anchor`` — the mirror of ``immerse``: ONE
        straight vertical lmove up, at the dip speed.

        Same reference as ``immerse`` and ``above``: the payload top,
        to the tool tip. ``retract(dist=D)`` after ``above(padding=D)``
        entries lands the exit exactly at the entry hover height.

        Unlike the dive, the lift MAY be deferred (fuse): its endpoint
        is a pure travel start, so under replay fusion a proven seam
        rides into the next verb's travel instead of stopping — the
        existing direct-hop machinery (``_tail_deposit_lift``). Nothing
        observable happens between a lift and the next motion, so the
        hold is safe by construction.

        ``fuse`` is FALSE BY DEFAULT, and the recipe's own ``fuse``
        flag does not reach here: a dip verb is a PROCESS motion, and
        the straight line out of a vessel is the shape the verb draws.
        A deferred lift is redrawn as part of the next travel's
        primitive — one spline through those knots — so it bows out of
        the vessel instead. Pass ``fuse=True`` at the call to offer
        this one lift to the next motion, where that bow is known to
        be harmless and the stop is worth saving.

        CONTRACT: same axis check as ``immerse`` — pulling out of a
        vessel from off-axis is refused loudly.
        """
        self._dip_reject_dead_kwargs("retract", kwargs)
        lock = self._tool_lock_j5()
        j5 = kwargs.pop("approach_j5", lock)
        _, _, height_load = self._get_tool_and_load_height()
        J, tp = self._dip_solve(anchor, solid_name, component,
                                height_load + dist, j5, axis_tol,
                                "retract", **kwargs)
        vel, accel, jerk = self.scaled_vaj(vaj if vaj is not None else self.lmove_vaj)
        rt = self.rt
        if fuse and rt._is_workflow_thread():
            self._tail_deposit_lift(
                rt, J, (vel, accel, jerk),
                owner=f"{type(self).__name__} direct hop", tool_pose=tp)
            return True
        self._move(rt, "lmove", J, "lift", (vel, accel, jerk), tool_pose=tp)
        return True

    # ── Calibration ─────────────────────────────────────────────────────────

    def _resolve_calibration_targets(self, calibration_targets):
        """Resolve the calibration target spec to a flat list of clb anchors.

        None -> auto-detect every ``clb_`` anchor on the component, on
        EVERY solid — calibration features can live on a sub-solid
        (shaker_4slot's are on ``rotating``).
        str  -> that single anchor.
        list -> that list, used as-is.
        """
        if calibration_targets is None:
            found = []
            for sol in self.component.assembly.values():
                found += [a for a in sol.anchors
                          if a.startswith("clb_") and a not in found]
            return found
        if isinstance(calibration_targets, str):
            return [calibration_targets]
        return list(calibration_targets)

    def calibrate(self, calibration_targets, tool_anchor, mode, yaws=1, retreat=None):
        """Probe-calibrate ``calibration_targets`` (clb anchor name or list).

        tool_anchor: the probe's production yaw (``tcp_<deg>``).
        mode: "precise" (3-pocket jig, an off-axis vertical probe such as
            probe_vertical_offset_22_5 / _50) or "simple".
        yaws: precise mode only. 1 (default) = the production yaw only, no
            j5. More (4 = every 90°, the production yaw last) probes each
            anchor at that many yaws evenly spaced from ``tool_anchor`` and
            stores the yaw-averaged pose plus the measured wrist (j5)
            correction — set it explicitly for an off-axis vertical probe
            (tool racks). A probe without a ``tcp_<deg>`` family (the
            sideways probe_horizontal) is an error with yaws > 1.
        retreat: offsets ``[x, y, z]`` in the clb anchor's frame, driven
            after each yaw (e.g. up off the jig, out of a tool rack's open
            front) so the wrist turns clear of the station. None = turn at
            the staging point above the anchor.
        See docs/calibration-guide.md.
        """
        if self.core.current_tool() is None:
            raise RecipeError("no probe tool attached to the robot")
        if calibration_targets is None:
            raise RecipeError(
                "calibrate() requires explicit calibration_targets "
                "(a clb anchor name or list) — auto-detect is disabled"
            )
        if mode not in ("precise", "simple"):
            raise RecipeError(f"calibrate() mode must be 'precise' or 'simple', got {mode!r}")

        targets = self._resolve_calibration_targets(calibration_targets)

        pc = ProbeCalibration(self, tool_anchor=tool_anchor, mode=mode, yaws=yaws, retreat=retreat)
        for anchor in targets:
            # ProbeCalibration owns the whole approach: its gross staging move
            # uses the probe tool's tcp-anchor orientation, unlike above()
            # which is hardcoded tool-down and wrong for a sideways rod.
            pc.calibrate_clb_anchor(anchor)
        return True