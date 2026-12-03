"""Making a project: a new one from the starter project (examples/base) on
a chassis (scenes/core/<chassis>.j2), in the projects folder, registered
with the orchestrator — for the AI's create_project. And where a project's
folder is (github.py).

A project is a registry card (``Orchestrator.workspaces[name]``) plus its
FOLDER, the parent of ``path_to_file`` (main.py). New projects land in the
projects folder — ``~/Downloads/projects`` on the bench, the convention every
real project follows (CLAUDE.md), or ``WORKSPACE_PROJECTS_DIR``. What the
server makes is handed to the invoking user (SUDO_UID): the GUI runs as
root, the projects belong to the operator.
"""
from __future__ import annotations

import os
import re
import shutil
import threading
from concurrent.futures import Future
from typing import Dict

from gui.data_home import _invoker

GUI_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WS_ROOT = os.path.dirname(GUI_DIR)              # workspace/
REPO_ROOT = os.path.dirname(WS_ROOT)            # the platform repository
SEED_DIR = os.path.join(REPO_ROOT, "examples", "base")
CHASSIS_DIR = os.path.join(REPO_ROOT, "scenes", "core")
CHASSIS = {"core_500": "Core 500", "core_1000": "Core 1000"}
COPY_SKIP = {"log", "records", "replays", "captures", "_uploads", "__pycache__", ".git"}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ProjectError(ValueError):
    """A refusal shown as is."""


# ---------------------------------------------------------------- registry access
#
# Callers run these functions in an executor thread (copies block). The registry (orch.workspaces) belongs to the IOLoop —
# its status and websocket code iterate it — so every registry change is
# handed to the loop (on_loop), and one lock covers each whole mutation, so
# two requests never pick the same name, folder or port.

LOCK = threading.RLock()
_LOOP = None


def locked(fn):
    """One mutation at a time: name, folder and port are picked and taken
    under LOCK."""
    import functools

    @functools.wraps(fn)
    def run(*a, **kw):
        with LOCK:
            return fn(*a, **kw)
    return run


def set_loop(loop) -> None:
    global _LOOP
    _LOOP = loop


def on_loop(fn, *args, **kwargs):
    """``fn(*args)`` on the IOLoop, waited for from an executor thread."""
    loop = _LOOP
    if loop is None or loop.is_closed():
        return fn(*args, **kwargs)
    try:
        import asyncio
        if asyncio.get_running_loop() is loop:
            return fn(*args, **kwargs)
    except RuntimeError:
        pass
    fut: Future = Future()

    def call():
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as e:   # handed back to the caller's thread
            fut.set_exception(e)
    loop.call_soon_threadsafe(call)
    return fut.result(timeout=60)


def projects_dir() -> str:
    env = os.environ.get("WORKSPACE_PROJECTS_DIR", "").strip()
    if env:
        path = os.path.expanduser(env)
    else:
        _, pw = _invoker()
        home = pw.pw_dir if pw else os.path.expanduser("~")
        path = os.path.join(home, "Downloads", "projects")
    os.makedirs(path, exist_ok=True)
    give_back(path, recursive=False)
    return path


def give_back(path: str, recursive: bool = True) -> None:
    """Hand ``path`` (and its tree) to the user who ran sudo. Best effort."""
    if os.geteuid() != 0:
        return
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid is None:
        return
    uid, gid = int(uid), int(gid) if gid is not None else -1
    try:
        os.lchown(path, uid, gid)
        if recursive and os.path.isdir(path) and not os.path.islink(path):
            for root, dirs, files in os.walk(path):
                for n in dirs + files:
                    os.lchown(os.path.join(root, n), uid, gid)
    except OSError:
        pass


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise ProjectError("A project name is letters, digits, - _ . (up to 64), "
                           "starting with a letter or digit.")
    return name


def project_dir(ws) -> str:
    d = os.path.dirname(ws.path_to_file or "")
    if not d:
        raise ProjectError("This project has no folder on this machine.")
    return os.path.realpath(d)


def unique_name(orch, base: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("._-") or "project"
    base = base[:56]
    root = projects_dir()
    name, i = base, 2
    while name in orch.workspaces or os.path.exists(os.path.join(root, name)):
        name, i = f"{base}_{i}", i + 1
    return name


def _free_target(orch, name: str) -> str:
    if name in orch.workspaces:
        raise ProjectError(f"A project named {name} already exists.")
    target = os.path.join(projects_dir(), name)
    if os.path.exists(target):
        raise ProjectError(f"{target} already exists.")
    return target


def _free_port(orch, start: int = 5010) -> int:
    """The lowest port from ``start`` no registered project (nor the
    orchestrator) uses."""
    used = {ws.port for ws in orch.workspaces.values()} | {getattr(orch, "_orch_port", None)}
    port = start
    while port in used:
        port += 1
    return port


def _register(orch, name: str, main_py: str, label: str = "") -> Dict:
    def add():
        port = _free_port(orch)
        orch.add_workspace(name, main_py, port, label=label, sync_remote=False, persist=True)
        return port
    port = on_loop(add)
    return {"name": name, "path_to_file": main_py, "port": port}


# ---------------------------------------------------------------- new

def _set_launch_key(text: str, key: str, value: str) -> str:
    pat = re.compile(rf"^({re.escape(key)}:\s*)(\S.*?)(\s*#.*)?$", re.M)
    if pat.search(text):
        return pat.sub(lambda m: f"{m.group(1)}{value}{m.group(3) or ''}", text, count=1)
    return text + f"\n{key}: {value}\n"


BENCH = """{{# THIS unit's values — git-ignored, one per unit (robot). {chassis}.j2
   imports it:  {{% import "bench.j2" as bench %}} ... ip: "{{{{ bench.robot_ip }}}}"
   The project's files are shared by every unit that has it (GitHub); a
   unit's own addresses, serial ports and measured offsets live here only.
   New unit: copy bench.example.j2 to bench.j2 and fill it in. A device
   added to layout.j2 puts its address here too. #}}

{{# simulation — robot_sim: the robot ({chassis}.j2) #}}
{{% set robot_sim = {sim} %}}

{{# addresses #}}
{{% set robot_ip  = "{ip}" %}}
"""


def _unit_values(scene_dir: str, chassis: str, src_chassis: str) -> None:
    """The chassis copied with its unit-specific values (simulation, the
    robot's address) read from scene/bench.j2 — git-ignored, so several units
    share one project — and bench.example.j2, the committed template."""
    with open(src_chassis) as f:
        text = f.read()
    head = '  simulation: true\n  ip: ""\n'
    if head not in text:
        raise ProjectError(f"The {chassis} chassis template has changed — its core block isn't recognised.")
    text = text.replace(head, '  simulation: {{ bench.robot_sim }}\n  ip: "{{ bench.robot_ip }}"\n', 1)
    text = text.replace("\ncore:\n", '\n{%- import "bench.j2" as bench -%}\ncore:\n', 1)
    with open(os.path.join(scene_dir, f"{chassis}.j2"), "w") as f:
        f.write(text)
    for fn in ("bench.j2", "bench.example.j2"):
        with open(os.path.join(scene_dir, fn), "w") as f:
            f.write(BENCH.format(chassis=chassis, sim="true", ip=""))


@locked
def new_project(orch, chassis: str, name: str = "") -> Dict:
    if chassis not in CHASSIS:
        raise ProjectError(f"Choose one of: {', '.join(CHASSIS.values())}.")
    src_chassis = os.path.join(CHASSIS_DIR, f"{chassis}.j2")
    if not os.path.isdir(SEED_DIR) or not os.path.isfile(src_chassis):
        raise ProjectError("The project seed is missing from this installation.")
    name = check_name(name) if name else unique_name(orch, chassis.replace("_", ""))
    target = _free_target(orch, name)
    shutil.copytree(SEED_DIR, target, ignore=shutil.ignore_patterns(*COPY_SKIP))
    try:
        scene_dir = os.path.join(target, "scene")
        for f in os.listdir(scene_dir):
            if f.startswith("core_") and f.endswith(".j2"):
                os.remove(os.path.join(scene_dir, f))
        _unit_values(scene_dir, chassis, src_chassis)
        lp = os.path.join(target, "launch.yaml")
        with open(lp) as f:
            text = f.read()
        text = _set_launch_key(text, "project_name", name)
        text = _set_launch_key(text, "scene", f"[scene/{chassis}.j2, scene/layout.j2]")
        with open(lp, "w") as f:
            f.write(text)
        layout = os.path.join(scene_dir, "layout.j2")
        with open(layout) as f:
            text = f.read()
        with open(layout, "w") as f:
            f.write(text.replace("base — layout on the shared core_500 chassis.",
                                 f"{name} — layout on the shared {chassis} chassis."))
        give_back(target)
        out = _register(orch, name, os.path.join(target, "main.py"), label=CHASSIS[chassis])
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return {"status": "ok", "added": [out]}
