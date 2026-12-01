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
recipe.calibrate(targets, tool_anchor, mode, yaws=1, retreat=None)   recipes/recipe.py
  └─ ProbeCalibration(recipe, ...).calibrate_clb_anchor(a)  components/probe_calibration.py
       probe touches → one measured pose of the clb anchor (+ j5, multi-yaw)
       └─ core.calibration.add_point(raw, corrected, j5=…)  components/calibration.py
            └─ <project>/core/calibrate.json  (per station, never committed)

at run time, every IK target of a recipe with calibration=True:
Recipe._solve_ik → Recipe._calibrate_offset                         recipes/recipe.py
  └─ core.calibration.interpolate(world_pose, calibration_name, calibrate_abc)
       └─ corrected world pose → offset in the nominal anchor frame → core.IK
  └─ core.calibration.j5(world_pose, calibration_name) → added to j5 after IK
```

- **A point** is `{"raw": anchor pose from the scene, "corrected": anchor
  pose the probe measured}`, both world `[x, y, z, a, b, c]`, plus
  `"j5": deg` when a multi-yaw precise calibration measured the wrist (§4.1).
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
| Tool | tcp (ball centre unless noted) | `ball_radius` | Use |
|---|---|---|---|
| `probe_vertical_offset_22_5` (was `probe_vertical`) | `[-15, 0, 28.0]`, bench-measured; `tip` 29.0. 15 mm off the flange axis | 1.0 | precise, multi-yaw (§4.1) |
| `probe_vertical_offset_50` | `[0, -15, 59]`, 15 mm off the axis | 1.0 | precise, multi-yaw (§4.1) |
| `probe_vertical_50` | `[0, 0, 59]`, on the axis | 1.0 | simple |
| `probe_vertical_150` | `[0, 0, 159]`, on the axis — for stations a long tool works at | 1.0 | simple |
| `probe_horizontal` | `tcp_0` `[-69, 0, 4.5]`, level, along −X — hotels | 1.0 | precise, one yaw only |
| `probe_rod` | `[0, 0, 58.97]` = the flat 6 mm tip itself | 0.0 | simple |

Each probe **declares its own `ball_radius`** (no default — `Probe` refuses to
load without it). `ProbeCalibration` reads it from the mounted probe and steps
every floor touch that far down the surface normal (precise: the fitted
floor normal, so a tilted floor is handled; simple: the anchor's axis). Wall
touches need none (the radius cancels in the centre). A flat tip on a tilted
floor reads high by its radius × tan(tilt) (≈ 0.03 mm at 0.6° for `probe_rod`).
The vertical probes' `tcp_<deg>` families are built in `__init__` from one
base `tcp`; the `_50` / `_150` / `offset_50` meshes are turned +90° about Z
from `probe_vertical_offset_22_5`, so the same `tcp_<deg>` name is a
different wrist angle on them — pick the yaw per probe (the notebooks'
`latch_anchor`).

**Rule:** the tcp is the ball centre and `ball_radius` is the ball's radius.
Re-measure both if the probe changes. The jig block itself is the
`calibration_block` component (two Ø20 pockets at ±12.5, the Ø4 hole,
floors 6 mm up).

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

### 4.1 Multi-yaw: the true position and the wrist (j5) correction

An offset probe's tip (`probe_vertical_offset_22_5`, `_50`) sits 15 mm off the
wrist axis. A wrist angle error
δ (j5 zero, or how the tool changer sits on the flange) moves the tip
15 · sin δ sideways, so a single-yaw calibration stores the station that
far off — and the tool changer, on the axis, is turned by δ (its pins miss).
Single-yaw data cannot tell the two apart: the calibrations repeat and are
still wrong.

`recipe.calibrate(..., yaws=4)` — set explicitly, the default is 1 — probes
each clb anchor at the production yaw (`tool_anchor`) and every 90° from it,
**production yaw last**, and fits over the yaws k

```
m_k = T + j5 · g_k − dl · u_k
```

`T` the true XY; `g_k` how the tip moves per +1° of j5 at that yaw (forward
kinematics on the scene, so no sign convention is assumed); `u_k` the tip's
direction from the wrist axis; `dl` the probe arm's length error. It stores
**one** point: `T`, the yaws' mean Z and tilt, and `"j5"` = the correction
in degrees. It prints each yaw's own j5 estimate and fit residual — if they
disagree beyond noise, the wrist error depends on where j5 is turned.

- `yaws=1` (default): the production yaw only, no j5 (the old behaviour).
  Tool racks with an offset probe: pass `yaws=4`.
- `retreat=[[x, y, z], ...]`: offsets in the clb anchor's frame driven after
  each yaw, so the wrist turns clear of the station — for a tool rack, up
  off the jig and out of its open front (e.g. `[[0, 0, 20], [0, 130, 40]]`).
  None: the wrist turns at the staging point above the anchor.
- A yaw that has no IK, or fails while probing, is skipped (lifted straight
  out first); the production yaw must succeed.
- `yaws > 1` with a probe that has no `tcp_<deg>` family (`probe_horizontal`,
  `tcp` only — hotels), or a count its 45° steps don't divide, is an error,
  never a silent fallback. A tip on the wrist axis (`probe_rod`) stores the
  mean pose with no j5 (j5 is not observable there).

Virtual jig (`scripts/calibration_replay.py`) with a +2.93° wrist error:
1 yaw stores the station 0.767 mm off (what the bench measured); 4 yaws
store it exactly and j5 = +2.928° (±0.011° at 10 µm touch noise).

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

**The wrist correction.** If any point under the recipe's
`calibration_name` carries `"j5"`, `Recipe._solve_ik` blends it with the same
weights (a point without one counts as 0) and adds it to j5 after IK. A j5
pin (`j5_override`, e.g. a tool's `lock_j5`) wins over it. Data with no
`"j5"` anywhere gives bit-identical joints (checked on every
`calibrate.json` we have). The correction only changes j5: in sim on bna,
a stored +1.5 moved j5 by exactly +1.5 and every other joint by 0.

## 6. How to verify a change

- **Precise-mode math:** `python3 scripts/calibration_replay.py` (a few
  minutes, no hardware). Expected today: 1 yaw — shift and tilt exact; with
  tilt, x, y off by (0.058, −0.038) mm (§8, small hole); rack yaw comes back
  missing (§8). With a +2.93° wrist error — 1 yaw 0.767 mm off in y; 2 and
  4 yaws exact with j5 ≈ +2.928. With 10 µm touch noise: 1 yaw scatter ≈
  6 / 5 / 3 µm in xyz and 0.031° / 0.012° in a / b; 4 yaws about half, j5
  ± 0.011°.
- **`interpolate`:** compare against the previous version on a real
  `calibrate.json` with random targets; with `calibrate_abc=False` the
  difference must be exactly zero unless the change means to alter it.
- **IK:** in sim on the project scene, solve every pick/place waypoint of
  the affected recipes before and after; look for IK failures, rail
  candidate or wrist-branch changes, and the joint deltas.

## 7. Changes made on 2026-11-30

| Change | Error fixed | Evidence |
|---|---|---|
| `probe_vertical` (now `probe_vertical_offset_22_5`) tcp 28.5 → 28.0, tip 29.0 | every floor read 0.5 mm too deep (tcp was not the ball centre) | bench measurement: ball centre 28.0, r = 1 |
| touches from the trigger joints | the pose read 0.1 s after the halt included the overshoot (bias on every floor touch) | code; **not yet run on hardware** |
| rotation applied to position (`calibrate_abc=True`) | a measured tilt rotated the tool but not the slot: 0.33 mm at the tool-rack slot | exact vs a rigid body; bna IK on all 5 racks × 16 waypoints: no failures, no branch changes, joints ≤ 1.9° |
| one 12-touch floor plane | two 15 mm plane fits averaged | tilt scatter about y 0.029° → 0.012°, exact cases unchanged |
| exact-hit branch of `interpolate` | a target within 1 µm of a stored point got the anchor's absolute orientation (180° flip), for any `calibrate_abc` | code |

With existing calibration data, `calibrate_abc=False` recipes are
unchanged (940 random targets on bna: zero difference).

**Later the same day — the wrist (j5) error, found on the jude veracyte
bench** (`tool_rack_192mm_3`): calibrations repeated within 0.05 mm, yet
the tool changer missed the tool by 1.04 mm sideways and needed ~3° of j5
to line up its pins. A two-yaw check (`tcp_90` / `tcp_-90`) measured the
wrist off by **+2.93°** (probe arm length right to 0.02 mm), which predicted
both the 0.77 mm bias and the 3° turn; the hotel's ≈ 5 mm corrections
(70.7 mm `probe_horizontal` arm) matched the same angle. Correcting j5 by
+2.93° (temporarily, in a notebook) fixed most of the pick. After the robot's
j5 was recalibrated, a four-yaw check read −0.63°. Built from that:

| Change | Why | Evidence |
|---|---|---|
| precise mode can probe 4 yaws (`yaws=4`, explicit; default 1) and stores the yaw-averaged pose + `"j5"` (§4.1) | single-yaw calibration cannot see a wrist angle error, and stores the station off by 15 mm · sin(error) | virtual jig with +2.93°: position exact, j5 +2.928; FK gradient matches the model on bna for all 4 yaws |
| `Recipe._solve_ik` adds the stored j5 (pins win) | the tool changer's pins line up only with the wrist turned by the error | sim on bna: j5 moves by exactly the stored value, other joints by 0; no-j5 data bit-identical |

## 8. Considered and decided against (2026-11-30)

- **Measuring rack yaw (c)** from the place1 → place2 line. Expected ≈ 0.1–0.2°
  for a rack on four plate holes; on the bench the two big-pocket centres
  gave 0.22° and 0.75° for the same block in two runs — too noisy to store.
  (Not to be confused with the wrist's j5 error, §4.1, which is measured.)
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

1. Re-probe every tool rack with `yaws=4` — points stored before §4.1
   carry the wrist error in their position.
2. The j5 residual after the jude bench's j5 recalibration (−0.63°, per-yaw
   −0.37 … −0.91°): trim the robot's j5 again, or let the stored `"j5"`
   carry it.
3. Single-yaw tilt is noisy (±0.3–0.4° between yaws of the same block);
   the 4-yaw mean is what is stored now. Watch whether tool-rack tilt is
   worth applying at all (`calibrate_abc`).
4. `probe_horizontal` (hotels) has no yaw family, so its 70.7 mm arm still
   carries any wrist error into the hotel points; fix j5 on the robot
   before trusting hotel calibrations.
5. Wall-touch depth: on the big pockets the ball centre sits only 1 mm
   under the rim (`WALL_PROBE_DEPTH = 4`). Check the rim chamfer and the
   rod shank; go deeper if both allow.
6. Simple mode in sim puts the pocket floor at the anchor instead of
   `SIMPLE_POCKET_FLOOR_Z` (6 mm) above it. Sim only.
