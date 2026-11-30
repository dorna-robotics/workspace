"""Probe-tool calibration — recipe-driven.

Driven by `Recipe.calibrate()`: `ProbeCalibration(recipe)` reads
core / component, the IK params, the frozen `ref_joints` and the
`calibration_name` off the recipe — nothing is passed or re-derived
separately.

The tool->pocket orientation is intrinsic to the mounted probe tool: it
lives in the probe component's `tcp` anchor (its abc encodes how the rod
meets the pocket), so IK solves straight to tcp and a new probe geometry
needs no edit here.

Two modes, selected by `Recipe.calibrate(mode=...)`:

* "precise" — for each `clb_*` anchor it probes three fixed pockets:
  `place1` / `place2` (the two side pockets) give a rough XY plus Z and the
  floor tilt (ABC); `place3` (the small centre pocket) gives the precise XY.
  The three are fused into one measured pose, mapped back to the clb anchor
  (the jig sits flat on it; the pocket floor is 6 mm above), and stored as a
  single raw/corrected calibration point.

* "simple" — uses `probe_vertical_50` on ONE pocket of the same calibration
  block, mounted ON the clb hole (that pocket's shoulder screw in the hole), so
  the pocket centre is over the anchor and its floor SIMPLE_POCKET_FLOOR_Z up. It probes
  XY only (2-step axis + ±45° diagonal wall touches, LSQ circle-fit centre),
  takes Z from a straight-down floor drop after the last two wall touches
  (averaged), and matches abc exactly to the raw anchor (no tilt measured).

Either way, one raw/corrected point per anchor is stored under the recipe's
`calibration_name`. Production's `interpolate()` corrects pick/place poses
from those points.

Motion split:
  * gross travel above each clb anchor is the recipe's job (`recipe.above`).
  * in-pocket fine motions + probing + the math live here.
Every IK uses the recipe's frozen `ref_joints` and IK params, so the wrist
branch we calibrate is the one production reaches at pick/place time.

Simulation is owned by the robot controller and the probe-tool component
(`Probe.probe`); the only sim awareness here is reading
`core._simulation_mode` to pick the animated (no-IO) path.
"""

import math
import time

import numpy as np

import dorna2.pose as dorna_pose


class ProbeCalibration:
    # ── pocket geometry ────────────────────────────────────────────────
    POCKET_DIAMETER        = 20.0   # mm
    APPROACH_CLEARANCE     = 50.0   # mm above pocket
    GROSS_PADDING          = 50.0   # mm above the part's top for the gross staging approach
    POCKET_ENTRY_CLEARANCE = 10.0   # mm above pocket opening for initial floor find
    WALL_PROBE_DEPTH       = 4.0    # mm above the (ball-centre) floor find for
                                    # wall probes -> ball centre 2 mm below the
                                    # 6 mm rim (1 mm floor-find + 3 - 6 = -2)
    NUM_FLOOR_PROBES       = 6      # floor touches around fitted XY centre
    BOTTOM_PROBE_RADIUS    = 7.5    # mm from pocket centre for floor probes

    # Fixed jig pockets, as constant offsets in the clb-anchor frame. The
    # jig sits flat on the anchor (zero gap), so the anchor is at z=0 and
    # each pocket floor is 6 mm above it (calibration_block: 50 x 25 x 12, two
    # Ø20 pockets 6 deep with a shoulder screw in each centre, a Ø4 centre hole).
    # ±12.5 mm in X from the jig
    # geometry — edit here if the jig changes.
    POCKET_OFFSETS = {
        "place1": [ 12.5, 0.0, 6.0, 0, 0, 0],
        "place2": [-12.5, 0.0, 6.0, 0, 0, 0],
        "place3": [  0.0, 0.0, 6.0, 0, 0, 0],
    }

    # ── probe search ───────────────────────────────────────────────────
    # Walls + the initial floor find are single-step (one IO-monitored move).
    # The 6-point floor pattern stays two-step (coarse -> back off -> fine) so
    # the Z/tilt plane fit isn't biased by step-1 overshoot.
    SEARCH_STEP_1      = 21.0   # mm — single probe / two-step coarse search
    STEP_1_BACKOFF     = 3.0    # mm — two-step: back off after step-1 trigger
    SEARCH_STEP_2      = 5.0    # mm — two-step: second-pass search distance
    PROBE_VEL          = 2.0    # mm/s
    PROBE_RETRACT_DIST = 5.0    # mm between wall probes

    # Probe tip-ball radius. The tcp is the CENTRE of the tip ball, so a floor
    # (axial) touch records the centre one radius ABOVE the real surface —
    # compensated on the floor result along the fitted normal. Wall touches need
    # NO compensation: their radial offset cancels in the pocket centre, and the
    # tilt/abc is unaffected (the ball-centre plane is parallel to the surface).
    # Must match the ball on the mounted probe (probe_vertical_70 tcp = tip - r).
    BALL_RADIUS = 1.0

    # ── simple mode (probe_vertical_50, one pocket of the block) ──────────
    # probe_vertical_50 has the same 1 mm tip ball (BALL_RADIUS; tcp = the ball
    # centre): a floor touch records the centre one radius above the floor —
    # compensated — and a wall touch the centre one radius in from the wall, a
    # constant radial offset that cancels in the circle-fit centre. Simple mode
    # uses one POCKET_DIAMETER pocket per anchor (no place1/2/3 sub-pockets); its
    # floor sits SIMPLE_POCKET_FLOOR_Z above the clb anchor, and
    # _calibrate_clb_anchor_simple back-maps floor -> anchor.
    # Height of the large pocket's floor above the clb anchor (the jig rests on
    # the anchor plane; the floor is milled this far up). We probe the floor, so
    # the stored point is mapped down the anchor's local +Z by this much to land
    # on the anchor. Matches the precise POCKET_OFFSETS z today, but kept
    # separate so the large pocket's depth can be tuned on its own.
    SIMPLE_POCKET_FLOOR_Z = 6.0   # mm
    SIMPLE_WALL_Z_RETRACT = 2.0   # mm — back off the wall before the floor drop
    # The last N wall touches each add a straight-down floor drop; their Z is
    # averaged for the pocket-floor Z. abc is taken from the raw anchor (no tilt).
    SIMPLE_Z_FROM_LAST_N  = 2

    # ── small-pocket diagonal probes + LSQ centre ──────────────────────
    # After the axis 4-touch gives a rough centre, drop onto it and add 4
    # diagonal wall touches (±45°). Then least-squares circle-fit ALL touches
    # (axis + diagonal, 8 points evenly spread) for the centre — LSQ finds the
    # centre from points anywhere on the wall, so the probes needn't be
    # through-centre, and the angular coverage beats the diametric-pair midpoint.
    SMALL_POCKET_DIAGONALS = True

    # ── small-pocket ABC-corrected probing ─────────────────────────────
    # place3 only: tilt the ROD to the measured pocket axis (rough_place3's
    # abc) so it enters square to the tilted wall, instead of probing nominal-
    # vertical while merely stepping along tilted directions. The side pockets
    # (place1/place2) MUST stay nominal — they are what measure the tilt.
    SMALL_POCKET_ABC_PROBE = True

    # ── inter-probe motion ─────────────────────────────────────────────
    # vel is chosen per move; accel/jerk come in two fixed profiles.
    VEL_FAST     = 200
    VEL_MEDIUM   = 50
    VEL_APPROACH = 5
    VEL_RETRACT  = 3                    # default for short relative retracts/backoffs
    MOVE_ACCEL, MOVE_JERK = 500, 3000   # normal point-to-point jmoves
    FINE_ACCEL, FINE_JERK = 50, 500     # short retract / backoff / probe contact

    # ── tool ───────────────────────────────────────────────────────────
    # IK solves to the probe's tcp_0 by default; the tool->pocket orientation is
    # baked into that anchor's abc on the probe component. Override per run via
    # calibrate(tool_anchor=…) to probe at a different yaw (tcp_45 / tcp_90 / …).
    TOOL_ANCHOR = "tcp_0"

    def __init__(self, recipe, tool_anchor=None, mode="precise"):
        # Everything comes off the recipe — no separate core / component /
        # IK args. The recipe already froze ref_joints once in
        # Recipe.__init__, and its calibration_name embeds the IK config.
        # tool_anchor picks which tcp anchor IK solves to — the default "tcp_0",
        # or a yaw variant like "tcp_90" (see probe_vertical_70's tcp_<deg>).
        if mode not in ("precise", "simple"):
            raise ValueError(f"mode must be 'precise' or 'simple', got {mode!r}")
        self.mode = mode
        if tool_anchor is not None:
            self.TOOL_ANCHOR = tool_anchor
        self.recipe            = recipe
        self.core              = recipe.core
        self.component         = recipe.component
        self.calibration_name  = recipe.calibration_name

        # IK params (single set, used for every IK in this run).
        self.base_distance = recipe.base_distance
        self.rail_step     = recipe.rail_step
        self.rail_span     = recipe.rail_span
        self.left_approach = recipe.left_approach
        self.ref_joints    = recipe.ref_joints
        # how high the rod parks above each pocket (recipe-configurable).
        self.approach_clearance = getattr(recipe, "approach_clearance", self.APPROACH_CLEARANCE)

        # Optional local abc offset applied to the probe IK target orientation,
        # i.e. tilt the rod off its nominal tcp anchor. None = position-only
        # (nominal rod). Set transiently during place3 to probe with the
        # measured pocket tilt (see _calibrate_small_pocket / SMALL_POCKET_ABC_PROBE).
        self._probe_orient_abc = None

        # The assembly solid carrying the clb anchor currently being probed,
        # set by calibrate_clb_anchor. None until then -> _body() falls back
        # to "body", which is what every single-solid component wants.
        self._solid = None

    # ── helpers ───────────────────────────────────────────────────────
    @property
    def rt(self):
        return self.recipe.rt

    @property
    def _sim_mode(self):
        return bool(getattr(self.core, "_simulation_mode", False))

    def _tool(self):
        """The probe tool currently mounted (resolved via the recipe)."""
        return self.core.current_tool()
    
    def _body(self):
        """The solid carrying the clb anchor being probed."""
        return self._solid if self._solid is not None else self.component.assembly["body"]

    def _solid_for(self, clb_anchor):
        """Find which assembly solid owns `clb_anchor`.

        Scans every solid rather than assuming "body": a component can put
        its calibration features on a sub-solid — shaker_4slot's two clb
        holes are on `rotating`, the head the gripper actually works on.
        "body" wins a tie, so single-solid components are unaffected.
        """
        body = self.component.assembly.get("body")
        if body is not None and clb_anchor in body.anchors:
            return body
        for sol in self.component.assembly.values():
            if clb_anchor in sol.anchors:
                return sol
        raise ValueError(
            f"{self.component.name}: no assembly solid carries anchor "
            f"{clb_anchor!r} (looked in {list(self.component.assembly)})")

    def _part_clearance(self):
        """Vertical extent of the part (top anchor above its place plane).
        Mirrors Recipe.above()'s height_container so the gross staging
        approach clears the part. 0 if the part has no top/place anchors."""
        body = self._body()
        if "top" in body.anchors and "place" in body.anchors:
            return abs(dorna_pose.transform_pose(
                [0, 0, 0, 0, 0, 0],
                from_frame=body.pose("top"), to_frame=body.pose("place"),
            )[2])
        return 0.0

    def _gross_approach(self, clb_anchor):
        """Stage the rod clear of the part, above the clb anchor, ALREADY
        oriented for the probe tool. Replaces Recipe.above() for
        calibration: above() bakes in a tool-down orientation that is
        correct for the vertical rod but wrong for the sideways one —
        this uses the same tcp-anchor orientation as the probing motions,
        so gross approach and probe agree for every tool.

        The staging point is `_part_clearance + GROSS_PADDING` out along the
        anchor's approach axis (up for a top-facing part, sideways for a
        shelf), matching above()'s height_container + padding."""
        center_w = self._body().pose(anchor=clb_anchor)
        entry_dir = -np.array(dorna_pose.abc_to_rmat(center_w[3:6]))[:, 2]
        clearance = self._part_clearance() + self.GROSS_PADDING
        gross_pt = np.array(center_w[:3]) - clearance * entry_dir
        return self._jmove_to(gross_pt, clb_anchor, vel=self.VEL_FAST)

    def _frames(self, clb_anchor, pocket):
        """Return (center_w, place_w, entry_dir, wall_1, wall_2) for a
        pocket at the given clb anchor.

        center_w is the clb anchor's world pose (the reference for the
        rod-down axis); place_w is the pocket floor pose (anchor + the
        fixed POCKET_OFFSETS). entry_dir = -R[:,2] (rod descends down the
        anchor's local -Z); wall_1 / wall_2 = R[:,0] / R[:,1]. All axes
        derive from the anchor's pose, so a tilted workpiece gives tilted
        probe directions automatically."""
        body = self._body()
        center_w = body.pose(anchor=clb_anchor)
        place_w  = body.pose(anchor=clb_anchor, offset=self.POCKET_OFFSETS[pocket])
        R = np.array(dorna_pose.abc_to_rmat(center_w[3:6]))
        return center_w, place_w, -R[:, 2], R[:, 0], R[:, 1]

    # ── IK + jmoves ────────────────────────────────────────────────────
    def _ik_to_world(self, world_xyz, clb_anchor):
        """IK so the tool's TOOL_ANCHOR lands at `world_xyz`. Always seeds with
        the recipe's frozen ref_joints — ref is NEVER modified here. Passes the
        recipe's base_distance so IK solves the rail for each target (rail free
        to move, matching production)."""
        tool = self._tool()
        if tool is None:
            return None, 0
        tool_solid = tool.assembly[next(iter(tool.assembly))]

        body = self._body()
        center_w = body.pose(anchor=clb_anchor)
        R_c = np.array(dorna_pose.abc_to_rmat(center_w[3:6]))
        delta_local = R_c.T @ (np.array(world_xyz) - np.array(center_w[:3]))
        # Orientation is normally baked into the tool's tcp anchor (its abc
        # encodes the rod->pocket approach), so the target offset is
        # position-only. When _probe_orient_abc is set, apply it as a local
        # rotation of the target frame — tilting the rod off nominal (used to
        # probe place3 square to the measured pocket tilt).
        orient = self._probe_orient_abc or [0.0, 0.0, 0.0]
        offset = [float(delta_local[0]), float(delta_local[1]), float(delta_local[2]),
                  float(orient[0]), float(orient[1]), float(orient[2])]

        J, C = self.core.IK(
            target_solid  = body,
            target_anchor = clb_anchor,
            target_offset = offset,
            tool_solid    = tool_solid,
            tool_anchor   = self.TOOL_ANCHOR,
            tool_offset   = [0, 0, 0, 0, 0, 0],   # no J5 rotation, ever
            base_distance = self.base_distance,
            rail_step     = self.rail_step,
            rail_span     = self.rail_span,
            ref_joints    = self.ref_joints,
            left_approach = self.left_approach,
        )
        if C == 2 and J is not None:
            J = self._near_j5(J)
        return J, C

    def _near_j5(self, J):
        """On the infinite wrist, j5 re-based onto the live j5's NEAREST
        equivalent. IK answers j5 in (-180, 180] and the firmware takes it as
        an ABSOLUTE counter: where the probe works near the ±180 seam (the
        horizontal probe in a hotel), a 1 mm move whose IK lands across the
        seam was a 360° wrist turn — with the rod in a pocket, a crash.
        Every calibration motion is local, so the wrist only ever turns the
        few degrees the move needs. A limited wrist is left alone."""
        if not getattr(self.core, "j5_infinite", False):
            return J
        live = float(self.core._live_joints()[5])
        J = [float(v) for v in J]
        J[5] = live + ((J[5] - live + 180.0) % 360.0 - 180.0)
        return J

    def _jmove_to(self, world_xyz, clb_anchor, vel=None):
        """IK + jmove to a world XYZ via the runtime (pause/stop aware)."""
        if vel is None:
            vel = self.VEL_APPROACH
        J, C = self._ik_to_world(world_xyz, clb_anchor)
        if C != 2 or J is None:
            print(f"    IK failed (C={C}) for jmove to {[round(v, 3) for v in world_xyz]}")
            return False
        self.rt.jmove(joint=J, vel=vel, accel=self.MOVE_ACCEL, jerk=self.MOVE_JERK)
        return True

    def _relative_move(self, world_delta, clb_anchor, vel=None):
        """Relative move by world_delta (3-vector). Reads the current TCP,
        IKs current+delta through our solver (recipe ref_joints + IK
        params), then jmoves to the resolved joints — never a controller
        cartesian rel-move, which would re-IK on the firmware with no
        knowledge of our seed and could pick a different wrist branch."""
        if vel is None:
            vel = self.VEL_RETRACT
        tool = self._tool()
        tool_solid = tool.assembly[next(iter(tool.assembly))]

        if not self._sim_mode:
            # dorna.halt() returns before the controller's reported joint()
            # catches up; settle before reading the TCP or update_pose()
            # IKs against a stale pose.
            time.sleep(0.1)

        self.core._last_joints = None
        self.core.update_pose()
        current = tool_solid.pose(anchor=self.TOOL_ANCHOR, offset=[0, 0, 0, 0, 0, 0])
        target = np.array([float(current[i]) + float(world_delta[i]) for i in range(3)])

        J, C = self._ik_to_world(target, clb_anchor)
        if C != 2 or J is None:
            print(f"    IK failed (C={C}) for relative move "
                  f"by {[round(float(v), 3) for v in world_delta]}")
            return False
        # the FINE profile keeps the short retract/backoff smooth.
        self.rt.jmove(joint=J, vel=vel, accel=self.FINE_ACCEL, jerk=self.FINE_JERK)
        return True

    def _tcp_world(self):
        """Tool TOOL_ANCHOR world pose from the live joints. After a real
        probe + halt + settle the live joints are the trigger joints, so
        this reads back the contact pose."""
        self.core._last_joints = None
        self.core.update_pose()
        tool = self._tool()
        tool_solid = tool.assembly[next(iter(tool.assembly))]
        return list(tool_solid.pose(anchor=self.TOOL_ANCHOR, offset=[0, 0, 0, 0, 0, 0]))

    # ── probe ──────────────────────────────────────────────────────────
    def _probe_step(self, direction_unit, distance, vel, clb_anchor,
                    expected_trigger=None, step_label="", timeout=None):
        """One IO-monitored probe move. Returns the trigger world XYZ, or
        None on timeout.

        Real: pre-IK the destination so the lmove endpoint pins the wrist
        branch + rail, then delegate the contact move + IO + halt to the
        probe-tool component (Probe.probe). Sim: no IO, so we
        animate toward `expected_trigger` (capped at `distance`) with the
        same relative-move primitive and report it as the touch."""
        tool = self._tool()
        tool_solid = tool.assembly[next(iter(tool.assembly))]

        if not tool.probe_ready():
            print(f"    probe not ready (input not at safe value) — skipping {step_label}")
            return None

        if self._sim_mode:
            if expected_trigger is None:
                return None
            expected_trigger = np.asarray(expected_trigger, dtype=float)
            self.core._last_joints = None
            self.core.update_pose()
            current = np.array(
                tool_solid.pose(anchor=self.TOOL_ANCHOR, offset=[0, 0, 0, 0, 0, 0])[:3],
                dtype=float,
            )
            dirv = np.array(direction_unit[:3], dtype=float)
            dist_to_expected = float(np.dot(expected_trigger - current, dirv))
            if 0 < dist_to_expected <= distance:
                delta = dirv * dist_to_expected
                triggered = True
            else:
                delta = dirv * float(distance)
                triggered = False
            self._relative_move(delta, clb_anchor, vel=vel)
            if not triggered:
                return None
            return expected_trigger

        # real — pre-IK then hand off the contact move to the tool
        self.core._last_joints = None
        self.core.update_pose()
        current = tool_solid.pose(anchor=self.TOOL_ANCHOR, offset=[0, 0, 0, 0, 0, 0])
        target_xyz = np.array([float(current[i]) + float(direction_unit[i]) * float(distance)
                               for i in range(3)])
        J, C = self._ik_to_world(target_xyz, clb_anchor)
        if C != 2 or J is None:
            print(f"    IK failed (C={C}) for probe step "
                  f"toward {[round(float(v), 3) for v in target_xyz]}")
            return None

        trigger = tool.probe(joint_target=J, expected_world_xyz=target_xyz,
                             vel=vel, accel=self.FINE_ACCEL, jerk=self.FINE_JERK, timeout=timeout)
        if trigger is None:
            print("    probe did not trigger within timeout")
            return None
        time.sleep(0.1)   # settle before reading the trigger pose back
        return np.array(self._tcp_world()[:3], dtype=float)

    def _probe_two_step(self, direction_unit, clb_anchor, expected_trigger=None):
        """step 1 (coarse) → back off → step 2 (fine). Step 2 is recorded.
        Used by the 6-point floor pattern (Z + tilt), where step-1 overshoot
        bias matters; walls and the initial floor find are single-step."""
        tp1 = self._probe_step(direction_unit, self.SEARCH_STEP_1, self.PROBE_VEL,
                               clb_anchor, expected_trigger=expected_trigger, step_label="step1")
        if tp1 is None:
            return None
        back = -np.array(direction_unit[:3]) * self.STEP_1_BACKOFF
        self._relative_move(back, clb_anchor, vel=self.VEL_MEDIUM)
        tp2 = self._probe_step(direction_unit, self.SEARCH_STEP_2, self.PROBE_VEL,
                               clb_anchor, expected_trigger=expected_trigger, step_label="step2")
        return tp2

    def _probe_wall(self, wall_probe_pt, direction_unit, clb_anchor):
        """Wall probe: a single IO-monitored step toward the pocket wall
        (expected hit at the pocket radius along `direction_unit`)."""
        radius = self.POCKET_DIAMETER / 2.0
        expected = np.array(wall_probe_pt) + radius * np.array(direction_unit)
        return self._probe_step(direction_unit, self.SEARCH_STEP_1, self.PROBE_VEL,
                                clb_anchor, expected_trigger=expected, step_label="wall")

    # ── math ───────────────────────────────────────────────────────────
    @staticmethod
    def _fit_plane(pts, frame):
        """Fit a floor plane in the local `frame` = (origin, x, y, z),
        returning (a, b, c, n_world). Passing the pocket's own axes keeps
        the lstsq well-conditioned for any pocket orientation."""
        pts = np.asarray(pts, dtype=float)
        origin = np.asarray(frame[0], dtype=float)
        x_axis = np.asarray(frame[1], dtype=float)
        y_axis = np.asarray(frame[2], dtype=float)
        z_axis = np.asarray(frame[3], dtype=float)
        rel = pts - origin
        A = np.column_stack([rel @ x_axis, rel @ y_axis, np.ones(len(pts))])
        coeff, *_ = np.linalg.lstsq(A, rel @ z_axis, rcond=None)
        a, b, c = float(coeff[0]), float(coeff[1]), float(coeff[2])
        n_local = np.array([-a, -b, 1.0])
        n_local = n_local / np.linalg.norm(n_local)
        n_world = n_local[0] * x_axis + n_local[1] * y_axis + n_local[2] * z_axis
        return a, b, c, n_world / np.linalg.norm(n_world)

    @staticmethod
    def _slerp_abc(abc1, abc2, t=0.5):
        """Blend two ABC orientations on the unit quaternion (shortest arc)."""
        q1 = dorna_pose.rmat_to_quat(dorna_pose.abc_to_rmat(abc1))
        q2 = dorna_pose.rmat_to_quat(dorna_pose.abc_to_rmat(abc2))
        if (q1[0] * q2[0] + q1[1] * q2[1] + q1[2] * q2[2] + q1[3] * q2[3]) < 0:
            q2 = [-q2[0], -q2[1], -q2[2], -q2[3]]
        q = dorna_pose.quat_slerp(q1, q2, t)
        n = (q[0] ** 2 + q[1] ** 2 + q[2] ** 2 + q[3] ** 2) ** 0.5
        q = [v / n for v in q]
        return list(dorna_pose.rmat_to_abc(dorna_pose.quat_to_rmat(q)))

    @staticmethod
    def _abc_from_normal(plane_n, nominal_x):
        """Measured orientation from the floor normal (Z) and the anchor's
        nominal in-plane X. Captures the tilt; yaw stays at nominal."""
        MZ = np.asarray(plane_n, dtype=float)
        MZ = MZ / np.linalg.norm(MZ)
        MX = np.asarray(nominal_x, dtype=float)
        MX = MX - np.dot(MX, MZ) * MZ
        MX = MX / np.linalg.norm(MX)
        MY = np.cross(MZ, MX)
        MY = MY / np.linalg.norm(MY)
        R = np.column_stack([MX, MY, MZ])
        return [float(a) for a in dorna_pose.rmat_to_abc(R)]

    # ── per-pocket measurement (XY walls + A/B/Z floor plane) ──────────
    def _calibrate_pocket(self, clb_anchor, pocket):
        """Probe one side pocket: 4-pair wall touches → XY centre; 6-point
        floor pattern → Z + tilt. Returns the measured world floor point,
        Z and ABC. In-memory only; nothing is written to core.json here."""
        center_w, place_w, entry_dir, wall_1, wall_2 = self._frames(clb_anchor, pocket)
        place_xyz   = np.array(place_w[:3])
        approach_pt = place_xyz - self.approach_clearance * entry_dir
        entry_pt    = place_xyz - self.POCKET_ENTRY_CLEARANCE * entry_dir

        print(f"\n  -- {clb_anchor}.{pocket} --")
        wall_touches, floor_touches = [], []

        # XY phase
        assert self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST),  "approach failed"
        assert self._jmove_to(entry_pt,    clb_anchor, vel=self.VEL_MEDIUM), "entry failed"

        if self._sim_mode:   # the tip ball's centre stops one radius above the floor
            floor_pt = np.array(place_xyz) - self.BALL_RADIUS * entry_dir
        else:
            floor_pt = self._probe_step(entry_dir, self.SEARCH_STEP_1, self.PROBE_VEL,
                                        clb_anchor, step_label="floor_find")
        assert floor_pt is not None, "initial floor find failed"

        wall_probe_pt   = np.array(floor_pt) - self.WALL_PROBE_DEPTH * entry_dir
        # Lift measured along -entry_dir so a tilted pocket lifts up the
        # pocket axis, not up world Z.
        lift_along_axis = self.POCKET_ENTRY_CLEARANCE - self.WALL_PROBE_DEPTH

        def _touch(start_3d, direction, label):
            start_3d = np.asarray(start_3d, dtype=float)
            above_pt = start_3d - lift_along_axis * entry_dir
            assert self._jmove_to(above_pt, clb_anchor, vel=self.VEL_MEDIUM), f"{label} lift failed"
            assert self._jmove_to(start_3d, clb_anchor, vel=self.VEL_MEDIUM), f"{label} descend failed"
            tp = self._probe_wall(start_3d, direction, clb_anchor)
            assert tp is not None, f"{label} probe failed"
            tp = np.array(tp)
            wall_touches.append(tp)
            self._relative_move(-np.array(direction) * self.PROBE_RETRACT_DIST, clb_anchor)
            return tp

        def _pair(start_3d, direction, label):
            tp_pos = _touch(start_3d, +np.array(direction), f"+{label}")
            tp_neg = _touch(start_3d, -np.array(direction), f"-{label}")
            return (tp_pos + tp_neg) / 2.0

        M1 = _pair(wall_probe_pt, wall_1, "wall_1")
        M2 = _pair(M1,            wall_2, "wall_2")
        combined_xy = M2

        # A/B/Z floor pattern
        angles = np.linspace(0.0, 2 * math.pi, self.NUM_FLOOR_PROBES, endpoint=False)
        for i, theta in enumerate(angles):
            offset_3d = self.BOTTOM_PROBE_RADIUS * (math.cos(theta) * wall_1 + math.sin(theta) * wall_2)
            target_3d = combined_xy + offset_3d
            above_pt  = target_3d - lift_along_axis * entry_dir
            assert self._jmove_to(above_pt,  clb_anchor, vel=self.VEL_MEDIUM), f"floor[{i}] lift failed"
            assert self._jmove_to(target_3d, clb_anchor, vel=self.VEL_MEDIUM), f"floor[{i}] descend failed"
            expected_floor = target_3d + self.WALL_PROBE_DEPTH * entry_dir
            fp = self._probe_two_step(entry_dir, clb_anchor, expected_trigger=expected_floor)
            assert fp is not None, f"floor[{i}] probe failed"
            floor_touches.append(fp)

        a_c, b_c, c_c, plane_n = self._fit_plane(
            floor_touches, frame=(place_xyz, wall_1, wall_2, -entry_dir),
        )
        # Evaluate the fitted floor at combined_xy's in-plane coords, then
        # rebuild a world 3D point (works for any pocket orientation).
        rel   = np.asarray(combined_xy)[:3] - np.asarray(place_xyz)
        lx_at = float(rel @ wall_1)
        ly_at = float(rel @ wall_2)
        lz_at = a_c * lx_at + b_c * ly_at + c_c
        world_floor_pt = (np.asarray(place_xyz)
                          + lx_at * np.asarray(wall_1)
                          + ly_at * np.asarray(wall_2)
                          + lz_at * (-np.asarray(entry_dir)))

        # tcp is the tip-ball CENTRE, so a straight-down floor touch sits one
        # ball radius above the real surface, along the floor normal. Shift the
        # fitted floor point back onto the surface. Done along plane_n (not
        # entry_dir) so it stays correct when the floor is tilted; the abc/tilt
        # itself is unchanged — the ball-centre plane is parallel to the floor.
        world_floor_pt = world_floor_pt - self.BALL_RADIUS * np.asarray(plane_n)

        self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST)

        measured_xyz = [float(v) for v in world_floor_pt]
        abc = self._abc_from_normal(plane_n, wall_1)
        print(f"     measured floor: {[round(v, 4) for v in measured_xyz]}")
        return dict(
            pocket=pocket,
            measured_xyz=measured_xyz,
            measured_z=measured_xyz[2],
            abc=abc,
            plane_normal=[float(n) for n in plane_n],
        )

    @staticmethod
    def _fit_circle_center(pts, origin, e1, e2):
        """Least-squares circle centre of `pts` (N world XYZ) in the plane
        spanned by unit axes e1, e2 through `origin`. Projects each point to
        (u, v) plane coords, Kasa-fits a circle, and maps the centre back to
        world. The out-of-plane (depth) component stays at `origin`'s, since
        e1, e2 carry no depth."""
        P  = np.asarray(pts, dtype=float)
        o  = np.asarray(origin, dtype=float)
        e1 = np.asarray(e1, dtype=float)
        e2 = np.asarray(e2, dtype=float)
        u  = (P - o) @ e1
        v  = (P - o) @ e2
        A  = np.column_stack([2.0 * u, 2.0 * v, np.ones_like(u)])
        b  = u ** 2 + v ** 2
        (uc, vc, _), *_ = np.linalg.lstsq(A, b, rcond=None)
        return o + uc * e1 + vc * e2

    # ── small centre pocket (place3) refinement ────────────────────────
    def _calibrate_small_pocket(self, clb_anchor, rough_place3,
                                search_dist=5.0, retract_dist=1.5,
                                below_top=0.5, pre_descent_clearance=5.0,
                                recentre_settle=1.0):
        """4-touch refinement of the tight centre hole, using the rough
        place3 estimate (fused from the two side pockets) so the rod
        descends into the hole instead of onto the surface. Returns the
        precise centre XYZ.

        `rough_place3` is a corrected 6-pose [x,y,z,a,b,c]."""
        R = np.array(dorna_pose.abc_to_rmat(rough_place3[3:6]))
        entry_dir = -R[:, 2]
        wall_1    =  R[:, 0]
        wall_2    =  R[:, 1]
        place_xyz = np.array(rough_place3[:3])
        # jig top is 6 mm above the pocket floor (place3 z=6, top z=12).
        top_xyz   = place_xyz - 6.0 * entry_dir

        approach_pt  = place_xyz - self.approach_clearance * entry_dir
        above_top_pt = top_xyz   - pre_descent_clearance * entry_dir
        # tcp is the tip-ball CENTRE, so this puts the ball centre `below_top`
        # mm under the rim (measured from the centre, not the ball bottom).
        entry_pt     = top_xyz   + below_top * entry_dir
        descent_dist = float(np.linalg.norm(entry_pt - above_top_pt))

        print(f"\n  -- {clb_anchor}.place3 (centre hole) --")
        assert self._jmove_to(approach_pt,  clb_anchor, vel=self.VEL_FAST),  "approach failed"
        assert self._jmove_to(above_top_pt, clb_anchor, vel=self.VEL_MEDIUM), "pre-descent failed"

        if self._sim_mode:
            assert self._jmove_to(entry_pt, clb_anchor, vel=self.PROBE_VEL), "sim descent failed"
        else:
            # IO-monitored descent — a trigger here means the rod hit the
            # tool surface instead of entering the hole (rough estimate off).
            descent_timeout = descent_dist / self.PROBE_VEL + 2.0
            trigger = self._probe_step(entry_dir, descent_dist, self.PROBE_VEL, clb_anchor,
                                       step_label="centre_descent", timeout=descent_timeout)
            if trigger is not None:
                raise RuntimeError(
                    f"probe triggered during descent into the place3 hole at "
                    f"{[round(float(v), 4) for v in trigger]} — rod hit the tool "
                    f"surface instead of the centre hole; the side-pocket estimate "
                    f"is off by more than the hole clearance."
                )

        def _centre_touch(direction, start_pt, label):
            d = np.asarray(direction, dtype=float)
            expected_wall = np.asarray(start_pt, dtype=float) + d * 2.0   # hole radius = 2 mm
            tp = self._probe_step(d, search_dist, self.PROBE_VEL, clb_anchor,
                                  expected_trigger=expected_wall, step_label=f"centre_{label}")
            assert tp is not None, f"{label} probe failed"
            self._relative_move(-d * retract_dist, clb_anchor, vel=self.PROBE_VEL)
            return np.array(tp, dtype=float)

        # pair 1 — wall_1 (X), probed from the rough centre
        x_pos = _centre_touch( wall_1, entry_pt, "+wall_1")
        x_neg = _centre_touch(-wall_1, entry_pt, "-wall_1")
        x_mid = (x_pos + x_neg) / 2.0

        # recentre on the measured X before the wall_2 pair, so the Y probes run
        # through the true centre instead of an X-offset chord (which biases the
        # naive 4-touch average).
        assert self._jmove_to(x_mid, clb_anchor, vel=self.PROBE_VEL), "centre recentre failed"
        time.sleep(recentre_settle)   # let the rod settle at the recentred point before probing Y

        # pair 2 — wall_2 (Y), probed from the X-centred point. Because it runs
        # through x_mid, its midpoint is the true centre in both axes.
        y_pos = _centre_touch( wall_2, x_mid, "+wall_2")
        y_neg = _centre_touch(-wall_2, x_mid, "-wall_2")
        center_xyz = (y_pos + y_neg) / 2.0

        # ── diagonal probes + LSQ circle-fit centre ──
        # The axis 4-touch gives a rough centre; drop onto it and add 4
        # diagonal wall touches (±45° between wall_1/wall_2) for angular
        # coverage, then least-squares circle-fit ALL 8 touches (axis +
        # diagonal). LSQ finds the centre from points anywhere on the wall, so
        # the probes needn't be through-centre.
        final_xyz = center_xyz
        if self.SMALL_POCKET_DIAGONALS:
            inv    = 1.0 / math.sqrt(2.0)
            diag_1 = (wall_1 + wall_2) * inv     #  +45°
            diag_2 = (wall_1 - wall_2) * inv     #  -45°
            assert self._jmove_to(center_xyz, clb_anchor, vel=self.PROBE_VEL), "diagonal recentre failed"
            time.sleep(recentre_settle)
            d1_pos = _centre_touch( diag_1, center_xyz, "+diag_1")
            d1_neg = _centre_touch(-diag_1, center_xyz, "-diag_1")
            d2_pos = _centre_touch( diag_2, center_xyz, "+diag_2")
            d2_neg = _centre_touch(-diag_2, center_xyz, "-diag_2")

            all_touches = [x_pos, x_neg, y_pos, y_neg, d1_pos, d1_neg, d2_pos, d2_neg]
            final_xyz = self._fit_circle_center(all_touches, center_xyz, wall_1, wall_2)
            print(f"     LSQ centre XY: {[round(v, 4) for v in final_xyz.tolist()]}")

        self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST)
        print(f"     axis centre XY: {[round(v, 4) for v in center_xyz.tolist()]}")
        return dict(pocket="place3", measured_xyz=final_xyz.tolist())

    # ── per-anchor entry point ─────────────────────────────────────────
    def calibrate_clb_anchor(self, clb_anchor):
        """Calibrate one clb anchor. In "precise" mode probe its 3 pockets,
        fuse into one measured pose, map it back to the anchor, and store a
        single raw/corrected point under the recipe's calibration_name. In
        "simple" mode probe a single large pocket for XY + floor Z only."""
        self._solid = self._solid_for(clb_anchor)
        if self.mode == "simple":
            return self._calibrate_clb_anchor_simple(clb_anchor)

        print(f"\n{'=' * 70}")
        print(f"=== {self.component.name}.{clb_anchor}  ->  {self.calibration_name} ===")
        print(f"{'=' * 70}")

        # gross staging approach — clear of the part, oriented for the tool
        self._gross_approach(clb_anchor)

        # side pockets → the jig's surface (a world floor point each) + tilt
        p1 = self._calibrate_pocket(clb_anchor, "place1")
        p2 = self._calibrate_pocket(clb_anchor, "place2")

        rough_xyz = (np.array(p1["measured_xyz"][:3]) + np.array(p2["measured_xyz"][:3])) / 2.0
        rough_abc = self._slerp_abc(p1["abc"], p2["abc"])
        rough_place3 = [*(float(v) for v in rough_xyz), *rough_abc]

        # centre pocket → the precise in-plane centre. place3 only: tilt the rod to the measured
        # pocket axis (abc-corrected probing) so it enters square to the tilted
        # wall. Set here and cleared in finally, so it never leaks into the next
        # anchor's nominal side-pocket probes (which must measure the tilt).
        if self.SMALL_POCKET_ABC_PROBE:
            R_nom  = np.array(dorna_pose.abc_to_rmat(self._body().pose(anchor=clb_anchor)[3:6]))
            R_meas = np.array(dorna_pose.abc_to_rmat(rough_place3[3:6]))
            self._probe_orient_abc = [round(float(a), 6) for a in dorna_pose.rmat_to_abc(R_nom.T @ R_meas)]
        try:
            p3 = self._calibrate_small_pocket(clb_anchor, rough_place3)
        finally:
            self._probe_orient_abc = None

        # fuse, in the jig's own frame: the centre pocket's in-plane centre,
        # the side pockets' surface and tilt. The centre pocket's reading sits
        # at its wall-probe height, not on the surface, so it is moved along
        # the measured normal onto the side pockets' plane. (World axes would
        # hold only for a jig facing up: a sideways one — a hotel's — has its
        # depth in world X or Y, and took it from the centre pocket.)
        n = np.array(dorna_pose.abc_to_rmat(rough_abc))[:, 2]
        p3w = np.array(p3["measured_xyz"][:3], dtype=float)
        on_plane = p3w - float(np.dot(p3w - rough_xyz, n)) * n
        measured_place3 = [*(float(v) for v in on_plane), *rough_abc]

        # back-map place3 (offset [0,0,5] from the anchor) to the clb anchor
        oz = self.POCKET_OFFSETS["place3"][2]
        corrected = list(dorna_pose.transform_pose(
            [0, 0, -oz, 0, 0, 0], from_frame=measured_place3, to_frame=[0, 0, 0, 0, 0, 0],
        ))
        raw = list(self._body().pose(anchor=clb_anchor))

        self.core.calibration.add_point(raw, corrected, threshold=1e-3,
                                        dict_name=self.calibration_name)
        print(f"  [{clb_anchor}] raw       = {[round(v, 4) for v in raw]}")
        print(f"  [{clb_anchor}] corrected = {[round(v, 4) for v in corrected]}")
        return dict(clb_anchor=clb_anchor, raw=raw, corrected=corrected)

    # ── simple mode (probe_vertical_50, one pocket of the block) ──────────
    def _calibrate_pocket_simple(self, clb_anchor):
        """Probe ONE pocket whose floor centre is directly above the clb anchor
        (SIMPLE_POCKET_FLOOR_Z, 6 mm up; the caller back-maps to the anchor).

        XY only: 2-step wall touches along the two axes and both ±45°
        diagonals (8 touches), LSQ circle-fit for the centre. Z comes from a
        straight-down floor drop taken after each of the last SIMPLE_Z_FROM_LAST_N
        wall touches (back off SIMPLE_WALL_Z_RETRACT off the wall, probe down,
        record the floor Z, less the tip ball's radius), then averaged. No
        tilt/ABC is measured; the constant radial ball offset cancels in the
        circle-fit centre.

        Returns dict(measured_xyz=[x, y, z]) in world coordinates."""
        body = self._body()
        center_w = body.pose(anchor=clb_anchor)          # anchor == pocket-floor centre
        R = np.array(dorna_pose.abc_to_rmat(center_w[3:6]))
        entry_dir, wall_1, wall_2 = -R[:, 2], R[:, 0], R[:, 1]
        place_xyz = np.array(center_w[:3])

        approach_pt = place_xyz - self.approach_clearance * entry_dir
        entry_pt    = place_xyz - self.POCKET_ENTRY_CLEARANCE * entry_dir

        print(f"\n  -- {clb_anchor} (simple: single large pocket) --")
        assert self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST),  "approach failed"
        assert self._jmove_to(entry_pt,    clb_anchor, vel=self.VEL_MEDIUM), "entry failed"

        # Initial floor find only to seat the wall probes at a fixed depth.
        # where the ball centre stops on the floor (sim's touch point)
        floor_ball = place_xyz - (self.SIMPLE_POCKET_FLOOR_Z + self.BALL_RADIUS) * entry_dir
        if self._sim_mode:
            floor_pt = np.array(floor_ball)
        else:
            floor_pt = self._probe_step(entry_dir, self.SEARCH_STEP_1, self.PROBE_VEL,
                                        clb_anchor, step_label="floor_find")
        assert floor_pt is not None, "initial floor find failed"

        wall_probe_pt   = np.array(floor_pt) - self.WALL_PROBE_DEPTH * entry_dir
        lift_along_axis = self.POCKET_ENTRY_CLEARANCE - self.WALL_PROBE_DEPTH
        wall_radius     = self.POCKET_DIAMETER / 2.0 - self.BALL_RADIUS

        wall_touches, floor_z = [], []

        def _wall_touch(direction, capture_z, label):
            d = np.asarray(direction, dtype=float)
            above_pt = wall_probe_pt - lift_along_axis * entry_dir
            assert self._jmove_to(above_pt,      clb_anchor, vel=self.VEL_MEDIUM), f"{label} lift failed"
            assert self._jmove_to(wall_probe_pt, clb_anchor, vel=self.VEL_MEDIUM), f"{label} descend failed"
            expected_wall = np.asarray(wall_probe_pt, dtype=float) + wall_radius * d
            tp = self._probe_two_step(d, clb_anchor, expected_trigger=expected_wall)
            assert tp is not None, f"{label} wall probe failed"
            tp = np.array(tp, dtype=float)
            wall_touches.append(tp)

            if capture_z:
                # back off the wall along its normal, then drop straight down to
                # the floor and record its Z (the ball centre, less its radius).
                self._relative_move(-d * self.SIMPLE_WALL_Z_RETRACT, clb_anchor)
                expected_floor = None
                if self._sim_mode:
                    cur = np.array(self._tcp_world()[:3])
                    expected_floor = np.array([cur[0], cur[1], floor_ball[2]])
                fp = self._probe_step(entry_dir, self.SEARCH_STEP_1, self.PROBE_VEL, clb_anchor,
                                      expected_trigger=expected_floor, step_label=f"{label}_floor")
                assert fp is not None, f"{label} floor drop failed"
                floor_z.append(float((np.asarray(fp, dtype=float) + self.BALL_RADIUS * entry_dir)[2]))
                # lift clear of the floor before the next jmove.
                self._relative_move(-entry_dir * self.POCKET_ENTRY_CLEARANCE, clb_anchor)
            else:
                self._relative_move(-d * self.PROBE_RETRACT_DIST, clb_anchor)
            return tp

        inv    = 1.0 / math.sqrt(2.0)
        diag_1 = (wall_1 + wall_2) * inv     #  +45°
        diag_2 = (wall_1 - wall_2) * inv     #  -45°
        # 8 wall touches; the last SIMPLE_Z_FROM_LAST_N also drop to the floor.
        probes = [
            ( wall_1, "+wall_1"), (-wall_1, "-wall_1"),
            ( wall_2, "+wall_2"), (-wall_2, "-wall_2"),
            ( diag_1, "+diag_1"), (-diag_1, "-diag_1"),
            ( diag_2, "+diag_2"), (-diag_2, "-diag_2"),
        ]
        z_start = len(probes) - self.SIMPLE_Z_FROM_LAST_N

        # Probe the 4 axis walls first, then RE-CENTRE: circle-fit those touches
        # and shift wall_probe_pt to the rough pocket centre so the ±45° diagonal
        # probes descend about that centre instead of the nominal anchor XY (a
        # large nominal offset would otherwise push a diagonal descent toward a
        # wall). The final fit below still uses all 8 touches. wall_probe_pt is a
        # free var of _wall_touch, so reassigning it here steers the diagonals.
        for i, (direction, label) in enumerate(probes[:4]):
            _wall_touch(direction, capture_z=(i >= z_start), label=label)

        wall_probe_pt = np.asarray(
            self._fit_circle_center(wall_touches, wall_probe_pt, wall_1, wall_2),
            dtype=float,
        )
        print(f"     recentre after axis touches: XY "
              f"{[round(float(v), 4) for v in wall_probe_pt[:2]]}")

        for i, (direction, label) in enumerate(probes[4:], start=4):
            _wall_touch(direction, capture_z=(i >= z_start), label=label)

        center_xy = self._fit_circle_center(wall_touches, place_xyz, wall_1, wall_2)
        measured_z = float(np.mean(floor_z))
        measured_xyz = [float(center_xy[0]), float(center_xy[1]), measured_z]

        self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST)
        print(f"     LSQ centre XY: {[round(v, 4) for v in measured_xyz[:2]]}  "
              f"floor Z (avg of {len(floor_z)}): {round(measured_z, 4)}")
        return dict(measured_xyz=measured_xyz)

    def _calibrate_clb_anchor_simple(self, clb_anchor):
        """Simple-mode calibration of one clb anchor: probe a single large
        pocket for XY (circle fit) + floor Z (avg of the last two wall-touch
        floor drops), keep abc exactly at the raw anchor's, and store one
        raw/corrected point under the recipe's calibration_name."""
        print(f"\n{'=' * 70}")
        print(f"=== {self.component.name}.{clb_anchor}  ->  {self.calibration_name}  (simple) ===")
        print(f"{'=' * 70}")

        # gross staging approach — clear of the part, oriented for the tool
        self._gross_approach(clb_anchor)

        p = self._calibrate_pocket_simple(clb_anchor)

        raw = list(self._body().pose(anchor=clb_anchor))
        # We probed the pocket FLOOR, which sits SIMPLE_POCKET_FLOOR_Z above the
        # clb anchor — the jig rests on the anchor plane and the large pocket's
        # floor is milled that far up. Map the measured floor point back DOWN the
        # anchor's local +Z to the anchor before storing, like precise's place3
        # back-map. abc stays at the raw anchor (simple mode measures no tilt).
        oz = self.SIMPLE_POCKET_FLOOR_Z
        measured_pose = [float(p["measured_xyz"][0]), float(p["measured_xyz"][1]),
                         float(p["measured_xyz"][2]), raw[3], raw[4], raw[5]]
        corrected = list(dorna_pose.transform_pose(
            [0, 0, -oz, 0, 0, 0], from_frame=measured_pose, to_frame=[0, 0, 0, 0, 0, 0],
        ))

        self.core.calibration.add_point(raw, corrected, threshold=1e-3,
                                        dict_name=self.calibration_name)
        print(f"  [{clb_anchor}] raw       = {[round(v, 4) for v in raw]}")
        print(f"  [{clb_anchor}] corrected = {[round(v, 4) for v in corrected]}")
        return dict(clb_anchor=clb_anchor, raw=raw, corrected=corrected)
