"""Project management for the main page — new, import, copy, rename,
delete, thumbnails.

A project is a registry card (``Orchestrator.workspaces[name]``) plus
its FOLDER, the parent of ``path_to_file`` (main.py). New and imported
projects land in the projects folder — ``~/Downloads/projects`` on the
bench, the convention every real project follows (CLAUDE.md), or
``WORKSPACE_PROJECTS_DIR``. A folder is only ever moved or renamed
when it is the project's OWN: not inside the platform's repository
(examples/*) and not holding or held by another registered project
(a repository with several projects, e.g. bna/_bna). Otherwise only
the card changes, and the answer says why.

Delete never removes files: the folder moves to
``~/.workspace/trash/<name>-<stamp>``.

Everything the server makes is handed to the invoking user (SUDO_UID)
— the GUI runs as root, the projects belong to the operator.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import zipfile
from concurrent.futures import Future
from typing import Dict, List, Optional

from gui.data_home import data_path, _invoker

GUI_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WS_ROOT = os.path.dirname(GUI_DIR)              # workspace/
REPO_ROOT = os.path.dirname(WS_ROOT)            # the platform repository
SEED_DIR = os.path.join(REPO_ROOT, "examples", "base")
CHASSIS_DIR = os.path.join(REPO_ROOT, "scenes", "core")
CHASSIS = {"core_500": "Core 500", "core_1000": "Core 1000"}

THUMB_REL = os.path.join(".workspace", "thumb.png")
THUMB_MAX_BYTES = 4 * 1024 * 1024

# An import whose "Also save it to GitHub" box was left unticked: its folder is
# listed in this file (outside every project, so git never sees it), which keeps
# github.first_version() from saving it by itself; a person's Save to GitHub
# (github.save / push) takes it off the list.
GITHUB_HOLD_FILE = "github-not-saved.json"
# The first version of this used a mark inside the project; it is only removed now.
GITHUB_HOLD_REL = os.path.join(".workspace", "github-not-saved")
_hold_lock = threading.Lock()

# What a copy leaves behind: the run's output and the console, not the project.
COPY_SKIP = {"log", "records", "replays", "captures", "_uploads", "__pycache__", ".git"}
# The seed is an example, and an example can have been launched here: its
# calibration and caches, inputs and totals are not a new project's.
SEED_SKIP = COPY_SKIP | {"core", "uploads", "counts"}

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ProjectError(ValueError):
    """A refusal the page shows as is."""


# ---------------------------------------------------------------- registry access
#
# The handlers run these functions in an executor thread (git clone, copies
# and moves block). The registry (orch.workspaces) belongs to the IOLoop —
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


# ---------------------------------------------------------------- folders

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


def split_name(raw: str):
    """A typed project name -> (key, title). The title is what people see
    ("Falcon 50 ml test"); the key names the folder, the repository and the
    URLs, with each run of spaces as one _ ("Falcon_50_ml_test")."""
    title = " ".join((raw or "").split())
    key = title.replace(" ", "_")
    if not NAME_RE.match(key):
        raise ProjectError("A project name is letters, digits, spaces, - _ . (up to 64), "
                           "starting with a letter or digit.")
    return key, title


def check_name(name: str) -> str:
    return split_name(name)[0]


def _title(raw: str, key: str) -> str:
    """The label a typed name leaves: its spaced form, or none when it is the key."""
    t = " ".join((raw or "").split())
    return t if t and t != key else ""


def _titled(orch, added, key: str, typed: str):
    """The project named as typed gets the typed name's title."""
    t = _title(typed, key)
    if t:
        for a in added:
            if a.get("name") == key:
                set_title(orch, key, t)
    return added


def set_title(orch, name: str, title: str) -> None:
    ws = orch.workspaces[name]
    def put():
        ws.label = title
        orch.save_registry()
    on_loop(put)


def project_dir(ws) -> str:
    d = os.path.dirname(ws.path_to_file or "")
    if not d:
        raise ProjectError("This project has no folder on this machine.")
    return os.path.realpath(d)


def _inside(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    return child == parent or child.startswith(parent + os.sep)


def folder_owned(orch, name: str) -> Optional[str]:
    """None when the project's folder is its own to move, else why not.

    Only a folder directly in the projects folder is ever moved — what New,
    Import (GitHub, zip) and Copy make. A project registered where it is
    (Import → path, or a card of a larger repository like bna/_bna) stays
    put: delete and rename change only the card."""
    ws = orch.workspaces[name]
    if ws.is_remote():
        return "a remote project"
    d = project_dir(ws)
    if _inside(d, REPO_ROOT):
        return "it is part of the Workspace installation"
    if os.path.dirname(d) != os.path.realpath(projects_dir()):
        return "it is outside the projects folder (registered where it is)"
    for other, ows in orch.workspaces.items():
        if other == name or ows.is_remote() or not ows.path_to_file:
            continue
        od = os.path.realpath(os.path.dirname(ows.path_to_file))
        if _inside(od, d) or _inside(d, od):
            return f"its folder is shared with {other}"
    return None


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


def _refuse_launched(orch, name: str, verb: str) -> None:
    if name not in orch.workspaces:
        raise ProjectError(f"Unknown project: {name}")
    if orch.is_launched(name):
        raise ProjectError(f"Kill {name} before you {verb} it.")


# ---------------------------------------------------------------- listing

_chassis_cache: Dict[str, tuple] = {}     # launch.yaml path → ((mtime_ns, size), chassis)


def _chassis_of(d: str) -> str:
    """The chassis launch.yaml's scene names. Parsed once per file version:
    the cards are listed on every load of the page, on the IOLoop, and a
    YAML parse per project was most of that request."""
    f = os.path.join(d, "launch.yaml")
    try:
        st = os.stat(f)
    except OSError:
        return ""
    key = (st.st_mtime_ns, st.st_size)
    hit = _chassis_cache.get(f)
    if hit and hit[0] == key:
        return hit[1]
    out = ""
    try:
        import yaml
        with open(f) as fh:
            scene = (yaml.safe_load(fh) or {}).get("scene") or []
        for s in scene if isinstance(scene, list) else [scene]:
            stem = os.path.splitext(os.path.basename(str(s)))[0]
            if stem.startswith("core_"):
                out = stem
                break
    except Exception:
        pass
    _chassis_cache[f] = (key, out)
    return out


def title_of(ws) -> str:
    """What people see for a project: its typed title, else its name. An
    older card's label is the chassis ("Core 500"), not a title."""
    lab = (getattr(ws, "label", "") or "").strip()
    return lab if lab and lab not in CHASSIS.values() else ws.name


def listing(orch) -> Dict:
    out = []
    for name, ws in orch.workspaces.items():
        row = ws.to_dict()
        thumb_t, chassis, folder = 0, "", ""
        if not ws.is_remote() and ws.path_to_file:
            folder = os.path.dirname(ws.path_to_file)
            t = os.path.join(folder, THUMB_REL)
            try:
                lt = os.lstat(t)
                ok = stat.S_ISREG(lt.st_mode) and not os.path.islink(os.path.dirname(t))
                thumb_t = int(lt.st_mtime) if ok else 0
            except OSError:
                thumb_t = 0
            chassis = _chassis_of(folder)
        row.update(title=title_of(ws), dir=folder, thumb=thumb_t, chassis=chassis,
                   git=bool(folder) and os.path.isdir(os.path.join(folder, ".git")))
        out.append(row)
    return {"projects": out, "projects_dir": projects_dir(), "chassis": CHASSIS}


# ---------------------------------------------------------------- thumbnails

def thumb_path(orch, name: str) -> str:
    """``<project>/.workspace/thumb.png`` — refused when ``.workspace`` is a
    symbolic link (a cloned repository can carry one pointing anywhere).
    The file itself is opened with O_NOFOLLOW (read_thumb / save_thumb)."""
    if name not in orch.workspaces:
        raise ProjectError(f"Unknown project: {name}")
    d = project_dir(orch.workspaces[name])
    meta = os.path.join(d, ".workspace")
    try:
        st = os.lstat(meta)
        if not stat.S_ISDIR(st.st_mode):
            raise ProjectError("The project's .workspace is not a folder.")
    except FileNotFoundError:
        pass
    return os.path.join(meta, "thumb.png")


def read_thumb(orch, name: str) -> Optional[bytes]:
    """The PNG bytes, or None when there is no (regular, unlinked) thumb."""
    path = thumb_path(orch, name)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None                        # missing, or a symbolic link (ELOOP)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        data = f.read(THUMB_MAX_BYTES + 1)
    return data if len(data) <= THUMB_MAX_BYTES else None


def save_thumb(orch, name: str, data_url: str) -> Dict:
    m = re.match(r"^data:image/png;base64,(.+)$", (data_url or "").strip(), re.S)
    if not m:
        raise ProjectError("Expected a PNG data URL (data:image/png;base64,…).")
    try:
        png = base64.b64decode(m.group(1), validate=False)
    except Exception:
        raise ProjectError("The image is not valid base64.")
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ProjectError("The image is not a PNG.")
    if len(png) > THUMB_MAX_BYTES:
        raise ProjectError("The image is larger than 4 MB.")
    path = thumb_path(orch, name)
    meta = os.path.dirname(path)
    try:
        os.mkdir(meta)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(meta).st_mode):
        raise ProjectError("The project's .workspace is not a folder.")
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise ProjectError("The project's thumb.png is not a plain file.")
    except FileNotFoundError:
        pass
    # A fresh temp file (O_EXCL never follows or reuses a planted link).
    fd, tmp = tempfile.mkstemp(prefix=".thumb-", suffix=".png", dir=meta)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)            # replaces the name, never writes through it
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    give_back(meta)
    return {"status": "ok", "thumb": int(os.lstat(path).st_mtime)}


# ---------------------------------------------------------------- register

def _holds_read() -> set:
    import json
    try:
        with open(data_path(GITHUB_HOLD_FILE)) as f:
            v = json.load(f)
        return {str(p) for p in v} if isinstance(v, list) else set()
    except (OSError, ValueError):
        return set()


def _holds_write(holds: set) -> None:
    import json
    path = data_path(GITHUB_HOLD_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(sorted(holds), f, indent=1)
    os.replace(tmp, path)


def github_held(d: str) -> bool:
    """Imported with "Also save it to GitHub" unticked, and not saved to GitHub since."""
    return os.path.realpath(d) in _holds_read()


def hold_github(d: str) -> None:
    """Folder ``d``: its first version waits for a person's Save to GitHub.
    Kept outside the project, so a read-only folder or the project's own
    ignore rules never matter."""
    try:
        with _hold_lock:
            holds = _holds_read()
            holds.add(os.path.realpath(d))
            _holds_write(holds)
    except OSError as e:
        raise ProjectError(f"Couldn't note that this project waits for Save to GitHub ({e.strerror or e}).")


def release_github(d: str) -> None:
    """From now on the project in ``d`` is saved to GitHub like any other."""
    rd = os.path.realpath(d)
    try:
        with _hold_lock:
            holds = _holds_read()
            if rd in holds:
                holds.discard(rd)
                _holds_write(holds)
    except OSError:
        pass
    old = os.path.join(d, GITHUB_HOLD_REL)          # the earlier in-project mark
    try:
        if os.path.islink(old) or os.path.isfile(old):
            os.remove(old)
    except OSError:
        pass


def _register(orch, name: str, main_py: str, label: str = "", github: bool = True) -> Dict:
    # Decided before the card exists: no background pass can pick it up first.
    # Ticked clears an earlier hold (a folder imported before with the box unticked).
    if github:
        release_github(os.path.dirname(main_py))
    else:
        hold_github(os.path.dirname(main_py))

    def add():
        port = orch.free_port()
        orch.add_workspace(name, main_py, port, label=label, sync_remote=False, persist=True)
        return port
    port = on_loop(add)
    return {"name": name, "path_to_file": main_py, "port": port}


def find_projects(root: str, depth: int = 2) -> List[str]:
    """Folders under ``root`` (itself first) holding main.py + launch.yaml."""
    found = []
    for cur, dirs, files in os.walk(root):
        rel = os.path.relpath(cur, root)
        level = 0 if rel == "." else rel.count(os.sep) + 1
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in COPY_SKIP)
        if "main.py" in files and "launch.yaml" in files:
            found.append(cur)
            dirs[:] = []                  # a project's subfolders are its own
            continue
        if level >= depth:
            dirs[:] = []
    return found


# The files launch.yaml may name, each relative to the project folder.
_LAUNCH_FILES = ("recipes", "actions", "checks", "default", "setup", "pendant", "replan", "recover")


def format_problems(d: str) -> List[str]:
    """What keeps folder ``d`` from being a Workspace project (empty: it is one):
    main.py and launch.yaml, launch.yaml readable, and every file it names there."""
    out = []
    if not os.path.isfile(os.path.join(d, "main.py")):
        out.append("it has no main.py")
    lp = os.path.join(d, "launch.yaml")
    if not os.path.isfile(lp):
        return out + ["it has no launch.yaml"]
    try:
        import yaml
        with open(lp) as f:
            cfg = yaml.safe_load(f)
    except Exception as e:
        return out + [f"its launch.yaml can't be read ({str(e).splitlines()[0][:120]})"]
    if not isinstance(cfg, dict):
        return out + ["its launch.yaml holds no settings"]
    scene = cfg.get("scene")
    if not scene:
        out.append("its launch.yaml names no scene")
    named = [*(scene if isinstance(scene, list) else [scene] if scene else []),
             *(cfg.get(k) for k in _LAUNCH_FILES)]
    missing = [f for f in named if isinstance(f, str) and f and not os.path.isabs(f)
               and not os.path.exists(os.path.join(d, f))]
    if missing:
        out.append("launch.yaml names " + ", ".join(missing) + (", which is" if len(missing) == 1 else ", which are")
                   + " not in it")
    return out


def check_format(d: str, what: str = "That folder") -> None:
    bad = format_problems(d)
    if bad:
        raise ProjectError(f"{what} isn't a Workspace project: {'; '.join(bad)}. "
                           "A project folder holds main.py, launch.yaml and the files launch.yaml names.")


# Import ▸ On this system: the project folders this system holds that aren't
# on the page yet. Where people keep them: the projects folder, each home
# folder, USB and other drives (/media, /mnt).
_SCAN_SKIP = COPY_SKIP | {"node_modules", "venv", ".venv", "env", "site-packages", "dist-packages",
                          "build", "dist", "snap", "trash"}
_SCAN_MAX_DIRS = 20000
_SCAN_MAX_S = 6.0


def _scan(root: str, depth: int, skip: set, out: List[str], budget: dict) -> None:
    """Folders under ``root`` (itself included, ``depth`` levels down) with a main.py;
    a found folder's own subfolders are not searched."""
    stack = [(root, 0)]
    while stack:
        cur, level = stack.pop()
        if budget["dirs"] <= 0 or time.monotonic() > budget["until"]:
            budget["cut"] = True
            return
        budget["dirs"] -= 1
        real = os.path.realpath(cur)
        if real in skip:
            continue
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        if any(e.name == "main.py" and e.is_file() for e in entries):
            out.append(real)
            continue
        if level >= depth:
            continue
        subs = sorted((e for e in entries if not e.name.startswith(".") and e.name not in _SCAN_SKIP
                       and e.is_dir(follow_symlinks=False)), key=lambda e: e.name.lower(), reverse=True)
        stack.extend((e.path, level + 1) for e in subs)


def _where(d: str, pdir: str, homes: Dict[str, str]) -> str:
    """The folder holding ``d``, in words: Projects folder, Home > Downloads, USB drive NAME > ..."""
    parent = os.path.dirname(d)
    if parent == pdir:
        return "Projects folder"
    if _inside(parent, pdir):
        return "Projects folder > " + " > ".join(os.path.relpath(parent, pdir).split(os.sep))
    for home, user in homes.items():
        if _inside(parent, home):
            rel = os.path.relpath(parent, home)
            return f"{user}'s home" + ("" if rel == "." else " > " + " > ".join(rel.split(os.sep)))
    parts = parent.strip(os.sep).split(os.sep)
    if parts[0] == "media" and len(parts) >= 3:          # /media/<user>/<drive>/...
        return " > ".join([f"Drive {parts[2]}", *parts[3:]])
    if parts[0] == "mnt" and len(parts) >= 2:
        return " > ".join([f"Drive {parts[1]}", *parts[2:]])
    return parent


def system_projects(orch) -> Dict:
    """``{projects: [{name, path, where, ok, why}], cut}``: folders with a main.py
    in the projects folder that aren't on the page, the importable ones first. ``why`` says in words
    what keeps one from being a project; ``cut``: the search stopped early."""
    pdir = os.path.realpath(projects_dir())
    registered, inside = set(), []
    for ws in list(orch.workspaces.values()):
        if ws.is_remote() or not ws.path_to_file:
            continue
        d = os.path.realpath(os.path.dirname(ws.path_to_file))
        registered.add(d)
        inside.append(d)
    homes = {}
    try:
        for e in os.scandir("/home"):
            if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                homes[os.path.realpath(e.path)] = e.name
    except OSError:
        pass
    skip = {os.path.realpath(REPO_ROOT), os.path.realpath(data_path("trash"))}
    budget = {"dirs": _SCAN_MAX_DIRS, "until": time.monotonic() + _SCAN_MAX_S, "cut": False}
    found: List[str] = []
    _scan(pdir, 2, skip, found, budget)                   # the projects folder only: anything else is Browse…
    out, seen = [], set()
    for d in found:
        if d in seen or d in registered or any(_inside(d, r) for r in inside) or _inside(d, REPO_ROOT):
            continue
        seen.add(d)
        bad = format_problems(d)
        out.append({"name": os.path.basename(d), "path": d, "where": _where(d, pdir, homes),
                    "ok": not bad, "why": ("It isn't a Workspace project: " + "; ".join(bad) + ".") if bad else ""})
    out.sort(key=lambda r: (not r["ok"], r["name"].lower()))
    return {"projects": out, "cut": budget["cut"]}


def _register_found(orch, root: str, base: str, github: bool = True) -> List[Dict]:
    found = find_projects(root)
    if not found:
        bad = format_problems(root)
        raise ProjectError("That isn't a Workspace project: " + "; ".join(bad or ["no project folder found"])
                           + ". A project folder holds main.py, launch.yaml and the files launch.yaml names.")
    for d in found:
        check_format(d, "That project" if d == root else os.path.relpath(d, root))
    added = []
    for d in found:
        nm = base if d == root else unique_name(orch, os.path.basename(d))
        if nm in orch.workspaces:
            nm = unique_name(orch, nm)
        added.append(_register(orch, nm, os.path.join(d, "main.py"), github=github))
    return added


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

{{# the rail's measured zero on THIS unit, mm (rail_cfg.offset, Rail
   Calibration). A new value counts after a relaunch AND Home Rail. #}}
{{% set rail_offset = 0 %}}

{{# addresses #}}
{{% set robot_ip  = "{ip}" %}}
"""


def _unit_values(scene_dir: str, chassis: str, src_chassis: str) -> None:
    """The chassis copied with its unit-specific values (simulation, the
    robot's address, the rail's zero) read from scene/bench.j2 — git-ignored, so several units
    share one project — and bench.example.j2, the committed template."""
    with open(src_chassis) as f:
        text = f.read()
    head = '  simulation: true\n  ip: ""\n'
    if head not in text:
        raise ProjectError(f"The {chassis} chassis template has changed — its core block isn't recognised.")
    text = text.replace(head, '  simulation: {{ bench.robot_sim }}\n  ip: "{{ bench.robot_ip }}"\n', 1)
    text, rails = re.subn(r'(  rail_cfg:\n    type: "[^"]+"\n)', r'\1    offset: {{ bench.rail_offset }}\n', text)
    if rails != 1:
        raise ProjectError(f"The {chassis} chassis template has changed — its rail isn't recognised.")
    imp = '{%- import "bench.j2" as bench -%}\n'
    text = (imp + text) if text.startswith("core:\n") else text.replace("\ncore:\n", "\n" + imp + "core:\n", 1)
    with open(os.path.join(scene_dir, f"{chassis}.j2"), "w") as f:
        f.write(text)
    for fn in ("bench.j2", "bench.example.j2"):
        with open(os.path.join(scene_dir, fn), "w") as f:
            f.write(BENCH.format(chassis=chassis, sim="true", ip=""))


@locked
def new_project(orch, chassis: str, name: str = "", github: bool = True) -> Dict:
    if chassis not in CHASSIS:
        raise ProjectError(f"Choose one of: {', '.join(CHASSIS.values())}.")
    src_chassis = os.path.join(CHASSIS_DIR, f"{chassis}.j2")
    if not os.path.isdir(SEED_DIR) or not os.path.isfile(src_chassis):
        raise ProjectError("The project seed is missing from this installation.")
    typed = name
    name = check_name(name) if name else unique_name(orch, chassis.replace("_", ""))
    target = _free_target(orch, name)
    shutil.copytree(SEED_DIR, target, ignore=shutil.ignore_patterns(*SEED_SKIP))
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
        out = _register(orch, name, os.path.join(target, "main.py"), label=_title(typed, name), github=github)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return {"status": "ok", "added": [out]}


# ---------------------------------------------------------------- import

GIT_URL_RE = re.compile(r"^(https://[\w.-]+/[\w.~/-]+?|git@[\w.-]+:[\w.~/-]+?)(\.git)?/?$")


@locked
def import_git(orch, url: str, name: str = "", github: bool = True, new_repo: bool = False) -> Dict:
    """A project from a repository link. A repository already in Dorna's
    organization stays the project's GitHub repository (github.link) unless
    ``new_repo``: then it gets its own, as every other import does."""
    url = (url or "").strip()
    if not GIT_URL_RE.match(url):
        raise ProjectError("Paste a repository link, e.g. https://github.com/<owner>/<repo>.")
    if re.match(r"^(?:https?://(?:www\.)?github\.com/|git@github\.com:|ssh://git@github\.com/)dorna-builder/", url, re.I):
        # the account's own repositories (<code>_<project>): the project keeps
        # that repository and its name, downloaded with the account's token
        from .github_import import import_project
        return import_project(orch, url, name, github=github)
    base = re.sub(r"\.git/?$", "", url.rstrip("/")).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    typed = name
    name = check_name(name) if name else unique_name(orch, base)
    target = _free_target(orch, name)
    env = ["GIT_TERMINAL_PROMPT=0", "GIT_SSH_COMMAND=ssh -o BatchMode=yes -o ConnectTimeout=10"]
    from . import github as G
    in_org = G.org_repo(url)
    auth, secret, src = None, None, url
    if in_org:                               # Dorna's repositories are private: the account's token
        try:
            auth = G.clone_auth(in_org)
        except G.GitError as ex:
            raise ProjectError(f"Couldn't download {in_org}: {ex}")
        secret, src = auth.env, f"https://github.com/{in_org}.git"
    user, _ = _invoker()
    cmd = ["env", *env, "git", "clone", "--", src, target]
    if os.geteuid() == 0 and user:
        keep = [f"--preserve-env={','.join(secret)}"] if secret else []
        cmd = ["sudo", *keep, "-u", user, "-H", *cmd]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                           env=dict(os.environ, **secret) if secret else None)
    except subprocess.TimeoutExpired:
        shutil.rmtree(target, ignore_errors=True)
        raise ProjectError("git clone took longer than 5 minutes.")
    if p.returncode != 0:
        shutil.rmtree(target, ignore_errors=True)
        msg = (p.stderr or p.stdout).strip().splitlines()
        last = auth.scrub(msg[-1]) if (auth and msg) else (msg[-1] if msg else f"exit {p.returncode}")
        if "could not read Username" in last or "not found" in last.lower():
            last = (f"{in_org} isn't one this system's account can reach." if in_org else
                    "the repository is private or doesn't exist. Only public repositories and "
                    "Dorna's own (github.com/dorna-robotics/…) can be imported by link.")
        raise ProjectError("git clone failed: " + last)
    org = None if new_repo else in_org
    if org:
        try:
            G.link(target, org)      # before registering: the first version goes to this repository
        except G.GitError as ex:
            shutil.rmtree(target, ignore_errors=True)
            raise ProjectError(f"Couldn't keep {org} as the project's repository: {ex}")
    try:
        out = {"status": "ok", "added": _titled(orch, _register_found(orch, target, name, github), name, typed)}
    except ProjectError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    if org:
        out["repo"] = org
    return out


@locked
def import_zip(orch, filename: str, body: bytes, name: str = "", github: bool = True) -> Dict:
    root = projects_dir()
    stage = tempfile.mkdtemp(prefix=".import-", dir=root)
    try:
        zpath = os.path.join(stage, "upload.zip")
        with open(zpath, "wb") as f:
            f.write(body)
        try:
            zf = zipfile.ZipFile(zpath)
        except zipfile.BadZipFile:
            raise ProjectError("That file is not a zip archive.")
        out_dir = os.path.join(stage, "x")
        with zf:
            for info in zf.infolist():
                n = info.filename
                if n.startswith("/") or ".." in n.split("/") or "\\" in n:
                    raise ProjectError(f"Refused: the zip holds an unsafe path ({n}).")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ProjectError(f"Refused: the zip holds a symbolic link ({n}).")
                if n.startswith("__MACOSX/"):
                    continue
                zf.extract(info, out_dir)
        top = [e for e in os.listdir(out_dir) if not e.startswith(".")] if os.path.isdir(out_dir) else []
        src = os.path.join(out_dir, top[0]) if len(top) == 1 and os.path.isdir(os.path.join(out_dir, top[0])) else out_dir
        if not find_projects(src):
            raise ProjectError("That zip isn't a Workspace project: " + "; ".join(format_problems(src))
                               + ". Zip the folder that holds main.py and launch.yaml.")
        for d in find_projects(src):
            check_format(d, "The project in that zip")
        stem = os.path.basename(src) if src != out_dir else os.path.splitext(os.path.basename(filename or "project"))[0]
        typed = name
        name = check_name(name) if name else unique_name(orch, stem)
        target = _free_target(orch, name)
        shutil.move(src, target)
        give_back(target)
        try:
            return {"status": "ok", "added": _titled(orch, _register_found(orch, target, name, github), name, typed)}
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


@locked
def import_path(orch, path: str, name: str = "", github: bool = True) -> Dict:
    path = os.path.realpath(os.path.expanduser((path or "").strip()))
    if os.path.isfile(path):
        path = os.path.dirname(path)
    if not os.path.isdir(path):
        raise ProjectError(f"No folder at {path}.")
    if not os.path.isfile(os.path.join(path, "main.py")):
        found = find_projects(path)
        if len(found) != 1:
            raise ProjectError("No single project there. Choose the folder that holds main.py and launch.yaml."
                               if not found else
                               f"{len(found)} projects there. Choose one of: "
                               + ", ".join(os.path.relpath(d, path) for d in found))
        path = found[0]
    check_format(path)
    for other, ws in orch.workspaces.items():
        if ws.path_to_file and os.path.realpath(ws.path_to_file) == os.path.join(path, "main.py"):
            raise ProjectError(f"That project is already on the page as {other}.")
    typed = name
    name = check_name(name) if name else unique_name(orch, os.path.basename(path))
    if name in orch.workspaces:
        raise ProjectError(f"A project named {name} already exists.")
    root = os.path.realpath(projects_dir())
    if _inside(path, root):              # already in the projects folder: added where it is
        return {"status": "ok", "added": [_register(orch, name, os.path.join(path, "main.py"), label=_title(typed, name), github=github)],
                "copied": False}
    # Anywhere else (home, a drive): copied into the projects folder, like a
    # GitHub link or a zip, so unplugging a drive never takes the project away.
    target = _free_target(orch, name)
    try:
        shutil.copytree(path, target, symlinks=True, ignore=shutil.ignore_patterns(*(COPY_SKIP - {".git"})))
    except (OSError, shutil.Error) as e:
        shutil.rmtree(target, ignore_errors=True)
        raise ProjectError(f"Couldn't copy the project into the projects folder: {getattr(e, 'strerror', None) or e}")
    give_back(target)
    try:
        out = _register(orch, name, os.path.join(target, "main.py"), label=_title(typed, name), github=github)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return {"status": "ok", "added": [out], "copied": True}


# ---------------------------------------------------------------- copy / rename / delete

@locked
def copy_project(orch, name: str, new: str = "") -> Dict:
    if name not in orch.workspaces:
        raise ProjectError(f"Unknown project: {name}")
    ws = orch.workspaces[name]
    if ws.is_remote():
        raise ProjectError("A remote project is copied on its own node.")
    src = project_dir(ws)
    new = check_name(new) if new else unique_name(orch, f"{name}_copy")
    target = _free_target(orch, new)
    shutil.copytree(src, target, symlinks=True, ignore=shutil.ignore_patterns(*COPY_SKIP))
    give_back(target)
    rel = os.path.relpath(os.path.realpath(ws.path_to_file), src)
    try:
        out = _register(orch, new, os.path.join(target, rel), label=ws.label)
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return {"status": "ok", "added": [out]}


@locked
def rename_project(orch, name: str, new: str) -> Dict:
    typed = new
    new = check_name(new)
    title = _title(typed, new)
    if new == name:                        # only the spacing changed: the title alone
        if name in orch.workspaces and orch.workspaces[name].label != title:
            set_title(orch, name, title)
        return {"status": "ok", "name": name, "title": title, "folder_renamed": False}
    _refuse_launched(orch, name, "rename")
    if new in orch.workspaces:
        raise ProjectError(f"A project named {new} already exists.")
    ws = orch.workspaces[name]
    # GitHub first: a name GitHub already has stops the rename before anything moves.
    # Any other GitHub trouble only means GitHub keeps the old name (said in the answer).
    from . import github as G
    try:                                   # a kept organization repository keeps its name
        gh_kept = "" if G.linked(project_dir(ws)) else G.rename_repo(name, new)
    except G.GitError as ex:
        raise ProjectError(str(ex))
    why = folder_owned(orch, name)
    moved_from = moved_to = None
    main_py = ws.path_to_file
    if why is None:
        d = project_dir(ws)
        if os.path.basename(d) == name:
            dest = os.path.join(os.path.dirname(d), new)
            if os.path.exists(dest):
                raise ProjectError(f"{dest} already exists.")
            held = github_held(d)
            os.rename(d, dest)
            moved_from, moved_to = d, dest
            if held:                       # the hold follows the folder
                release_github(d)
                hold_github(dest)
            main_py = os.path.join(dest, os.path.relpath(os.path.realpath(ws.path_to_file), d))
        else:
            why = "its folder is named differently from the project"
    try:
        on_loop(orch.rename_workspace, name, new, main_py)
    except Exception:
        if moved_to:
            os.rename(moved_to, moved_from)
        raise
    set_title(orch, new, title)
    return {"status": "ok", "name": new, "title": title, "folder_renamed": bool(moved_to),
            "path_to_file": main_py, "folder_kept_why": "" if moved_to else (why or ""),
            "github_kept_why": gh_kept}


@locked
def delete_project(orch, name: str, confirm: str) -> Dict:
    if (confirm or "").strip() != name:
        raise ProjectError("Type the project's name to delete it.")
    _refuse_launched(orch, name, "delete")
    ws = orch.workspaces[name]
    why = folder_owned(orch, name)
    trashed = ""
    if why is None:
        d = project_dir(ws)
        if os.path.isdir(d):
            trash = data_path("trash")
            os.makedirs(trash, exist_ok=True)
            trashed = os.path.join(trash, f"{name}-{time.strftime('%Y%m%d-%H%M%S')}")
            shutil.move(d, trashed)
            release_github(d)
    try:
        on_loop(orch.remove_workspace, name)
    except Exception:
        if trashed:
            shutil.move(trashed, project_dir(ws))
        raise
    return {"status": "ok", "removed": name, "trashed_to": trashed,
            "folder_kept_why": "" if trashed else (why or "")}
