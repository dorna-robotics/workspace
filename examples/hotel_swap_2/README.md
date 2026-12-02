# hotel_swap_2 — walk one plate through two hotels on a core_1000 bench

Standalone BT mini-project on the **core_1000** chassis. Two
`hotel_sbs_100h_4lvl_144` hotels (100 mm shelves on a 144 mm post, the bottom slab is the first shelf)
stand side by side on `fixture_plate_6` (the +y side of the rail), their
shelves opening toward the rail. One SBS plate starts on hotel A's top
shelf and walks through levels 2-4 of both hotels (not the base shelf),
back to where it started:

```
A4 → B4 → B3 → B2 → A2 → A3 → A4
```

## What this teaches

| Pattern | Where it shows up |
|---|---|
| **`Hotel` recipe — lateral slide-in** | `hotel_a.pick(level=N)` / `place(level=N)`. The lift clears the shelf's own rim (`top_N`), so upper shelves need no extra headroom. The pick exit's up-and-out is its own group, the tail that fuses with the next motion. |
| **Hotels facing the rail** | `offset: [0, 0, 0, 0, 0, 180]`, backs on the plate's far edge, reached from their -x side (`left_approach: true`, `base_distance` 250) so j0 stays near 0. `ref_joints` pinned to the top shelf's contact pose: the recipe's own reference sat between the normal and the elbow-down arm, and a fresh solve could land on either. |
| **A chained walk** | One `Move(step)` per shelf move; `Move(step)` requires `moved(step - 1)`, so the plan runs them in order. |
| **core_1000 tool rack spot** | `fixture_plate_8 / E17`, where core_1000 benches keep their tool racks. The core_500 examples' `fixture_plate_5 / B18` is where the robot base stands at rail 0 on this chassis. |

## Run it

```bash
cd examples/hotel_swap_2
sudo python3 main.py
```

Operator UI at `http://<ip>:5010/`. `step_count` (1–6) sets how many
shelf moves to run; 6 is the full walk, back to hotel A's top shelf.

Sim mode by default — works on any machine, no hardware needed.

## Checked

- `sudo python3 -m workspace.bt.replay examples/hotel_swap_2 --batch 1 6` — solves and replays.
- IK on a cache-free copy: approach start, contact and exit end on levels 2-4 of both hotels all solve with the normal arm.
