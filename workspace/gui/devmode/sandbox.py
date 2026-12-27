"""The Sandbox tab: a project's tests, each a small workflow of its own.

A test is a folder ``sandbox/<slug>/`` in the project, run like bna's
sub-projects: its own ``main.py`` (the canonical one) and ``launch.yaml``,
borrowing the project's scene, recipes, parts (``components`` is a link to
the project's) and calibration (``core_dir: ../../core``), with its own
actions, screens, log and results::

    sandbox/<slug>/
      sandbox.yaml   title, line (what it tests, in one short line)
      launch.yaml    the project's scene / recipes / core, this test's actions and screens;
                     ``simulation: all`` while the tab's Simulation switch is on
      main.py        the canonical entry point
      checks.py      the project's checks
      actions.py     the test (Start, its steps, Park)
      hmi/           its screens: default.j2 (its settings), setup.js, pendant.js
      components     → ../../components (when the project has its own parts)

Each test is a workspace of the orchestrator (``<project>.sandbox.<slug>``,
not saved in its list, not a card on the Projects page): Launch, Start,
Pause, Park, Kill and the live view are the ones every project has. Only
one of a project and its tests runs at a time (the orchestrator's launch
refuses otherwise).

    tests(project_dir)                      → [{slug, title, line, updated, simulation}]
    create(project_dir, title, line)        → slug (the folder, ready for its actions)
    set_simulation(project_dir, slug, on)
    ws_name(project, slug)                  → the orchestrator's name for it
"""
import os
import re
import shutil
from pathlib import Path

import yaml

DIR = "sandbox"
SEP = ".sandbox."
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,40}$")


class SandboxError(ValueError):
    pass


def ws_name(project: str, slug: str) -> str:
    return f"{project}{SEP}{slug}"


def parent_of(ws: str):
    """The project a test's workspace name belongs to, else None."""
    return ws.split(SEP, 1)[0] if SEP in ws else None


def _dir(proj, slug) -> Path:
    if not SLUG_RE.match(slug or ""):
        raise SandboxError(f"not a test's name: {slug!r}")
    return Path(proj) / DIR / slug


def _yaml(path: Path) -> dict:
    try:
        return yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _updated(d: Path) -> float:
    """The newest change to the test's own files (not its log or results)."""
    newest = 0.0
    for f in d.rglob("*"):
        rel = f.relative_to(d).parts
        if rel[0] in ("log", "results", "rec", "__pycache__") or not f.is_file() or f.is_symlink():
            continue
        newest = max(newest, f.stat().st_mtime)
    return newest


def tests(proj) -> list:
    root = Path(proj) / DIR
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or not SLUG_RE.match(d.name) or not (d / "main.py").is_file():
            continue
        meta = _yaml(d / "sandbox.yaml")
        launch = _yaml(d / "launch.yaml")
        out.append({"slug": d.name, "title": str(meta.get("title") or d.name.replace("_", " ")),
                    "line": str(meta.get("line") or ""), "updated": _updated(d),
                    "simulation": str(launch.get("simulation", "")).lower() == "all",
                    "main": str(d / "main.py")})
    out.sort(key=lambda t: -t["updated"])
    return out


def _slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:40] or "test"
    return s if s[0].isalnum() else "t" + s


_ACTIONS = '''"""{title}: {line}

A sandbox test of the project above (the knowledge template
templates/sandbox.md): Start, the test, Park. Its recipes, parts and
calibration are the project's; this file holds only the test's own steps.
"""

from __future__ import annotations

from workspace.bt import Action, predicate

started = predicate("started")
tested  = predicate("tested")
parked  = predicate("parked")


def setup(**kwargs):
    def goal(state):
        return (parked.name,) in state

    return {{"initial_facts": frozenset(), "goal": goal, "objects": {{}}}}


class Start(Action):
    params       = []
    duration     = 5
    resource     = "robot"
    START_JOINTS = [0, 45, -90, 0, -45, 0, 100]

    def pre(self):
        return ~started()

    def eff(self):
        return {{"started": (+started(),)}}

    def execute(self):
        rt, rcp, ws = self.ctx.runtime, self.ctx.recipes, self.ctx.workspace
        core = ws.components["core"]
        rt.motor(1)
        if core.has_rail:
            rt.step("homing rail")
            if not rcp["robot"].set_axis_with_stop(core.rail_cfg):
                rt.step(f"Homing the rail failed — robot {{core.dorna.state}}: {{core.dorna.msg or 'no message'}}. "
                        "Release the E-stop and clear the robot (Disable alarm), then Kill and Launch.",
                        level="error")
                return "killed"
        rcp["robot"].park(joint=self.START_JOINTS)
        return "started"


class Test(Action):
    """The test: its moves and readings here (the templates' code)."""
    params   = []
    duration = 10
    resource = "robot"

    def pre(self):
        return started() & ~tested()

    def eff(self):
        return {{"tested": (+tested(),)}}

    def execute(self):
        self.ctx.runtime.step("the test has no steps yet")
        return "tested"


class Park(Action):
    params      = []
    duration    = 5
    resource    = "robot"
    tool        = None
    PARK_JOINTS = [0, 90, 0, 0, 0, 0, 100]

    def pre(self):
        return tested() & ~parked()

    def eff(self):
        return {{"parked": (+parked(),)}}

    def execute(self):
        self.ctx.recipes["robot"].park(joint=self.PARK_JOINTS)
        return "parked"


class OperatorPark(Park):
    """Operator-initiated park — fires on the Park button, outside the plan."""
    trigger = "park"

    def pre(self):
        return started() & ~parked()


ROUTE = [Start, Test, Park]
'''

_CHECKS = '''"""This test uses the project's checks (../../checks.py)."""
import importlib.util
from pathlib import Path

_f = Path(__file__).resolve().parents[2] / "checks.py"
if _f.is_file():
    _spec = importlib.util.spec_from_file_location("project_checks", _f)
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    Checks = _mod.Checks
else:
    class Checks:
        def __init__(self, rcp, rt, **kwargs):
            self.rcp, self.rt = rcp, rt

        def register(self, runner) -> None:
            pass
'''


def _main_py(proj: Path) -> str:
    """The canonical entry point: the project's own main.py."""
    return (proj / "main.py").read_text()


def create(proj, title: str, line: str = "", actions: str = "") -> str:
    """A new test's folder, everything in it but the test itself: the
    project's scene, recipes, parts and calibration borrowed; actions.py a
    Start / Test / Park to write the test into (or ``actions`` given)."""
    proj = Path(proj)
    title = (title or "").strip()
    if not title:
        raise SandboxError("name the test")
    base = _yaml(proj / "launch.yaml")
    if not base.get("scene") or not base.get("recipes"):
        raise SandboxError("the project's launch.yaml names no scene or recipes")
    slug, n = _slug(title), 2
    while (proj / DIR / slug).exists():
        slug, n = f"{_slug(title)}_{n}", n + 1
    d = _dir(proj, slug)
    scene = base["scene"] if isinstance(base["scene"], list) else [base["scene"]]
    up = lambda p: p if os.path.isabs(str(p)) else f"../../{p}"
    core = base.get("core_dir") or "core"
    launch = {
        "project_name": f"{base.get('project_name') or proj.name} · {title}",
        "port": int(base.get("port") or 5010),
        "scene": [up(p) for p in scene],
        "recipes": up(base["recipes"]),
        "actions": "actions.py",
        "checks": "checks.py",
        "core_dir": up(core),
        "records": "results",
        "folders": [{"key": "results", "label": "Results", "path": "results", "read_only": False},
                    {"key": "log", "label": "Log", "path": "log", "read_only": True}],
        "plan_window": 1,
        "scheduler": str(base.get("scheduler") or "cpsat"),
        "default": "hmi/default.j2",
        "simulation": "all",
    }
    try:
        (d / "hmi").mkdir(parents=True)
        (d / "sandbox.yaml").write_text(yaml.safe_dump({"title": title, "line": (line or "").strip()},
                                                      sort_keys=False, allow_unicode=True))
        (d / "launch.yaml").write_text(
            f"# A sandbox test of {proj.name}: the project's scene, recipes, parts and calibration,\n"
            "# this folder's actions and screens. simulation: all while the Sandbox tab's switch is on.\n"
            + yaml.safe_dump(launch, sort_keys=False, allow_unicode=True))
        (d / "main.py").write_text(_main_py(proj))
        (d / "checks.py").write_text(_CHECKS)
        (d / "actions.py").write_text(actions or _ACTIONS.format(title=title, line=line or "what it tests"))
        (d / "hmi" / "default.j2").write_text("# the test's settings: one line each, name: default\n")
        if (proj / "components").is_dir():
            os.symlink("../../components", d / "components")
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return slug


def set_simulation(proj, slug: str, on: bool) -> None:
    """launch.yaml's ``simulation: all`` line, on or off; the rest of the
    file as it is."""
    f = _dir(proj, slug) / "launch.yaml"
    text = f.read_text()
    lines = [l for l in text.splitlines() if not re.match(r"^simulation\s*:", l)]
    if on:
        lines.append("simulation: all")
    f.write_text("\n".join(lines) + "\n")
