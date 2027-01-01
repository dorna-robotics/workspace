"""A project's calibration plan, for the Calibration page — subprocess tool.

Run BY the GUI server (never imported into it), like
``scene_builder/ref_solve.py``: it builds the project's Workspace in
simulation, exactly what ``main.py`` would load, runs its recipes, and
prints one JSON object to stdout — the stations to probe, in order, with
where each point is on the bench (plate, hole, height above the plate),
what stands on each station and must come off, and how many points
``core/calibrate.json`` already holds.

The plan is derived, so every project has one with nothing written for
it — builder projects included: every recipe whose component carries
calibration points (``clb_0``, ``clb_1`` …) is a station. Plain stations
are probed in simple mode with the probe rod; tool racks in precise mode
with the vertical probe and the three-pocket jig; points that face
sideways (a hotel's) in precise mode with the horizontal probe. Stations
sharing one ``calibration_name`` (same component, same approach
settings) are probed once.

A project that wants something else adds ``calibration.py`` next to its
``main.py`` (or next to its recipes file, when projects share one) with

    def plan(p, workspace, rcp):
        ...                     # reorder p["order"], drop or edit p["stations"]
        return p

called with the derived plan before it is printed.

Usage: python3 plan.py <path/to/main.py>
"""
import importlib.util
import json
import math
import os
import pkgutil
import re
import sys
import tempfile
import traceback

import numpy as np
import yaml
from dorna2.pose import xyzabc_to_T
from workspace.j2 import render_text

MAX_POINTS = 8          # a station with more (an SBS adapter has 24) gets its corners and middle
PROBE = {"simple": "probe_vertical_20", "precise": "probe_vertical_offset_20", "sideways": "probe_horizontal"}
# the 50 / 150 / offset_50 rods are still in the library (older projects name them), not picked any more
# A station a long tool works at (a pipettor or a needle reaches lower than a
# gripper) is probed with the long rod instead of probe_vertical_20 — when the
# scene holds such a tool: its dip / dosing / pH sites and its tip racks. A
# project names others in calibration.py (station["probe"] = LONG_PROBE).
LONG_PROBE = "probe_vertical_120"
LONG_TOOLS = ("pipettor", "needle")
LONG_RECIPES = ("DipSite", "DosingSite", "PhMeterSite", "PhMeter")


def _merged(paths):
    """The scene the way Workspace merges it: j2 rendered, later files override."""
    cfgs = {}
    for p in paths:
        text = open(p).read()
        if p.endswith(".j2") or "{%" in text or "{{" in text:
            text = render_text(text, os.path.dirname(os.path.abspath(p)))
        cfgs.update(yaml.safe_load(text) or {})
    return cfgs


def _kids(ws, name):
    """The components standing on ``name`` (one level)."""
    out = []
    for solid in (getattr(ws.components.get(name), "assembly", None) or {}).values():
        for ks in (getattr(solid, "children", None) or {}).values():
            out += [k["child_solid"].component for k in ks if k.get("child_solid") is not None]
    return [k for k in dict.fromkeys(out) if k != name]


def _tree(ws, name):
    """Everything standing on ``name``, all the way up."""
    out = []
    for k in _kids(ws, name):
        out += [k] + _tree(ws, k)
    return out


def _box_xy(b):
    """A world collision box's outline from above: the x/y extent of its
    eight corners, turned as the box is (a part rotated 90° swaps its
    sides), and its top — [x0, y0, sx, sy, top]."""
    sx, sy, sz = b["scale"]
    T = np.asarray(xyzabc_to_T(b["pose"]), dtype=float)
    c = np.array([[dx * sx / 2, dy * sy / 2, dz * sz / 2, 1.0]
                  for dx in (-1, 1) for dy in (-1, 1) for dz in (-1, 1)]) @ T.T
    x0, y0, z1 = c[:, 0].min(), c[:, 1].min(), c[:, 2].max()
    return [round(x0, 1), round(y0, 1), round(c[:, 0].max() - x0, 1), round(c[:, 1].max() - y0, 1), round(z1, 1)]


def _held(ws, name, foot):
    """An adapter's red box is what it holds (a rack, a vial plate): the
    outlines of the nearest parts standing on it that have one. An SBS
    adapter plate is its own box; so is an adapter holding nothing."""
    t = str(getattr(ws.components.get(name), "type", "") or "")
    if "adapter" not in t or t.startswith("adapter_plate_sbs"):
        return []
    out, level = [], [k for k in _kids(ws, name) if getattr(ws.components[k], "type", None) != "collision_box"]
    while level and not out:
        out = [f for k in level for f in foot.get(k, [])]
        level = [g for k in level for g in _kids(ws, k) if getattr(ws.components[g], "type", None) != "collision_box"]
    return out


SELF_CLEAR = 10.0       # mm: a block on the plate this close to its station's own outline needs the station off


def _blocked_by_itself(points, own):
    """Whether the calibration block, on a fixture-plate point, comes within
    SELF_CLEAR of the station's own outline (``own``: [x, y, w, h, top]
    boxes): its points are under it or right beside it, so the station comes
    off for its calibration. Points on the station itself (a tool rack, a
    device top) don't count."""
    for p in points:
        if not p.get("hole") or p.get("height") is None or abs(p["height"]) > 2:
            continue                                # not a fixture-plate hole: on the station itself
        xs, ys = [q[0] for q in p["jig"]["outline"]], [q[1] for q in p["jig"]["outline"]]
        for x, y, w, h, *_ in own:
            if (min(xs) < x + w + SELF_CLEAR and max(xs) > x - SELF_CLEAR
                    and min(ys) < y + h + SELF_CLEAR and max(ys) > y - SELF_CLEAR):
                return True
    return False


BLOCK = dict(L=50.0, W=25.0, H=12.0, pocket_x=12.5, pocket_r=10.0, hole_r=2.0)   # static/CAD/calibration_block.glb
SIMPLE_SHIFT = -12.5    # simple mode: the block sits on one big pocket (+12.5 on the anchor's x) — as ik_worker draws it


def _jig(sol, anchor, mode):
    """The calibration block on a point, from above, in world mm: its
    outline, its two big pockets and small middle hole, which of them the
    probe works (precise: the pockets and the hole — the block on its middle
    hole; simple: the one pocket it is mounted on), and whether it faces up."""
    T = np.asarray(xyzabc_to_T(list(sol.pose(anchor=anchor, offset=[SIMPLE_SHIFT if mode == "simple" else 0.0, 0, 0, 0, 0, 0]))[:6]), dtype=float)
    w = lambda x, y, z: (T @ np.array([x, y, z, 1.0]))[:3]
    L, W, H = BLOCK["L"], BLOCK["W"], BLOCK["H"]
    corners = [w(sx * L / 2, sy * W / 2, z)[:2] for sx in (-1, 1) for sy in (-1, 1) for z in (0, H)]
    hull = []                                          # convex hull from above (monotone chain)
    for half in (sorted(map(tuple, corners)), sorted(map(tuple, corners), reverse=True)):
        part = []
        for p in half:
            while len(part) >= 2 and ((part[-1][0] - part[-2][0]) * (p[1] - part[-2][1]) - (part[-1][1] - part[-2][1]) * (p[0] - part[-2][0])) <= 0:
                part.pop()
            part.append(p)
        hull += part[:-1]
    r1 = lambda v: [round(float(c), 1) for c in v]
    return dict(outline=[r1(p) for p in hull],
                pockets=[r1(w(x, 0, H)[:2]) for x in (BLOCK["pocket_x"], -BLOCK["pocket_x"])],
                hole=r1(w(0, 0, H)[:2]), pocket_r=BLOCK["pocket_r"], hole_r=BLOCK["hole_r"],
                probed=["pocket0", "pocket1", "hole"] if mode == "precise" else ["pocket0"],
                up=bool(T[2, 2] > 0.7))


def _nice(ctype):
    return (ctype or "").replace("_", " ")


def _spread(xy):
    """The four corners and the middle of a big point set, then the rest."""
    names = list(xy)
    if len(names) <= MAX_POINTS:
        return names, []
    xs, ys = [v[0] for v in xy.values()], [v[1] for v in xy.values()]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    pick = []
    for tx, ty in ((min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys)), (cx, cy)):
        a = min(xy, key=lambda k: (xy[k][0] - tx) ** 2 + (xy[k][1] - ty) ** 2)
        if a not in pick:
            pick.append(a)
    pick.sort(key=lambda a: int(a.split("_")[1]))
    return pick, [a for a in names if a not in pick]


def _hook(dirs):
    """The project's ``calibration.py`` plan(), if it has one."""
    for d in dirs:
        f = os.path.join(d, "calibration.py")
        if os.path.isfile(f):
            spec = importlib.util.spec_from_file_location("project_calibration", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if callable(getattr(mod, "plan", None)):
                return f, mod.plan
    return None, None


def build(main_py, port=5997):
    project_dir = os.path.dirname(os.path.abspath(main_py))
    sys.path.insert(0, project_dir)
    comp_dir = os.path.join(project_dir, "components")
    if os.path.isdir(comp_dir):                     # project-local components, as main.py registers them
        for mod in pkgutil.walk_packages([comp_dir], prefix="components."):
            if not mod.name.rsplit(".", 1)[-1].startswith("_"):
                importlib.import_module(mod.name)

    with open(os.path.join(project_dir, "launch.yaml")) as f:
        launch = yaml.safe_load(f) or {}
    scene = launch.get("scene") or []
    scene = [os.path.normpath(os.path.join(project_dir, p)) for p in ([scene] if isinstance(scene, str) else scene)]
    recipes_path = os.path.normpath(os.path.join(project_dir, launch.get("recipes", "recipes.j2")))

    cfgs = _merged(scene)
    for cfg in cfgs.values():                       # nothing touches hardware from a page load
        if isinstance(cfg, dict):
            cfg["simulation"] = True
    fd, tmp = tempfile.mkstemp(prefix="calibration_plan_", suffix=".yaml")
    os.close(fd)
    try:
        with open(tmp, "w") as f:
            yaml.safe_dump(cfgs, f, sort_keys=False)
        from workspace.workspace import Workspace
        ws = Workspace(config_path=[tmp], port=port, project_dir=project_dir)
    finally:
        os.unlink(tmp)
    core = ws.components["core"]

    # recipes one by one, so one that fails to build doesn't hide the rest
    defs = yaml.safe_load(render_text(open(recipes_path).read(), os.path.dirname(recipes_path))) or {}
    rcp, errors = {}, {}
    for name, spec in defs.items():
        kwargs = dict((spec or {}).get("kwargs") or {})
        try:
            mod_name, cls_name = (spec or {}).get("class", "").rsplit(".", 1)
            cls = getattr(importlib.import_module(mod_name), cls_name)
            comp = kwargs.pop("component", None)
            rcp[name] = cls(workspace=ws, core=core, component=ws.components[comp] if comp else None, **kwargs)
        except Exception as ex:
            errors[name] = f"{type(ex).__name__}: {ex}"

    # fixture plates: footprint, top and hole grid, in world
    world, _, _ = ws.compute_collision_boxes(0)
    foot = {}
    for b in world:
        foot.setdefault(b.get("componentName"), []).append(_box_xy(b))
    plates = {}
    for n, c in ws.components.items():
        if not str(getattr(c, "type", n)).startswith("fixture_plate") and not n.startswith("fixture_plate"):
            continue
        body = c.assembly.get("body")
        if body is None or n not in foot:
            continue
        holes = {a: [round(v, 2) for v in body.pose(anchor=a)[:2]] for a in body.anchors if re.fullmatch(r"[A-Z]\d+", a)}
        plates[n] = dict(box=foot[n][0], top=foot[n][0][4], holes=holes)

    def over(p):
        for n, pl in plates.items():
            for h, q in pl["holes"].items():
                if abs(q[0] - p[0]) < 0.5 and abs(q[1] - p[1]) < 0.5:
                    return n, h
        return None, None

    def under(xy):
        for n, pl in plates.items():
            x0, y0, sx, sy, _ = pl["box"]
            if x0 <= xy[0] <= x0 + sx and y0 <= xy[1] <= y0 + sy:
                return n
        return None

    stored = {}
    cal_file = getattr(getattr(core, "calibration", None), "file_path", None)
    if cal_file and os.path.isfile(cal_file):
        try:
            stored = (json.load(open(cal_file)) or {}).get("data") or {}
        except Exception:
            stored = {}

    stations, seen, shares = {}, {}, {}
    long_tool = any(any(t in str(getattr(c, "type", "")) for t in LONG_TOOLS) for c in ws.components.values())
    for alias, r in rcp.items():
        comp = getattr(r, "component", None)
        if comp is None:
            continue
        clb = {}
        for sol in comp.assembly.values():
            for a in sol.anchors:
                if re.fullmatch(r"clb_\d+", a) and a not in clb:
                    clb[a] = sol
        if not clb:
            continue
        cname = getattr(r, "calibration_name", None) or comp.name
        if cname in seen:                           # same points as a station already planned
            shares.setdefault(seen[cname], []).append(alias)
            continue
        seen[cname] = alias
        cls = type(r).__name__
        names = sorted(clb, key=lambda a: int(a.split("_")[1]))
        side = [a for a in names if len(clb[a].anchors[a]) >= 5
                and (abs(clb[a].anchors[a][3]) > 1 or abs(clb[a].anchors[a][4]) > 1)]
        up = [a for a in names if a not in side]
        world_xyz = {a: clb[a].pose(anchor=a) for a in names}
        probe, extra = _spread({a: world_xyz[a][:2] for a in up})
        if cls == "ToolRack":
            mode, probe, extra = "precise", [a for a in up if a == "clb_0"] or up[:1], []
        else:
            mode = "simple"
        simple = LONG_PROBE if long_tool and (cls in LONG_RECIPES or "tip" in str(getattr(comp, "type", ""))) else PROBE["simple"]
        points = []
        for a in probe + side:
            p = world_xyz[a]
            pl, hole = (None, None) if a in side else over(p)   # a plate hole, or the station itself (a device top, a shelf)
            pmode = "precise" if a in side else mode
            points.append(dict(clb=a, plate=pl or under(p[:2]), hole=hole, xyz=[round(v, 1) for v in p[:3]],
                               height=round(p[2] - plates[pl]["top"], 1) if pl else None,
                               mode=pmode, jig=_jig(clb[a], a, pmode),
                               probe=PROBE["sideways"] if a in side else (simple if mode == "simple" else PROBE[mode])))
        on = [k for k in _tree(ws, comp.name)            # real things only: a collision_box is a keep-out
              if getattr(ws.components[k], "type", None) != "collision_box"]
        if comp.name not in on and _blocked_by_itself(points, foot.get(comp.name) or []):
            on = [comp.name] + on                       # a decapper, an SBS adapter: the block goes where it stands
        counts = {}
        for k in on:
            t = _nice(getattr(ws.components[k], "type", k))
            counts[t] = counts.get(t, 0) + 1
        fp = _held(ws, comp.name, foot) or foot.get(comp.name) or []
        if not fp:                                  # an adapter without a collision box: around its points
            xs, ys = [p["xyz"][0] for p in points], [p["xyz"][1] for p in points]
            fp = [[min(xs) - 25, min(ys) - 25, max(xs) - min(xs) + 50, max(ys) - min(ys) + 50, 0]]
        if len(fp) > 1:                             # one box per station: a tool rack's or a feeder's parts together
            x0, y0 = min(f[0] for f in fp), min(f[1] for f in fp)
            x1, y1 = max(f[0] + f[2] for f in fp), max(f[1] + f[3] for f in fp)
            fp = [[round(x0, 1), round(y0, 1), round(x1 - x0, 1), round(y1 - y0, 1), max(f[4] for f in fp)]]
        stations[alias] = dict(
            handle=alias, title=alias.replace("_", " "), recipe=cls, component=comp.name,
            component_type=getattr(comp, "type", None), mode=mode,
            probe=points[0]["probe"] if points else (simple if mode == "simple" else PROBE[mode]),
            calibration_name=cname, stored=len(stored.get(cname) or []),
            points=points, more=extra, footprint=fp,
            remove=[f"{n} × {t}" if n > 1 else t for t, n in counts.items()],
            # out of the MODEL: what stands on the station, never the station
            # itself. Its clb anchors are what the probe measures; taken out,
            # they lose their parent and resolve somewhere else (250 mm off).
            remove_components=[k for k in on if k != comp.name],
            plate=under(comp.assembly["body"].pose(anchor="center")[:2]) if "body" in comp.assembly else None,
            left_approach=getattr(r, "left_approach", None), base_distance=getattr(r, "base_distance", None),
            rail_step=getattr(r, "rail_step", None), rail_span=getattr(r, "rail_span", None))
    for alias, also in shares.items():
        stations[alias]["shares"] = also

    # simple stations first (the 20 mm rod, then the long one), then the tool racks (the offset probe), then sideways points
    rank = {PROBE["simple"]: 0, "probe_vertical_50": 0, LONG_PROBE: 1, "probe_vertical_150": 1,
            PROBE["precise"]: 2, "probe_vertical_offset_50": 2, "probe_horizontal": 3}
    order = sorted(stations, key=lambda h: rank.get(stations[h]["probe"], 3))
    rail = getattr(core, "rail_cfg", None) or {}
    out = dict(ok=True, project=launch.get("project_name") or os.path.basename(project_dir),
               main=os.path.abspath(main_py), scene=[os.path.relpath(p, project_dir) for p in scene],
               recipes=os.path.relpath(recipes_path, project_dir),
               calibration_file=str(cal_file) if cal_file else None,
               rail_axis=rail.get("axis"), plates=plates, stations=stations, order=order,
               rail=bool(rail) and getattr(core, "has_rail", True) is not False, rail_offset=((cfgs.get(getattr(core, "name", "core")) or {}).get("rail_cfg") or {}).get("offset"),
               robot=getattr(core, "name", "core"),
               recipe_errors=errors, source="derived")

    hook_file, hook = _hook(dict.fromkeys([project_dir, os.path.dirname(recipes_path)]))
    if hook:
        out = hook(out, ws, rcp) or out
        out["source"] = os.path.relpath(hook_file, project_dir)
    return out


def _exit(code=0):
    """Leave now — a normal exit joins dorna2's non-daemon sim-api
    thread and hangs with the answer already on stdout."""
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(json.dumps({"ok": False, "error": "usage: plan.py <path/to/main.py>"}))
        _exit(2)
    real_stdout, sys.stdout = sys.stdout, sys.stderr  # platform prints go to stderr; stdout is the answer
    try:
        res = build(sys.argv[1])
    except Exception as ex:
        traceback.print_exc()
        res = {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
    sys.stdout = real_stdout
    print(json.dumps(res))
    _exit(0 if res.get("ok") else 1)
