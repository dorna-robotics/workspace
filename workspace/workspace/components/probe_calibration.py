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

* "simple" — uses a straight-down probe on the wrist axis (the flat-tipped
  `probe_rod`, or the ball-tipped `probe_vertical_50`) on ONE large pocket whose floor
  centre IS the clb anchor (no place1/2/3 split, no offset back-map). It probes
  XY only (2-step axis + ±45° diagonal wall touches, LSQ circle-fit centre),
  takes Z from a straight-down floor drop after the last two wall touches
  (averaged), and matches abc exactly to the raw anchor (no tilt measured).

Precise mode can probe each anchor at `yaws` probe yaws (default 1; 4 for
a tool rack, the production yaw last) and stores the yaw-averaged pose plus the measured
wrist (j5) correction — the off-axis tip makes a wrist angle error visible
only across yaws (docs/calibration-guide.md §4.1).

Either way, one raw/corrected point per anchor is stored under the recipe's
`calibration_name`. Production's `interpolate()` corrects pick/place poses
from those points, and `Recipe._solve_ik` adds a stored j5 correction.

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
import re
import time

import numpy as np

import dorna2.pose as dorna_pose


class RobotStopped(RuntimeError):
    """A calibration move did not finish (ProbeCalibration._jmove)."""


class ProbeCalibration:
    # ── pocket geometry ────────────────────────────────────────────────
    POCKET_DIAMETER        = 20.0   # mm
    APPROACH_CLEARANCE     = 50.0   # mm above pocket
    GROSS_PADDING          = 50.0   # mm above the part's top for the gross staging approach
    POCKET_ENTRY_CLEARANCE = 10.0   # mm above pocket opening for initial floor find
    WALL_PROBE_DEPTH       = 4.0    # mm above the (ball-centre) floor find for
                                    # wall probes -> ball centre 1 mm below the
                                    # 6 mm rim (1 mm floor-find + 4 - 6 = -1)
    NUM_FLOOR_PROBES       = 6      # floor touches around fitted XY centre
    BOTTOM_PROBE_RADIUS    = 7.5    # mm from pocket centre for floor probes

    # Fixed jig pockets, as constant offsets in the clb-anchor frame. The
    # jig sits flat on the anchor (zero gap), so the anchor is at z=0 and
    # each pocket floor is 6 mm above it; the jig top (every pocket's rim)
    # is 6 mm above the floors, at z=12. ±12.5 mm in X from the jig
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

    # Probe tip-ball radius: the MOUNTED probe's own `ball_radius` (see
    # _ball_radius; every Probe declares it). The tcp is the CENTRE of the tip
    # ball, so a floor (axial) touch records the centre one radius ABOVE the
    # real surface — compensated on the floor result along the surface normal.
    # Wall touches need NO compensation: their radial offset cancels in the
    # pocket centre, and the tilt/abc is unaffected (the ball-centre plane is
    # parallel to the surface). 0 for a flat tip (probe_rod).

    # ── simple mode (single large pocket) ──────────────────────────────
    # probe_rod is a flat-tipped 6 mm cylinder (ball_radius 0); its tcp sits at
    # the centre of the flat bottom, so an axial floor touch records the real
    # floor. A ball-tipped probe (probe_vertical_50) records the ball centre, one
    # ball_radius above it — stepped down like precise mode. A wall touch records
    # the tip axis a constant radius in from the wall, which cancels in the
    # circle-fit centre (ROD_RADIUS only shapes the sim's expected wall contact).
    # Simple mode uses one large POCKET_DIAMETER pocket per
    # anchor (no place1/2/3 sub-pockets); its floor sits SIMPLE_POCKET_FLOOR_Z
    # above the clb anchor, and _calibrate_clb_anchor_simple back-maps floor -> anchor.
    ROD_RADIUS            = 3.0   # mm — 6 mm probe_rod cylinder radius
    # Height of the large pocket's floor above the clb anchor (the jig rests on
    # the anchor plane; the floor is milled this far up). We probe the floor, so
    # the stored point is mapped down the anchor's local +Z by this much to land
    # on the anchor. Its own jig, independent of the precise POCKET_OFFSETS.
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

    def __init__(self, recipe, tool_anchor=None, mode="precise", yaws=1, retreat=None):
        # Everything comes off the recipe — no separate core / component /
        # IK args. The recipe already froze ref_joints once in
        # Recipe.__init__, and its calibration_name embeds the IK config.
        # tool_anchor picks which tcp anchor IK solves to — the default "tcp_0",
        # or a yaw variant like "tcp_90" (see probe_vertical_offset_22_5's tcp_<deg>).
        # yaws / retreat: precise mode's multi-yaw probing (Recipe.calibrate).
        if mode not in ("precise", "simple"):
            raise ValueError(f"mode must be 'precise' or 'simple', got {mode!r}")
        if int(yaws) < 1:
            raise ValueError(f"yaws must be >= 1, got {yaws!r}")
        self.mode = mode
        self.yaws = int(yaws)
        self.retreat = [list(map(float, off))[:3] for off in retreat] if retreat else None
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

    def _ball_radius(self):
        """The mounted probe's tip-ball radius (mm) — the probe declares it."""
        return float(self._tool().ball_radius)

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

        def solve(ref):
            return self.core.IK(
                target_solid  = body,
                target_anchor = clb_anchor,
                target_offset = offset,
                tool_solid    = tool_solid,
                tool_anchor   = self.TOOL_ANCHOR,
                tool_offset   = [0, 0, 0, 0, 0, 0],   # no J5 rotation, ever
                base_distance = self.base_distance,
                rail_step     = self.rail_step,
                rail_span     = self.rail_span,
                ref_joints    = ref,
                left_approach = self.left_approach,
            )
        J, C = solve(self.ref_joints)
        # Near the edge of reach the solution nearest the recipe's ref can be
        # another arm (turned round, elbow over): from where the arm IS, one
        # move must never swing it like that. Solved again seeded with the
        # live joints; _jmove still refuses one that swings too far.
        live = self._live6()
        if J is not None and C == 2 and live is not None and self._swing(J, live) > self.MAX_SWING_DEG:
            seed = list(self.ref_joints) if self.ref_joints is not None else []
            seed = live + [float(v) for v in seed[6:]] if len(seed) > 6 else live
            J2, C2 = solve(seed)
            if J2 is not None and C2 == 2 and self._swing(J2, live) < self._swing(J, live):
                print(f"    IK: the ref's solution swings the arm {self._swing(J, live):.0f} deg; "
                      f"the one nearest the arm's pose: {self._swing(J2, live):.0f} deg")
                J, C = J2, C2
        return J, C

    def _live6(self):
        try:
            live = [float(v) for v in self.core.robot_api.joint()]
        except Exception:                       # noqa: BLE001 — no live joints
            return None
        return live[:6] if len(live) >= 6 else None

    @staticmethod
    def _swing(J, live):
        """The largest turn of the arm (j0..j4) from ``live`` to ``J``."""
        return max(abs(float(a) - float(b)) for a, b in zip(list(J)[:5], live[:5]))

    MAX_SWING_DEG = 150.0     # one move turning a joint of the arm (j0..j4) further: refused

    def _jmove(self, J, vel, accel, jerk):
        """One move of the calibration. On an operator call rt.jmove
        RETURNS a robot fault: stop there — measuring on from a place the
        robot never reached would save a wrong calibration.

        The IK is seeded with the recipe's fixed ref_joints, not where the
        arm is: the wrist (j5) is taken to the turn nearest its live angle
        (the same pose: a probe angle 90 degrees on is +90, never -270),
        and a move that would swing the arm itself further than
        MAX_SWING_DEG at once is refused, not run."""
        J = [float(v) for v in J]
        live = self._live6()
        if live is not None and len(J) >= 6:
            J[5] = live[5] + ((J[5] - live[5] + 180.0) % 360.0 - 180.0)
            swing = self._swing(J, live)
            if swing > self.MAX_SWING_DEG:
                raise RobotStopped(
                    f"The next calibration move would swing the arm {swing:.0f} degrees at once "
                    f"(joints now {[round(v, 1) for v in live[:6]]}, target {[round(v, 1) for v in J[:6]]}): "
                    "not run. Move the arm nearer the point and try again.")
        stat = self.rt.jmove(joint=J, vel=vel, accel=accel, jerk=jerk)
        if isinstance(stat, (int, float)) and stat < 0:
            raise RobotStopped(f"The robot stopped (code {int(stat)}) during the calibration: nothing is saved. "
                               "Clear the alarm, move the probe out by hand and calibrate again.")

    def _jmove_to(self, world_xyz, clb_anchor, vel=None):
        """IK + jmove to a world XYZ via the runtime (pause/stop aware)."""
        if vel is None:
            vel = self.VEL_APPROACH
        J, C = self._ik_to_world(world_xyz, clb_anchor)
        if C != 2 or J is None:
            print(f"    IK failed (C={C}) for jmove to {[round(v, 3) for v in world_xyz]}")
            return False
        self._jmove(J, vel, self.MOVE_ACCEL, self.MOVE_JERK)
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
        self._jmove(J, vel, self.FINE_ACCEL, self.FINE_JERK)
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

    def _tcp_at(self, joints):
        """Tool TOOL_ANCHOR world pose at `joints` (FK through the scene
        tree), then the tree goes back to the live robot."""
        tool = self._tool()
        tool_solid = tool.assembly[next(iter(tool.assembly))]
        self.core.set_tree_joints(joints)
        pose = list(tool_solid.pose(anchor=self.TOOL_ANCHOR, offset=[0, 0, 0, 0, 0, 0]))
        self.core._last_joints = None
        self.core.update_pose()
        return pose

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
        # The contact point is the joints the controller latched when the
        # input fired — never the pose read back after the halt, which
        # includes the travel until the halt landed.
        return np.array(self._tcp_at(trigger)[:3], dtype=float)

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

    # ── per-pocket measurement (XY walls + floor touches) ──────────────
    def _calibrate_pocket(self, clb_anchor, pocket):
        """Probe one side pocket: 4-pair wall touches → XY centre; 6-point
        floor pattern → raw ball-centre floor touches. Returns the centre and
        the touches; calibrate_clb_anchor fits ONE plane through both side
        pockets' touches for Z + tilt. In-memory only."""
        center_w, place_w, entry_dir, wall_1, wall_2 = self._frames(clb_anchor, pocket)
        place_xyz   = np.array(place_w[:3])
        approach_pt = place_xyz - self.approach_clearance * entry_dir
        entry_pt    = place_xyz - self.POCKET_ENTRY_CLEARANCE * entry_dir

        print(f"\n  -- {clb_anchor}.{pocket} --")
        wall_touches, floor_touches = [], []

        # XY phase
        assert self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST),  "approach failed"
        assert self._jmove_to(entry_pt,    clb_anchor, vel=self.VEL_MEDIUM), "entry failed"

        if self._sim_mode:
            floor_pt = np.array(place_xyz)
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

        self._jmove_to(approach_pt, clb_anchor, vel=self.VEL_FAST)

        centre = [float(v) for v in combined_xy]
        print(f"     wall centre: {[round(v, 4) for v in centre]}")
        return dict(
            pocket=pocket,
            centre=centre,
            floor_touches=[[float(v) for v in fp] for fp in floor_touches],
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
        """Calibrate one clb anchor and store ONE raw/corrected point under
        the recipe's calibration_name.

        "simple": probe a single large pocket for XY + floor Z only.
        "precise": probe the 3-pocket jig (_measure_precise). With yaws > 1
        and a probe carrying the tcp_<deg> family it is probed at several
        yaws and the point is the yaw-averaged pose plus the measured wrist
        (j5) correction (_calibrate_clb_anchor_yaws); otherwise at the
        production yaw only, with no j5."""
        self._solid = self._solid_for(clb_anchor)
        if self.mode == "simple":
            return self._calibrate_clb_anchor_simple(clb_anchor)
        yaws = self._yaw_set()
        if len(yaws) > 1:
            return self._calibrate_clb_anchor_yaws(clb_anchor, yaws)

        self._banner(clb_anchor)
        corrected = self._measure_precise(clb_anchor)
        if self.retreat:
            self._leave(clb_anchor)
        raw = list(self._body().pose(anchor=clb_anchor))
        self.core.calibration.add_point(raw, corrected, threshold=1e-3,
                                        dict_name=self.calibration_name)
        print(f"  [{clb_anchor}] raw       = {[round(v, 4) for v in raw]}")
        print(f"  [{clb_anchor}] corrected = {[round(v, 4) for v in corrected]}")
        return dict(clb_anchor=clb_anchor, raw=raw, corrected=corrected)

    def _banner(self, clb_anchor, note=""):
        print(f"\n{'=' * 70}")
        print(f"=== {self.component.name}.{clb_anchor}  ->  {self.calibration_name}{note} ===")
        print(f"{'=' * 70}")

    def _measure_precise(self, clb_anchor):
        """Probe the 3-pocket jig at the current TOOL_ANCHOR and return the
        measured clb-anchor pose [x, y, z, a, b, c]. Nothing is stored."""
        # gross staging approach — clear of the part, oriented for the tool
        self._gross_approach(clb_anchor)

        # side pockets → rough XY + Z + tilt
        p1 = self._calibrate_pocket(clb_anchor, "place1")
        p2 = self._calibrate_pocket(clb_anchor, "place2")

        # Z + tilt from ONE plane through both pockets' 12 floor touches: the
        # pockets sit 25 mm apart, so along wall_1 the fit spans ~40 mm
        # instead of each pocket's 15 mm circle. Both floors are milled at
        # the same height (POCKET_OFFSETS z), so they are one plane.
        _, place3_w, entry_dir, wall_1, wall_2 = self._frames(clb_anchor, "place3")
        origin = np.array(place3_w[:3])
        a_c, b_c, c_c, plane_n = self._fit_plane(
            p1["floor_touches"] + p2["floor_touches"],
            frame=(origin, wall_1, wall_2, -entry_dir),
        )
        # Evaluate the fitted (ball-centre) plane midway between the two
        # pocket centres, then step one ball radius down the normal onto the
        # floor surface — the ball-centre plane is parallel to the floor, so
        # the tilt is unaffected.
        rel = (np.array(p1["centre"]) + np.array(p2["centre"])) / 2.0 - origin
        lx, ly = float(rel @ wall_1), float(rel @ wall_2)
        floor_pt = (origin + lx * wall_1 + ly * wall_2
                    + (a_c * lx + b_c * ly + c_c) * (-entry_dir)
                    - self._ball_radius() * plane_n)
        rough_z   = float(floor_pt[2])
        rough_abc = self._abc_from_normal(plane_n, wall_1)
        rough_place3 = [float(floor_pt[0]), float(floor_pt[1]), rough_z, *rough_abc]
        print(f"     floor (12-touch plane): {[round(float(v), 4) for v in floor_pt]}  "
              f"abc {[round(a, 4) for a in rough_abc]}")

        # centre pocket → precise XY. place3 only: tilt the rod to the measured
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

        # fuse: precise XY from place3, Z + tilt from the side pockets
        measured_place3 = [float(p3["measured_xyz"][0]), float(p3["measured_xyz"][1]),
                           rough_z, *rough_abc]

        # back-map place3 (POCKET_OFFSETS z above the anchor) to the clb anchor
        oz = self.POCKET_OFFSETS["place3"][2]
        return [float(v) for v in dorna_pose.transform_pose(
            [0, 0, -oz, 0, 0, 0], from_frame=measured_place3, to_frame=[0, 0, 0, 0, 0, 0],
        )]

    # ── multi-yaw (precise): true position + wrist (j5) correction ─────
    # The probe tip sits off the wrist axis, so a wrist angle error moves it
    # sideways — and the other way when the probe is turned 180°. Probing at
    # several yaws separates that from where the station really is: the
    # station doesn't move with the yaw, the tip's error turns with it.
    def _yaw_set(self):
        """The yaws to probe, production yaw (TOOL_ANCHOR) LAST: every
        360/yaws degrees of the probe's tcp_<deg> family. [TOOL_ANCHOR] alone
        when yaws == 1. Asking for more yaws than the probe has is an error,
        never a silent fallback: a probe without the tcp_<deg> family (the
        sideways probe_horizontal) or a step it has no anchor for."""
        prod = self.TOOL_ANCHOR
        if self.yaws == 1:
            return [prod]
        tool = self._tool()
        m = re.fullmatch(r"tcp_(-?\d+)", str(prod))
        if m is None:
            raise ValueError(
                f"yaws={self.yaws}: tool anchor {prod!r} is not a tcp_<deg> yaw — "
                f"{getattr(tool, 'type', 'this probe')} can only be probed at one yaw; pass yaws=1")
        anchors = tool.assembly[next(iter(tool.assembly))].anchors if tool is not None else {}
        base, step = int(m.group(1)), 360.0 / self.yaws
        out = []
        for k in range(1, self.yaws):
            d = (base + k * step + 180.0) % 360.0 - 180.0
            name = None
            if abs(d - round(d)) < 1e-6:
                d = int(round(d))
                name = "tcp_180" if d == -180 else f"tcp_{d}"
            if name is None or name not in anchors:
                have = sorted(a for a in anchors if a.startswith("tcp_"))
                raise ValueError(
                    f"yaws={self.yaws}: the probe has no anchor for {base + k * step:g}° "
                    f"(it has {have}) — pick a yaw count its steps divide, e.g. 2 or 4")
            out.append(name)
        return out + [prod]

    def _leave(self, clb_anchor):
        """Clear the station at the current yaw: through `retreat` (offsets in
        the clb anchor's frame), else to the staging point above the anchor."""
        if not self.retreat:
            self._gross_approach(clb_anchor)
            return
        body = self._body()
        for off in self.retreat:
            world = body.pose(anchor=clb_anchor, offset=[*off, 0, 0, 0])[:3]
            assert self._jmove_to(world, clb_anchor, vel=self.VEL_MEDIUM), f"retreat to {off} failed"

    def _lift(self, clb_anchor):
        """Straight out along the anchor's own axis by approach_clearance —
        after a failed yaw, before leaving the station."""
        R = np.array(dorna_pose.abc_to_rmat(self._body().pose(anchor=clb_anchor)[3:6]))
        self._relative_move(R[:, 2] * self.approach_clearance, clb_anchor, vel=self.VEL_MEDIUM)

    def _j5_gradient(self, clb_anchor):
        """At the current yaw, with the tip on the clb anchor: how the tip
        moves per +1° of j5 (g, horizontal, mm/deg) and the tip's direction
        from the wrist axis (u, horizontal unit). Forward kinematics on the
        scene, so no joint-sign convention is assumed. (None, None) if the
        yaw has no IK there."""
        J, C = self._ik_to_world(self._body().pose(anchor=clb_anchor)[:3], clb_anchor)
        if C != 2 or J is None:
            return None, None
        tool = self._tool()
        tsol = tool.assembly[next(iter(tool.assembly))]
        try:
            self.core.set_tree_joints(J)
            tip0 = np.array(tsol.pose(anchor=self.TOOL_ANCHOR)[:3], dtype=float)
            axis = np.array(self.core.robot_flange.pose(anchor="output")[:3], dtype=float)
            J1 = list(J)
            J1[5] = float(J1[5]) + 1.0
            self.core.set_tree_joints(J1)
            tip1 = np.array(tsol.pose(anchor=self.TOOL_ANCHOR)[:3], dtype=float)
        finally:
            self.core._last_joints = None
            self.core.update_pose()
        g = (tip1 - tip0)[:2]
        arm = (tip0 - axis)[:2]
        n = float(np.linalg.norm(arm))
        return g, (arm / n if n > 1e-9 else np.zeros(2))

    def _calibrate_clb_anchor_yaws(self, clb_anchor, yaws):
        """Probe the clb anchor at each yaw (production yaw LAST, leaving the
        station after each) and fit, over the yaws k,

            m_k = T + j5 * g_k - dl * u_k

        T the true XY, j5 the wrist correction (deg, added to j5 after IK),
        dl the probe arm's length error. Stores ONE point: T with the yaws'
        mean Z and tilt, plus j5. A yaw that can't reach or fails is skipped;
        the production yaw must succeed."""
        prod = yaws[-1]
        raw = list(self._body().pose(anchor=clb_anchor))
        rows = []
        try:
            for ta in yaws:
                self.TOOL_ANCHOR = ta
                self._banner(clb_anchor, f"  [{ta}]")
                g, u = self._j5_gradient(clb_anchor)
                if g is None:
                    if ta == prod:
                        raise RuntimeError(f"{clb_anchor}: no IK at the production yaw {ta}")
                    print(f"  {ta}: no IK at {clb_anchor} — skipped")
                    continue
                try:
                    m = self._measure_precise(clb_anchor)
                except RobotStopped:
                    raise                  # not a yaw to skip: the probe still stands in the pocket
                except Exception as ex:
                    if ta == prod:
                        raise
                    print(f"  {ta}: probing failed — skipped ({ex})")
                    self._lift(clb_anchor)
                    m = None
                self._leave(clb_anchor)
                if m is not None:
                    rows.append((ta, g, u, np.array(m, dtype=float)))
        finally:
            self.TOOL_ANCHOR = prod

        M = np.array([m for *_, m in rows])
        observable = len(rows) >= 2 and max(float(np.linalg.norm(g)) for _, g, _, _ in rows) > 1e-3
        if not observable:
            print(f"  note: {len(rows)} yaw(s) finished / tip on the wrist axis — "
                  f"j5 not measured, storing the {'mean' if len(rows) > 1 else 'production'} pose")
            corrected, j5, dl = [float(v) for v in M.mean(axis=0)], None, None
        else:
            A, b = [], []
            for _, g, u, m in rows:
                for ax in (0, 1):
                    A.append([1.0 * (ax == 0), 1.0 * (ax == 1), float(g[ax]), -float(u[ax])])
                    b.append(float(m[ax]))
            (tx, ty, j5, dl), *_ = np.linalg.lstsq(np.array(A), np.array(b), rcond=None)
            j5, dl = float(j5), float(dl)
            corrected = [float(tx), float(ty), *[float(v) for v in M[:, 2:].mean(axis=0)]]

            print(f"\n  {'yaw':9s} {'measured x':>11s} {'measured y':>11s}   {'j5 alone':>8s}   {'resid':>6s}")
            T = np.array(corrected[:2])
            for ta, g, u, m in rows:
                j5_k = float(np.dot(g, m[:2] - T + dl * u) / np.dot(g, g))
                resid = float(np.linalg.norm(m[:2] - (T + j5 * g - dl * u)))
                print(f"  {ta:9s} {m[0]:11.3f} {m[1]:11.3f}   {j5_k:+7.2f}°   {resid:6.3f}")
            print(f"  wrist (j5) correction: {j5:+.3f} deg   probe arm error: {dl:+.3f} mm")

        self.core.calibration.add_point(raw, corrected, threshold=1e-3,
                                        dict_name=self.calibration_name, j5=j5)
        print(f"  [{clb_anchor}] raw       = {[round(v, 4) for v in raw]}")
        print(f"  [{clb_anchor}] corrected = {[round(v, 4) for v in corrected]}"
              + ("" if j5 is None else f"   j5 {j5:+.3f}"))
        return dict(clb_anchor=clb_anchor, raw=raw, corrected=corrected, j5=j5, arm_err=dl,
                    yaws=[ta for ta, *_ in rows])

    # ── simple mode (single large pocket) ──────────────────────────────
    def _calibrate_pocket_simple(self, clb_anchor):
        """Probe ONE large pocket whose floor centre is directly above the clb
        anchor (SIMPLE_POCKET_FLOOR_Z up; the caller back-maps to the anchor).

        XY only: 2-step wall touches along the two axes and both ±45°
        diagonals (8 touches), LSQ circle-fit for the centre. Z comes from a
        straight-down floor drop taken after each of the last SIMPLE_Z_FROM_LAST_N
        wall touches (back off SIMPLE_WALL_Z_RETRACT off the wall, probe down,
        record the floor Z, one ball_radius below the tcp), then averaged. No
        tilt/ABC is measured; the constant radial tip offset cancels in the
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
        if self._sim_mode:
            floor_pt = np.array(place_xyz)
        else:
            floor_pt = self._probe_step(entry_dir, self.SEARCH_STEP_1, self.PROBE_VEL,
                                        clb_anchor, step_label="floor_find")
        assert floor_pt is not None, "initial floor find failed"

        wall_probe_pt   = np.array(floor_pt) - self.WALL_PROBE_DEPTH * entry_dir
        lift_along_axis = self.POCKET_ENTRY_CLEARANCE - self.WALL_PROBE_DEPTH
        wall_radius     = self.POCKET_DIAMETER / 2.0 - self.ROD_RADIUS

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
                # the floor and record its Z: the tcp one ball_radius down the
                # anchor's axis onto the floor (0 for the flat probe_rod).
                self._relative_move(-d * self.SIMPLE_WALL_Z_RETRACT, clb_anchor)
                expected_floor = None
                if self._sim_mode:
                    cur = np.array(self._tcp_world()[:3])
                    expected_floor = np.array([cur[0], cur[1], place_xyz[2]])
                fp = self._probe_step(entry_dir, self.SEARCH_STEP_1, self.PROBE_VEL, clb_anchor,
                                      expected_trigger=expected_floor, step_label=f"{label}_floor")
                assert fp is not None, f"{label} floor drop failed"
                floor_z.append(float((np.asarray(fp, dtype=float) + self._ball_radius() * entry_dir)[2]))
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
