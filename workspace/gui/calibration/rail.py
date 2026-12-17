"""The rail on the Calibration page — subprocess tool, like plan.py.

Run BY the GUI server (never imported into it):

    python3 rail.py <path/to/main.py> status
        Is the rail homed? Read from the robot itself — its homed output
        (dorna2 ``is_homed``: output ``axis + 8``) over a short connection to
        the ``ip:`` in the project's scene. Nothing is built, nothing moves.
        Also the robot's name and its scene ``simulation`` (the page's switch);
        the homed output is the hardware's either way.

    python3 rail.py <path/to/main.py> home
        Home the rail now. Simulated robot (its scene ``simulation``): nothing
        is built and nothing moves — the simulated rail is always homed. Real:
        the project's bench built as ``main.py`` builds it (``Bench``), the
        robot alone switched to real, motor on, then ``Core.home_rail()`` —
        the operator's Home Rail, the same code.

    python3 rail.py <path/to/main.py> attach | release
        The tool changer locked / unlocked (core tool_changer_cfg's output
        rows), for a probe mounted by hand. Refused on a simulated robot.

    python3 rail.py <path/to/main.py> halt
        Stop the robot and put the rail's own PID back — the server runs it
        when a home failed or ran out of time (see ``halt``).

Each prints one JSON object as the last line of stdout.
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
    return next(((n, c) for n, c in scene.items() if isinstance(c, dict) and c.get("type") == "core"), ("core", {}))


def _sim(core):
    from workspace.components.core.core import Core
    return core.get("simulation", Core.DEFAULTS["simulation"]) is not False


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
        return int(rail["axis"]), None, "The system has no IP set. Set it in the system's settings first."
    return int(rail["axis"]), ip, None


def status(project_dir):
    name, core = _core_cfg(project_dir)
    who = {"robot": name, "sim": _sim(core)}
    axis, ip, why = _where(core)
    if why:
        return {"ok": True, "known": False, "why": why, "rail": axis is not None, **who}
    from dorna2 import Dorna
    robot = Dorna()
    try:
        if not robot.connect(host=ip, timeout=3):
            return {"ok": True, "known": False, "rail": True, "why": f"The robot at {ip} doesn't answer.", **who}
        return {"ok": True, "known": True, "rail": True, "axis": axis, "ip": ip,
                "homed": robot.is_homed(index=axis), **who}
    finally:
        try:
            robot.close()
        except Exception:
            pass


def home(project_dir):
    _name, core = _core_cfg(project_dir)
    if _sim(core):
        return {"ok": True, "homed": True, "sim": True}
    axis, ip, why = _where(core)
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
    return {"ok": True, "homed": homed, "axis": axis, "ip": ip, "sim": False}


def halt(project_dir):
    """Stop the robot after a homing that failed or was killed: the
    controller runs a move to its end once it has it, whoever sent it
    has gone. Then the rail's own PID back on — a homing stopped part way
    leaves the soft homing PID on the axis. Under an alarm the controller
    refuses the PID: said so, for the operator to clear the alarm and home
    again."""
    from workspace.components.core.core import Core
    _name, core = _core_cfg(project_dir)
    axis, ip, why = _where(core)
    if ip is None:
        return {"ok": False, "error": why}
    rail = {**Core.DEFAULTS["rail_cfg"], **(core.get("rail_cfg") or {})}
    from dorna2 import Dorna
    robot = Dorna()
    try:
        if not robot.connect(host=ip, timeout=3):
            return {"ok": False, "error": f"The robot at {ip} doesn't answer."}
        robot.halt()
        alarm = robot.get_alarm()
        if alarm:
            return {"ok": True, "halted": True, "pid_restored": False, "alarm": alarm}
        want = [float(rail[k]) for k in ("p", "i", "d", "threshold", "duration")]
        robot.set_pid(index=axis, p=rail["p"], i=rail["i"], d=rail["d"],
                      threshold=rail["threshold"], duration=rail["duration"])
        got = robot.get_pid(index=axis)
        restored = (isinstance(got, (list, tuple)) and len(got) >= 5
                    and all(abs(float(g) - w) <= 1e-6 for g, w in zip(got, want)))
        return {"ok": True, "halted": True, "pid_restored": restored, "alarm": 0}
    finally:
        try:
            robot.close()
        except Exception:
            pass


def _tool_io(project_dir, which):
    """The tool changer's own lock / unlock sequence (core tool_changer_cfg
    output_attach / output_detach: [pin, value, wait s] rows, in order —
    what the robot's Tool buttons fire), played on the real robot. A
    simulated robot is left alone."""
    import time
    from workspace.components.core.core import Core
    _name, core = _core_cfg(project_dir)
    if _sim(core):
        return {"ok": False, "error": "The system is simulated. Switch it to Real system to work the tool changer."}
    if not core.get("has_tool_changer", Core.DEFAULTS["has_tool_changer"]):
        return {"ok": False, "error": "This robot has no tool changer."}
    ip = str(core.get("ip") or "").strip()
    if not ip:
        return {"ok": False, "error": "The system has no IP set."}
    cfg = {**Core.DEFAULTS["tool_changer_cfg"], **(core.get("tool_changer_cfg") or {})}
    rows = cfg["output_attach" if which == "attach" else "output_detach"]
    from dorna2 import Dorna
    robot = Dorna()
    try:
        if not robot.connect(host=ip, timeout=3):
            return {"ok": False, "error": f"The robot at {ip} doesn't answer."}
        for pin, val, wait in rows:
            if pin is None or val is None:
                continue
            robot.play(timeout=5, cmd="output", **{f"out{int(pin)}": int(val)})
            if wait:
                time.sleep(float(wait))
        return {"ok": True, "done": which}
    finally:
        try:
            robot.close()
        except Exception:
            pass


COMMANDS = {"status": status, "home": home, "halt": halt,
            "attach": lambda d: _tool_io(d, "attach"), "release": lambda d: _tool_io(d, "release")}


def main():
    if len(sys.argv) != 3 or sys.argv[2] not in COMMANDS:
        print(json.dumps({"ok": False, "error": "usage: rail.py <main.py> status|home|halt|attach|release"}))
        return 2
    project_dir = os.path.dirname(os.path.abspath(sys.argv[1]))
    os.chdir(project_dir)
    try:
        out = COMMANDS[sys.argv[2]](project_dir)
    except Exception as e:                       # noqa: BLE001 — the page shows why
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out), flush=True)
    os._exit(0)                                  # the bench's threads (Display, bus) don't hold the process


if __name__ == "__main__":
    sys.exit(main())
