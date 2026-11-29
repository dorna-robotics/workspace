"""The rail on the Calibration page — subprocess tool, like plan.py.

Run BY the GUI server (never imported into it):

    python3 rail.py <path/to/main.py> status
        Is the rail homed? Read from the robot itself — its homed output
        (dorna2 ``is_homed``: output ``axis + 8``) over a short connection to
        the ``ip:`` in the project's scene. Nothing is built, nothing moves.

    python3 rail.py <path/to/main.py> home
        Home the rail now: the project's bench built as ``main.py`` builds it
        (``Bench``), the robot alone switched to real, motor on, then
        ``Core.home_rail()`` — the operator's Home Rail, the same code.

Either way one JSON object is printed as the last line of stdout.
"""
import importlib
import json
import os
import pkgutil
import sys

VIEW_PORT = 5998        # the bench's Display has nowhere to stream here; any free port


def _core_cfg(project_dir):
    from workspace.recipes.solve import load_launch
    from workspace.scene import load_scene, scene_paths
    scene = load_scene(scene_paths(project_dir, load_launch(project_dir)))
    return next((c for c in scene.values() if isinstance(c, dict) and c.get("type") == "core"), None) or {}


def _where(core):
    """(rail axis, robot ip) — or a reason there is nothing to ask. The scene's
    core settings sit over Core.DEFAULTS, as Core itself merges them (a scene
    names the rail type; the axis comes from the defaults)."""
    from workspace.components.core.core import Core
    if not core.get("has_rail", Core.DEFAULTS["has_rail"]):
        return None, None, "This project's robot has no rail."
    rail = {**Core.DEFAULTS["rail_cfg"], **(core.get("rail_cfg") or {})}
    ip = str(core.get("ip") or "").strip()
    if not ip:
        return int(rail["axis"]), None, "The robot has no IP set — set it in the robot's settings first."
    return int(rail["axis"]), ip, None


def status(project_dir):
    axis, ip, why = _where(_core_cfg(project_dir))
    if why:
        return {"ok": True, "known": False, "why": why, "rail": axis is not None}
    from dorna2 import Dorna
    robot = Dorna()
    try:
        if not robot.connect(host=ip, timeout=3):
            return {"ok": True, "known": False, "rail": True, "why": f"The robot at {ip} doesn't answer."}
        return {"ok": True, "known": True, "rail": True, "axis": axis, "ip": ip,
                "homed": robot.is_homed(index=axis)}
    finally:
        try:
            robot.close()
        except Exception:
            pass


def home(project_dir):
    axis, ip, why = _where(_core_cfg(project_dir))
    if why:
        return {"ok": False, "error": why}
    sys.path.insert(0, project_dir)
    if os.path.isdir(os.path.join(project_dir, "components")):      # the project's own parts, as main.py
        for m in pkgutil.walk_packages([os.path.join(project_dir, "components")], prefix="components."):
            importlib.import_module(m.name)
    from workspace.bt import Bench
    bench = Bench(project_dir, port=VIEW_PORT)
    core = bench.core
    core.simulation(False)              # the real robot; every other device as the scene says
    bench.rt.motor(1)
    homed = bool(core.home_rail())
    return {"ok": True, "homed": homed, "axis": axis, "ip": ip}


def main():
    if len(sys.argv) != 3 or sys.argv[2] not in ("status", "home"):
        print(json.dumps({"ok": False, "error": "usage: rail.py <main.py> status|home"}))
        return 2
    project_dir = os.path.dirname(os.path.abspath(sys.argv[1]))
    os.chdir(project_dir)
    try:
        out = (status if sys.argv[2] == "status" else home)(project_dir)
    except Exception as e:                       # noqa: BLE001 — the page shows why
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out), flush=True)
    os._exit(0)                                  # the bench's threads (Display, bus) don't hold the process


if __name__ == "__main__":
    sys.exit(main())
