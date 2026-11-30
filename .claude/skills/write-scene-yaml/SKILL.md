---
name: write-scene-yaml
description: "Use when authoring or editing scene YAML (core_*.j2 / layout.j2 / stock.j2). Covers the explicit-values rule, the attach hierarchy, the three scene layers (chassis, the bare-bones calibration layout, consumables), the type registry, and how scene composition feeds the kinematic tree + 3D viewer."
---

# Write scene yaml

## When to use this skill

The user says any of:
- "Edit / build out the scene"
- "Add this component to the scene yaml"
- "Wire up the attach hierarchy"
- "How do I configure the [robot / camera / meter] in scene yaml?"

## Mental model

Scene yaml is the **source of truth for the workspace's physical layout**:

- Components by name → kinematic tree via `attach:` (parent anchor → child anchor)
- Each component's `type:` resolves to a `@register("...")`-decorated Python class
- Rendered at workspace boot; the 3D viewer reflects it; recipes / states / checks reference components by name
- Jinja2 templating allows DRY — `base.j2` for static / shared parts, `layout.j2` for variable / project parts (typically loaded later in the order)

## Quick rules (load-bearing)

1. **Explicit values, no commented optionals.** Every meaningful field gets a value, even if it matches the default. `port: ""` and `critical: true` go in; do NOT leave them commented as "# port: ..." for the operator to uncomment. Reading the yaml should never require guessing what the default is.
2. **`type:` must match `@register("...")`.** The Python class registers itself with a type string; the yaml's `type:` is the lookup key. Exact match required (case-sensitive).
3. **`attach:` declares the kinematic edge.** `attach: {parent_name, parent_solid, parent_anchor, child_solid, child_anchor, offset}`. Reading top to bottom, each child references a previously-declared parent. The tree forms once at boot.
4. **Component name = stable reference.** Names like `gripper`, `source_rack`, `multi_meter_1` are referenced from `recipes.yaml`, action params, check args. Choose names that read well in `rcp["..."]` lookups.
5. **`simulation:` is component-local.** Each component picks its own simulation flag. There's no global "sim mode" — the operator decides device-by-device.
6. **One scene yaml per project** (composed from multiple j2 files via the `scene:` list in `launch.yaml`). The list order is the rendering order. A later file overrides a component by name but cannot delete one; to vary a shared file per project, include it from a small file that sets a variable first (project-guide `scene` row).
7. **Per-unit values come from `scene/bench.j2`, never literals.** Robot/device IPs and ports, serial-port paths, camera serials, the `simulation:` flags (`robot_sim` for core, `sim` for devices) and the rail offset are per unit: a git-ignored `scene/bench.j2` holds `{% set robot_ip = "..." %}` lines, each scene file does `{%- import "bench.j2" as bench -%}` and writes `ip: "{{ bench.robot_ip }}"`; a committed `bench.example.j2` lists the names. project-guide §2.
8. **A component attached under a robot link rides the arm.** `attach` it to `core` / `robot_A1..robot_A5` (a robot camera: `inspection_*_robot` on `robot_A5`'s `hole_0`). Its `collision_box` is then a *link box* for the planner — part of that link, moving with it, never a self-hit against it. The core has no camera keys; a camera is always its own component. project-guide §2 "Riding the arm".
9. **Three layers: chassis, then layout (the bare-bones / calibration scene), then consumables.** `launch.yaml`'s `scene:` lists them in this order:
   - `core_<size>.j2` — the chassis: table, robot, rail, fixture plates, safety walls.
   - `layout.j2` — the stations bolted to the plates: tool racks, hotels, devices, holders, adapters, decappers. **Chassis + layout is the calibration scene**: the bench as it stands when it is calibrated — nothing in a rack's seat, nothing on a shelf.
   - `stock.j2` — the consumables (docs/project-guide.md: the builder owns `layout.j2`; hand-maintained stock goes in `stock.j2`): everything that comes off to calibrate and goes back for production: the tools parked in racks, labware (tube racks, plates, vial racks), tubes, caps, vials. Each attaches by `parent_name` to a station in `layout.j2`.

   The test for every component: *would it have to come off its station before the station can be calibrated?* Yes → `stock.j2`; no → `layout.j2`. A station never attaches to a consumable, and a consumable never goes in `layout.j2` — so dropping `stock.j2` from the list always leaves a scene that loads and is ready to calibrate.

## Canonical doc references

| Section | What you'll find |
|---|---|
| `docs/project-guide.md` §2 | Scene as project source of truth + j2 composition |
| `docs/project-guide.md` §3 | `launch.yaml` — the scene list, recipes path, action / check modules |
| `docs/component-guide.md` §3-6 | Component → scene yaml mapping (type registry + DEFAULTS) |
| `docs/component-guide.md` §6 | Detailed reference for every component field (anchors, collision, attach) |
| `docs/component-guide.md` §9 | Runtime scene mutation (add/remove components mid-run) |
| `docs/device-guide.md` §9 | USB-serial path discovery — `ls -d /dev/serial/by-id/*` |
| `docs/device-guide.md` §16 | Per-device `simulation:` and `critical:` semantics |

## Canonical reference implementations

- **runtime example** (full BT project scene): `examples/runtime/scene/core_500.j2` (chassis) and `layout.j2` — robot + fixtures + racks + tools
- **rail_calibration** (minimal scene): `examples/rail_calibration/scene/` — core + a single probe target
- **Core component** scene shape: see `docs/component-guide.md` §6 walkthrough

## Common pitfalls

- **Commented-out optionals** (`# port: "/dev/ttyUSB0"`) — drop them. Use `port: ""` to mean "empty / unset" explicitly. The operator should never need to uncomment to learn the truth.
- **Type-name typo** vs `@register("...")` — yaml fails to resolve component; error at workspace boot ("unknown component type: ..."). Fix the typo in either yaml or `@register`.
- **A consumable in `layout.j2`** (a gripper parked in its rack, a tube rack on a hotel shelf) — the calibration scene then has something standing in a station. Move it to `stock.j2` (rule 9).
- **Cyclic `attach`** — child references parent that hasn't been declared yet, or two components mutually attach. The kinematic builder catches it but you'll lose 5 minutes on a stack trace. Declare parents first.
- **USB path** like `/dev/ttyUSB0` for a real device — unstable. Use `/dev/serial/by-id/...` for reboot safety. See device-guide.md §9.
- **Slashes in device identifiers** (`port: "/dev/...."`) are fine in yaml; the component's `id` property must use `os.path.basename(self.port)` to keep MQTT topics flat. device-guide.md §9.
- **Putting `critical: true` on a daemon-owned component** — daemons own critical; workspace overrides have no effect. Skip the field for daemon-owned devices. device-guide.md §10 (shape B).

## After this

- For a brand-new device requiring scene yaml AND component code, start at [`add-workspace-device`](../add-workspace-device/SKILL.md) or [`add-daemon-device`](../add-daemon-device/SKILL.md).
- For a new physical component (no bus): [`add-custom-component`](../add-custom-component/SKILL.md).
- To toggle a device's simulation mode in yaml: [`enable-sim-mode`](../enable-sim-mode/SKILL.md).
- To add/remove components mid-run (advanced): component-guide.md §9 + bt-framework-guide.md §9.
