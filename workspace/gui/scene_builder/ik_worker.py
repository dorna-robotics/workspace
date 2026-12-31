"""Persistent IK worker for the builder's TCP drag — one per project.

Run BY the builder server as a subprocess (never imported: the builder
patches dorna2 with preview stubs). Builds the project's sim Workspace
ONCE, solves every recipe's reference (same as ref_solve), then answers
drag requests over stdin/stdout as JSON lines using THE recipe's own
``core.IK`` kwargs — rail sweep, approach side, reference branch, all
verbatim from recipes.j2.

Handshake (stdout, first line):
    {"ready": true, "recipes": {name: {"target_anchor": ..., "target_offset": [...],
        "target_solid_name": ..., "anchor_world": [...], "ref_joints": [...] | null}}}

Request  (stdin):  {"recipe": "anode", "offset": [x,y,z,a,b,c],
                    "params": {...}}   # optional per-SOLVE overrides:
                    # base_distance / rail_step / rail_span /
                    # left_approach / ref_joints / target_anchor (any
                    # anchor of the target solid), and tcp — the point
                    # the drag moves, xyzabc in the flange frame
                    # (default all zeros = the flange). Session scratch
                    # for the builder's parameter experiments — never
                    # persisted, never mutates the recipe's own row.
Response (stdout): {"ok": true, "status": 2, "joints": [...], "solids": {name: world_pose6}}

Live robot (the calibration page's 3D view):
Request  (stdin):  {"live": true} | {"live": true, "joints": [...]} (pose these instead:
                   a simulated calibration run's robot); either with "probe": type and
                   "jig": {"component", "clb", "mode"} → also "overlay": [{type, pose}]
                   (the probe on the changer, the calibration block on the point)
Response (stdout): {"ok": true, "core": name, "joints": [...], "solids": {...}}
                   — the REAL robot's joints (the core's own connection to
                   its scene ip: a sim Workspace still connects) through the
                   same FK the drag uses; {"ok": false, "error"} when the
                   robot has no ip or doesn't answer (reconnect at most every
                   LIVE_RETRY_S).
"""
import importlib
import json
import os
import pkgutil
import sys
import tempfile
from copy import deepcopy

import yaml
from workspace.j2 import render_text
from workspace.scene import load_scene, scene_paths


LIVE_RETRY_S = 5.0


def _pose6(solid, anchor=None):
    p = solid.pose(anchor=anchor) if anchor else solid.pose()
    return [float(v) for v in list(p)[:6]]


SIMPLE_SHIFT = -12.5    # simple mode: the block sits on one big pocket (+12.5 along the anchor's x)


def _overlay(core, ws, state, probe, jig):
    """What a calibration step adds to the picture, as [{type, pose}] in
    world: the probe on the robot's tool changer, and the calibration block
    on the point — centred on its small middle hole (precise: tool racks,
    hotels), or on one big pocket (simple). The probe is attached only for
    the reading: the worker's robot never keeps a tool it hasn't got."""
    out = []
    if probe and getattr(core, "has_tool_changer", False):
        comps = state.setdefault("probes", {})
        if probe not in comps:
            name = f"__overlay_{probe}"
            ws.add_component(name, {"type": probe, "has_tool_changer": True})
            comps[probe] = ws.components[name]
        comp = comps[probe]
        root = comp.assembly["tool_changer_tool_side"]
        root.attach_to(parent=core.tool_changer_robot_side, parent_anchor="tool_changer_connection",
                       child_anchor="tool_changer_connection", offset=[0, 0, 0, 0, 0, 0])
        try:
            out += [{"type": s.type, "pose": _pose6(s)} for s in comp.assembly.values()]
        finally:
            ws._detach_solid(root)
    if jig and jig.get("component") in ws.components and jig.get("clb"):
        comp = ws.components[jig["component"]]
        sol = next((s for s in comp.assembly.values() if jig["clb"] in s.anchors), None)
        if sol is not None:
            dx = SIMPLE_SHIFT if jig.get("mode") == "simple" else 0.0
            p = sol.pose(anchor=jig["clb"], offset=[dx, 0, 0, 0, 0, 0])
            out.append({"type": "calibration_block", "pose": [float(v) for v in list(p)[:6]]})
    return out


def _live(core, state, joints=None):
    """The real robot's joints — or ``joints`` given (a simulated run's
    robot) — posed through the sim core's FK."""
    import time
    if joints is not None:
        return _posed(core, joints)
    if not core.robot_ip:
        return {"ok": False, "error": "The system has no IP set."}
    client = core.dorna
    if not client.connected():
        now = time.monotonic()
        if now - state.get("tried", 0.0) < LIVE_RETRY_S:
            return {"ok": False, "error": f"The robot at {core.robot_ip} doesn't answer."}
        state["tried"] = now
        if not client.recover():
            return {"ok": False, "error": f"The robot at {core.robot_ip} doesn't answer."}
    joints = client.joint()
    if not isinstance(joints, (list, tuple)) or any(j is None for j in joints):
        return {"ok": False, "error": f"The robot at {core.robot_ip} sent no joints yet."}
    return _posed(core, joints)


def _riders(core):
    """The components attached to the robot (a camera on robot_A5, a
    mounted tool): they move with it, so the view needs their poses too —
    the "__overlay_" probes are the overlay's, not the scene's."""
    mine = {id(s) for s in core.assembly.values()}
    out = {}
    for name, comp in core.workspace.components.items():
        if name == core.name or name.startswith("__overlay_"):
            continue
        sols = (getattr(comp, "assembly", None) or {}).values()
        if any(id((s.parent or {}).get("parent_solid")) in mine for s in sols):
            out[name] = {sn: _pose6(s) for sn, s in comp.assembly.items()}
    return out


def _inputs(core):
    """The real robot's 16 inputs (the probe's is in7), or None when it isn't connected."""
    try:
        if not core.dorna.connected():
            return None
        return [core.dorna.val(f"in{i}") for i in range(16)]
    except Exception:
        return None


def _posed(core, joints):
    core.robot_api.joints = [float(j) for j in joints]
    core.update_pose()
    return {"ok": True, "core": core.name, "joints": core.robot_api.joints,
            "solids": {sn: _pose6(s) for sn, s in core.assembly.items()},
            "riders": _riders(core), "inputs": _inputs(core)}


def main(project_dir):
    # stdout is the PROTOCOL channel — everything the platform prints
    # during Workspace build / recipe init / IK goes to stderr.
    proto = sys.stdout
    sys.stdout = sys.stderr
    project_dir = os.path.abspath(project_dir)
    sys.path.insert(0, project_dir)
    comp_dir = os.path.join(project_dir, "components")
    if os.path.isdir(comp_dir):
        # the canonical main.py's walk: into each component's folder
        for mod in pkgutil.walk_packages([comp_dir], prefix="components."):
            if not mod.name.rsplit(".", 1)[-1].startswith("_"):
                importlib.import_module(mod.name)

    with open(os.path.join(project_dir, "launch.yaml")) as f:
        launch = yaml.safe_load(f) or {}
    cfgs = load_scene(scene_paths(project_dir, launch))     # workspace/scene.py — the one reader
    for cfg in cfgs.values():
        if isinstance(cfg, dict):
            cfg["simulation"] = True

    fd, tmp = tempfile.mkstemp(prefix="builder_ik_", suffix=".yaml")
    os.close(fd)
    try:
        with open(tmp, "w") as f:
            yaml.safe_dump(cfgs, f, sort_keys=False)
        from workspace.workspace import Workspace
        ws = Workspace(config_path=[tmp], port=5997)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    core = ws.components["core"]

    # recipe defs: class DEFAULTS merged with recipes.j2 kwargs — the
    # exact prm a Recipe.__init__ would see. Instantiate each (solves /
    # passes through ref_joints) so the drag seeds from the recipe's
    # own reference branch.
    rp = os.path.join(project_dir, launch.get("recipes", "recipes.j2"))
    defs = yaml.safe_load(render_text(open(rp).read(), os.path.dirname(rp))) or {}
    recipes, info = {}, {}
    for name, spec in defs.items():
        try:
            mod_name, cls_name = (spec or {}).get("class", "").rsplit(".", 1)
            cls = getattr(importlib.import_module(mod_name), cls_name)
            kwargs = dict((spec or {}).get("kwargs") or {})
            prm = deepcopy(getattr(cls, "DEFAULTS", {}))
            prm.update(kwargs)
            comp_name = kwargs.pop("component", None)
            comp = ws.components[comp_name] if comp_name else None
            # A recipe whose reference solve fails (out of the rail's reach,
            # no IK) still gets its row: its settings are what the builder
            # is there to change. Its ref is None (the drag solves from the
            # live joints) and its error goes with it.
            err = None
            try:
                r = cls(workspace=ws, core=core, component=comp, **kwargs)
                rj = getattr(r, "ref_joints", None)
            except Exception as ex:             # noqa: BLE001 — shown, still editable
                rj, err = None, f"{type(ex).__name__}: {ex}"
            row = {
                "component": comp_name,
                "target_solid_name": prm.get("target_solid_name", "body"),
                "target_anchor": prm.get("target_anchor", "center"),
                "target_offset": prm.get("target_offset", [0, 0, 50, 0, 180, 0]),
                "base_distance": prm.get("base_distance", 350),
                "rail_step": prm.get("rail_step", 0),
                "rail_span": prm.get("rail_span", 0),
                "left_approach": prm.get("left_approach", True),
                "ref_joints": [float(v) for v in rj] if rj is not None else None,
            }
            if comp is not None:
                solid = comp.assembly[row["target_solid_name"]]
                row["anchor_world"] = _pose6(solid, row["target_anchor"])
                # every anchor of the target solid — the builder can
                # move the drag to any of them (params.target_anchor)
                row["anchors"] = {a: _pose6(solid, a) for a in solid.anchors}
                recipes[name] = (row, solid)
            if err:
                row["error"] = err
            info[name] = row
        except Exception as ex:
            info[name] = {"error": f"{type(ex).__name__}: {ex}"}

    print(json.dumps({"ready": True, "recipes": info}), file=proto, flush=True)

    live_state = {}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("live"):
                out = _live(core, live_state, req.get("joints"))
                if out.get("ok") and (req.get("probe") or req.get("jig")):
                    try:
                        out["overlay"] = _overlay(core, ws, live_state, req.get("probe"), req.get("jig"))
                    except Exception as ex:
                        out["overlay_error"] = f"{type(ex).__name__}: {ex}"
                print(json.dumps(out), file=proto, flush=True)
                continue
            name = req["recipe"]
            row, solid = recipes[name]
            # Per-solve overrides — copy, never mutate the stored row.
            prm = dict(row)
            for k in ("base_distance", "rail_step", "rail_span",
                      "left_approach", "ref_joints", "target_anchor"):
                if k in (req.get("params") or {}):
                    prm[k] = req["params"][k]
            offset = req.get("offset") or prm["target_offset"]
            # The point the drag moves, in the flange frame: the flange
            # itself (all zeros, the default) or a builder-only tcp.
            tcp = (req.get("params") or {}).get("tcp") or [0, 0, 0, 0, 0, 0]
            J, C = core.IK(
                target_solid=solid,
                target_anchor=prm["target_anchor"],
                target_offset=[float(v) for v in offset],
                tool_solid=core.robot_flange,
                tool_anchor="output",
                tool_offset=[float(v) for v in tcp],
                base_distance=prm["base_distance"],
                rail_step=prm["rail_step"],
                rail_span=prm["rail_span"],
                ref_joints=prm["ref_joints"],
                left_approach=prm["left_approach"],
            )
            out = {"ok": C == 2, "status": int(C)}
            if C == 2 and J is not None:
                out["joints"] = [float(v) for v in J]
                core.robot_api.joints = list(out["joints"])
                core.update_pose()
                out["solids"] = {sn: _pose6(s) for sn, s in core.assembly.items()}
            print(json.dumps(out), file=proto, flush=True)
        except Exception as ex:
            print(json.dumps({"ok": False, "error": f"{type(ex).__name__}: {ex}"}),
                  file=proto, flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
