# hotel_swap_2 — walk one plate through two hotels on a core_1000 bench

Standalone BT mini-project on the **core_1000** chassis. Two
`hotel_sbs_100h_4lvl` hotels (100 mm shelves, the base is the first shelf)
stand at the far end of `fixture_plate_1`, their shelves opening
along the rail toward the robot. One SBS plate starts on hotel A's top
shelf and walks through every level of both hotels, back to where it
started:

```
A4 → B4 → B3 → B2 → B1 → A1 → A2 → A3 → A4
```

## What this teaches

| Pattern | Where it shows up |
|---|---|
| **`Hotel` recipe — lateral slide-in at every level** | `hotel_a.pick(level=N)` / `place(level=N)` on all four shelves, level 1 on the hotel's base (`first_level: 0`). The lift clears the shelf's own rim (`top_N`), so upper shelves need no extra headroom. |
| **Hotels at the rail's end** | Facing +x (`offset: [0, 0, 0, 0, 0, -90]`), reached with `left_approach: false`; `base_distance` 300 for both, so the arm's body stays clear of the hotel on approach and exit, with `ref_joints` pinned (the reference IK doesn't solve on its own at that distance for hotel B). Facing the rail (+y) is out of reach there: the base can't get past the rail's end. |
| **A chained walk** | One `Move(step)` per shelf move; `Move(step)` requires `moved(step - 1)`, so the plan runs them in order. |
| **core_1000 tool rack spot** | `fixture_plate_8 / E17`, where core_1000 benches keep their tool racks. The core_500 examples' `fixture_plate_5 / B18` is where the robot base stands at rail 0 on this chassis. |

## Run it

```bash
cd examples/hotel_swap_2
sudo python3 main.py
```

Operator UI at `http://<ip>:5010/`. `step_count` (1–8) sets how many
shelf moves to run; 8 is the full walk, back to hotel A's top shelf.

Sim mode by default — works on any machine, no hardware needed.

## Checked

- `sudo python3 -m workspace.bt.replay examples/hotel_swap_2 --batch 1 8` — solves and replays (10 actions for the full walk).
- In sim, the recipes' own verbs: gripper pick, the 16 hotel moves of the full walk, park — every move planned and executed.
