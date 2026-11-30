# Calibration Guide

How probe calibration works end to end — measurement, storage, and how a
stored point corrects a motion target — plus the review of 2026-11-30:
what was verified, what was fixed, what was decided against, and what is
still open. **Start here before changing anything in calibration.**

For the rail homing offset (a different procedure) see
`docs/rail-calibration.md`.

---

## 1. The pipeline

```
recipe.calibrate(targets, tool_anchor, mode)            recipes/recipe.py
  └─ ProbeCalibration(recipe).calibrate_clb_anchor(a)   components/probe_calibration.py
       probe touches → one measured pose of the clb anchor
       └─ core.calibration.add_point(raw, corrected)    components/calibration.py
            └─ <project>/core/calibrate.json  (per station, never committed)

at run time, every IK target of a recipe with calibration=True:
Recipe._solve_ik → Recipe._calibrate_offset            recipes/recipe.py
  └─ core.calibration.interpolate(world_pose, calibration_name, calibrate_abc)
       └─ corrected world pose → offset in the nominal anchor frame → core.IK
```

- **A point** is `{"raw": anchor pose from the scene, "corrected": anchor
  pose the probe measured}`, both world `[x, y, z, a, b, c]`.
- **The key** is the recipe's `calibration_name`:
  `<component>_<left_approach>_<base_distance>_<rail_step>_<rail_span>`.
  Position is not in the key. Calibrate through the production recipe
  handles so production looks up the same key.
- **IK params** come off the recipe (frozen `ref_joints`, base distance,
  rail), so the probe reaches with the same wrist branch production uses.
- Caches are safe across recalibration: the IK cache keys on the corrected
  world pose; the fold and path caches carry a hash of the calibration data.

## 2. Conventions (verified 2026-11-30)

| Thing | Convention |
|---|---|
| `abc` | rotation vector in degrees (axis × angle) |
| quaternions (`dorna2.pose`) | `[x, y, z, w]` |
| `quat_mul(a, b)` | `Ra · Rb` |
| `pose(anchor, offset)` | `anchor ∘ offset` (offset in the anchor frame) |
| angle names on a jig | **a** = tilt about the jig's x (the line through the two big pockets), **b** = tilt about y, **c** = yaw about vertical. "Tilt" = a and b. |

## 3. Probe tools

| Tool | tcp | Contact compensation |
|---|---|---|
| `probe_vertical` | `[-15, 0, 28.0]` = **centre of the 1 mm-radius tip ball** (bench-measured); `tip` = 29.0. 15 mm off the flange axis. | `ProbeCalibration.BALL_RADIUS = 1.0`, subtracted along the fitted floor **normal**, so a tilted floor is handled. Wall touches need none (the radius cancels in the centre). |
| `probe_rod` | `[0, 0, 58.97]`, centre of the flat 6 mm tip | none on floors; the rod radius cancels in the circle fit. A tilted floor reads high by 3 mm × tan(tilt) (≈ 0.03 mm at 0.6°). |

**Rule:** the tcp and `BALL_RADIUS` must agree — tcp at the ball centre,
`BALL_RADIUS` = the ball's radius. Re-measure both if the probe changes.

Every touch is recorded from the **joints the controller latched when the
probe input fired** (`dorna.probe` returns j0..j7), run through the scene's
forward kinematics (`core.set_tree_joints`, then the tree goes back to the
live robot). Never from a pose read after the halt.

## 4. Precise mode (tool racks)

Jig on the clb anchor: two Ø20 pockets `place1`/`place2` at x = ±12.5,
one Ø4 hole `place3` at the centre; floors at z = 6, rim at z = 12
(`POCKET_OFFSETS`; the small-hole descent assumes rim = floor + 6).

| Touches | Give | Stored as |
|---|---|---|
| 4 wall touches per big pocket | rough centre of each pocket | only used to find the small hole |
| 6 floor touches per big pocket (7.5 mm circle) | **one plane through all 12** (≈ 40 mm along x) | z, a, b |
| 8 wall touches in the small hole (axis + ±45°, LSQ circle) | precise centre | x, y |
| — | — | c stays nominal (not measured) |

The fused pose (small-hole x, y; plane z and tilt) is mapped 6 mm down the
measured axis to the anchor and stored. The small hole is probed with the
rod tilted to the measured plane (`SMALL_POCKET_ABC_PROBE`).

Assumption of the 12-touch plane: both pocket floors are milled at the same
depth. A depth difference reads as tilt about y (≈ 0.05° per 20 µm).

## 5. Applying a point — `Calibration.interpolate`

Points are blended by inverse distance (power 2, 3D distance; one-hot when
the target sits on a point). Each point predicts the target:

- `calibrate_abc=False` (default): `p = q + (corrected − raw)` — shift only,
  orientation untouched.
- `calibrate_abc=True` (`ToolRack`, `Hotel`): a rigid motion about the
  calibrated anchor — `p = corrected + dR · (q − raw)`, orientation
  `dR · R_q`, with `dR = R_corrected · R_rawᵀ`. A tilted rack moves the
  slot with it, and the approach points follow the tilt (≈ 3 mm at the
  highest tool-rack approach points for bna's measured 0.6°).

Then the per-recipe `delta` is added.

## 6. How to verify a change

- **Precise-mode math:** `python3 scripts/calibration_replay.py` (seconds,
  no hardware). Expected today: shift and tilt exact; with tilt, x, y off
  by (0.058, −0.038) mm (§8, small hole); yaw comes back missing (§8); with
  10 µm touch noise the scatter is about 6 / 5 / 3 µm in xyz and
  0.031° / 0.012° in a / b.
- **`interpolate`:** compare against the previous version on a real
  `calibrate.json` with random targets; with `calibrate_abc=False` the
  difference must be exactly zero unless the change means to alter it.
- **IK:** in sim on the project scene, solve every pick/place waypoint of
  the affected recipes before and after; look for IK failures, rail
  candidate or wrist-branch changes, and the joint deltas.

## 7. Changes made on 2026-11-30

| Change | Error fixed | Evidence |
|---|---|---|
| `probe_vertical` tcp 28.5 → 28.0, tip 29.0 | every floor read 0.5 mm too deep (tcp was not the ball centre) | bench measurement: ball centre 28.0, r = 1 |
| touches from the trigger joints | the pose read 0.1 s after the halt included the overshoot (bias on every floor touch) | code; **not yet run on hardware** |
| rotation applied to position (`calibrate_abc=True`) | a measured tilt rotated the tool but not the slot: 0.33 mm at the tool-rack slot | exact vs a rigid body; bna IK on all 5 racks × 16 waypoints: no failures, no branch changes, joints ≤ 1.9° |
| one 12-touch floor plane | two 15 mm plane fits averaged | tilt scatter about y 0.029° → 0.012°, exact cases unchanged |
| exact-hit branch of `interpolate` | a target within 1 µm of a stored point got the anchor's absolute orientation (180° flip), for any `calibrate_abc` | code |

With existing calibration data, `calibrate_abc=False` recipes are
unchanged (940 random targets on bna: zero difference).

## 8. Considered and decided against (2026-11-30)

- **Measuring yaw (c)** from the place1 → place2 line. A rack seated on
  four plate holes turns at most ≈ 0.1–0.2° (≈ 0.1 mm at the slot), below
  the probe-pose → run-pose transfer error.
- **Small-hole axis projection.** The hole centre is found 5.5 mm above
  the floor and dropped vertically, not along the tilted axis: 0.058 mm at
  0.6°. Below the robot's repeatability.
- **Replacing the inverse-distance interpolation** with a linear trend +
  residuals. On real points (bna, bd, apc, leave-one-out) it was worse
  overall (mean 0.69 vs 0.63 mm, max 2.28 vs 1.46) and extrapolated up to
  11 mm 200 mm outside the anchors. Only apc's points are truly linear.
  Known limits of the current method, accepted: between anchors it can't
  follow a straight trend exactly (0.44 mm on a synthetic 2.5 mm droop),
  and a point 120 mm above an item gets a slightly different correction
  than the item (0.6 mm on bna `in_2`).
- **XY-only interpolation weights** (straight descents): changes every
  target above the clb plane, grasp points included, with no measurement
  to show it is better.

## 9. Open (bench)

1. First real calibration with the trigger-joint read-back: readings
   should be slightly shallower than the old post-halt ones.
2. Re-probe every station — all stored points predate §7.
3. `probe_vertical` XY tcp error: probe one jig with `tcp_0` and
   `tcp_180`; half the difference is the error, and it goes straight into
   every tool-rack correction.
4. Wall-touch depth: on the big pockets the ball centre sits only 1 mm
   under the rim (`WALL_PROBE_DEPTH = 4`). Check the rim chamfer and the
   rod shank; go deeper if both allow.
5. Simple mode in sim puts the pocket floor at the anchor instead of
   `SIMPLE_POCKET_FLOOR_Z` (6 mm) above it. Sim only.
