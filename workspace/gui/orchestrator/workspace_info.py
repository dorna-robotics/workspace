"""WorkspaceInfo — per-project metadata + log helpers.

The data layer the orchestrator manages. One ``WorkspaceInfo`` per
registered project. Owns:

  * Identity (name, path_to_file, port, label, optional remote node).
  * Process handle (local) or remote node URL.
  * Log file path under ``<project_dir>/log/workspace.log`` — the
    project's console, every stdout/stderr line timestamped by the
    daemon thread that pumps it — the file the admin page's Log panel
    shows and the project's ``folders:`` Log tab lists.

Module-level helpers here are intentionally small and stdlib-only:

  * ``_now_str`` — single source of timestamp formatting.
  * ``_truncate_log_if_needed`` — prevents logs from growing without
    bound; runs once per launch.
  * ``LogStream`` — the log file's one writer, and its live readers.
  * ``_log_pump`` — daemon thread body that pulls Popen lines and
    timestamps them. Hardened to keep draining the pipe even if a
    single line raises.
  * ``_free_port`` — lsof+kill stragglers before a fresh launch.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import yaml

from gui.data_home import data_path

# Log home for workspaces with no local project dir (remote or
# bare-name). Files are namespaced by workspace name — the dir is
# shared across all of them.
FALLBACK_LOG_DIR = data_path("log")


MAX_LOG_BYTES = int(os.environ.get("ORCH_MAX_LOG_BYTES", str(2 * 1024 * 1024)))  # 2MB


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _truncate_log_if_needed(path: str, max_bytes: int) -> None:
    """Cap ``path`` at ``max_bytes`` by keeping the trailing half. No-op
    if the file is missing or already under the cap. Failures swallow —
    log housekeeping must never crash the orchestrator."""
    try:
        if max_bytes <= 0:
            return
        if not os.path.isfile(path):
            return
        sz = os.path.getsize(path)
        if sz <= max_bytes:
            return
        keep = max_bytes // 2
        with open(path, "rb") as f:
            f.seek(max(0, sz - keep))
            tail = f.read()
        with open(path, "wb") as f:
            f.write(b"--- LOG TRUNCATED " + _now_str().encode("utf-8") + b" ---\n")
            f.write(tail)
    except Exception:
        pass


# ── The console log: one writer, live readers ─────────────────────────
# log/workspace.log has ONE writer, this stream, and every line it writes
# goes in the same moment to the readers subscribed to it: the page's
# Logs panel and the launch card, over the orchestrator's log WebSocket.
# Nothing polls the file. A reader subscribes FROM a mark:
#
#   "tail"  the last TAIL_BYTES                      the Logs panel
#   "boot"  this launch's "--- LAUNCH" line on       the launch card
#   "run"   the open run's "[run] start" line on     the run's card
#
# The snapshot is read and the reader registered under the lock the
# writer holds, so every line is in the snapshot or comes after it —
# never both, never neither. A new mark (the next launch, the next run)
# RESETS the readers subscribed from it; Clear resets every reader.
class LogStream:
    TAIL_BYTES = 16 * 1024
    MARKS = ("tail", "boot", "run")

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._f = None                  # the binary append handle, while a process runs
        self._marks: Dict[str, tuple] = {}   # "boot" / "run" -> (byte offset, epoch) of its line
        self._last_t: Optional[float] = None  # epoch of the newest line
        self._readers: Dict[Callable, str] = {}   # reader(kind, text) -> its mark

    def open(self) -> None:
        """Open for a launch: cap the file, then append to its end."""
        with self._lock:
            self._close()
            _truncate_log_if_needed(self.path, MAX_LOG_BYTES)
            self._f = open(self.path, "ab", buffering=0)
            self._marks.clear()

    def write(self, text: str, mark: Optional[str] = None) -> None:
        """Append ``text`` and hand it to every reader. ``mark`` names the
        section this line opens ("boot", "run"): its readers start over
        from it, every other reader gets it as one more line."""
        with self._lock:
            if self._f is None:
                return
            now = time.time()
            if mark:
                self._marks[mark] = (self._f.tell(), now)
            self._f.write(text.encode("utf-8", errors="replace"))
            self._last_t = now
            for reader, since in self._readers.items():
                reader("reset" if since == mark else "append", text)

    def subscribe(self, reader: Callable[[str, str], None], since: str) -> Dict:
        """Register ``reader`` and return its snapshot: the text from the
        mark, the seconds since the mark's line (None for "tail" or a mark
        not written yet) and since the newest line. ``reader(kind, text)``
        is called on the writer's thread, under its lock: it must only
        hand the line on (the WebSocket schedules it on its IOLoop)."""
        with self._lock:
            now = time.time()
            size = os.path.getsize(self.path) if os.path.isfile(self.path) else 0
            if since == "tail":
                start, t0 = max(0, size - self.TAIL_BYTES), None
            else:
                start, t0 = self._marks.get(since, (size, None))
            text = ""
            if size > start:
                with open(self.path, "rb") as f:
                    f.seek(start)
                    text = f.read().decode("utf-8", errors="replace")
                if since == "tail" and start > 0:
                    text = text[text.find("\n") + 1:]      # no half line at the top
            self._readers[reader] = since
            return {
                "text": text,
                "since_s": None if t0 is None else now - t0,
                "last_s": None if self._last_t is None else now - self._last_t,
            }

    def unsubscribe(self, reader: Callable) -> None:
        with self._lock:
            self._readers.pop(reader, None)

    def clear(self) -> None:
        """Empty the file (the Logs panel's Clear); every reader starts over."""
        with self._lock:
            if self._f is not None:
                self._f.truncate(0)     # O_APPEND: the next line lands at the new end
            elif os.path.isfile(self.path):
                open(self.path, "wb").close()
            self._marks.clear()
            for reader in self._readers:
                reader("reset", "")

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None


# ── Per-run logs: log/<run stamp>/workspace.log + steps.log ───────────
# The runtime announces each run in its console — "[run] start <stamp>"
# when it begins, "[run] end <stamp> (<state>)" when it ends; the stamp is
# the run's records folder's name (Runtime.run_stamp). The pump below
# copies every console line of the run into log/<stamp>/workspace.log and
# every step line ("[STEP][level] ...", progress ticks left out) into
# log/<stamp>/steps.log, both timestamped exactly as log/workspace.log.
# The workspace writes its own files into the same folder (robot.jsonl,
# episode.jsonl, photos/). How many runs are kept is the project's to say:
# launch.yaml ``log_keep:`` (workspace/project_dirs.py), applied as each
# run starts.
_RUN_START = re.compile(r"^\[run\] start (\S+)\s*$")
_RUN_END = re.compile(r"^\[run\] end ")
_RUN_DIR = re.compile(r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d(_\d+)?$")


class _RunLog:
    """The open run's two files, or none. Never raises into the pump."""

    def __init__(self, log_dir: Optional[str], say: Callable[[str], None]):
        self.log_dir = log_dir
        self.say = say                 # a line of its own, into the console
        self.files = None              # (workspace.log, steps.log) while a run is open

    def line(self, raw: str, stamped: str) -> None:
        m = _RUN_START.match(raw)
        if m:
            self._open(m.group(1))
        if self.files is not None:
            self.files[0].write(stamped)
            if raw.startswith("[STEP][") and not raw.startswith("[STEP][progress]"):
                self.files[1].write(stamped)
        if _RUN_END.match(raw):
            self.close()

    def _open(self, stamp: str) -> None:
        self.close()
        if not self.log_dir or not _RUN_DIR.match(stamp):
            return
        try:
            from workspace.project_dirs import hand_back
            run_dir = os.path.join(self.log_dir, stamp)
            os.makedirs(run_dir, exist_ok=True)
            files = tuple(open(os.path.join(run_dir, n), "a", buffering=1, encoding="utf-8")
                          for n in ("workspace.log", "steps.log"))
            # Always, not only when this pump made the folder: the
            # workspace writes into it too (robot.jsonl) and may get there
            # first.
            for p in (run_dir, *(f.name for f in files)):
                hand_back(p)
            self.files = files
            # its own thread: the pump must keep draining the console
            threading.Thread(target=self._prune, daemon=True, name="log-keep").start()
        except Exception:
            self.files = None

    def close(self) -> None:
        for f in self.files or ():
            try:
                f.close()
            except Exception:
                pass
        self.files = None

    def _prune(self) -> None:
        with _PRUNE_LOCK:
            try:
                from workspace.project_dirs import log_keep
                for line in prune_runs(self.log_dir, log_keep(os.path.dirname(self.log_dir))):
                    self.say(line)
            except Exception as ex:
                self.say(f"[log_keep] nothing deleted — {ex}")


_PRUNE_LOCK = threading.Lock()


def prune_runs(log_dir: str, keep: Dict[str, int], disk_percent: Optional[Callable[[], float]] = None) -> list:
    """Apply ``log_keep`` to the run folders of ``log_dir`` -> one line
    per thing deleted. The newest run — the open one — is never touched.

      photos            the last N runs keep their photos/
      alarm_photos      so do the last N runs in which the robot stopped
                        (an ``alarm_*`` file in photos/), however old
      text              the last N runs keep their folder; so does every
                        run that keeps its photos
      recordings        the last N recordings made outside a run
      disk_max_percent  the disk fuller than this: photos/ and those
                        recordings go, oldest first, until it is not
    """
    from workspace.project_dirs import RECORDINGS_DIR
    outside = os.path.join(log_dir, RECORDINGS_DIR)
    def photos(run):
        return os.path.join(log_dir, run, "photos")

    said = []
    runs = sorted(d for d in os.listdir(log_dir)        # names sort by time
                  if _RUN_DIR.match(d) and os.path.isdir(os.path.join(log_dir, d)))
    if not runs:
        return said
    alarms = [r for r in runs if os.path.isdir(photos(r))
              and any(f.startswith("alarm_") for f in os.listdir(photos(r)))]
    last = lambda items, n: set(items[max(0, len(items) - n):])
    with_photos = last(runs, keep["photos"]) | last(alarms, keep["alarm_photos"]) | {runs[-1]}
    whole = last(runs, keep["text"]) | with_photos
    for r in runs:
        if r not in whole:
            shutil.rmtree(os.path.join(log_dir, r), ignore_errors=True)
            said.append(f"[log_keep] deleted run {r}")
        elif r not in with_photos and os.path.isdir(photos(r)):
            shutil.rmtree(photos(r), ignore_errors=True)
            said.append(f"[log_keep] deleted the photos of run {r}")
    def used():
        d = shutil.disk_usage(log_dir)
        return 100.0 * d.used / (d.used + d.free)       # as df counts it

    disk_percent = disk_percent or used
    recordings = sorted(os.listdir(outside)) if os.path.isdir(outside) else []      # by time too
    for name in recordings[:max(0, len(recordings) - keep["recordings"])]:
        os.remove(os.path.join(outside, name))
        said.append(f"[log_keep] deleted {name}")
    left = [n for n in recordings if os.path.isfile(os.path.join(outside, n))]
    # oldest first, whatever it is
    can_go = sorted([(r, f"the photos of run {r}", photos(r)) for r in runs[:-1] if os.path.isdir(photos(r))]
                    + [(n.split("_", 1)[-1], n, os.path.join(outside, n)) for n in left])
    full = disk_percent()
    for _, what, path in can_go:
        if full <= keep["disk_max_percent"]:
            break
        shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else os.remove(path)
        said.append(f"[log_keep] the disk is {full:.0f} % full: deleted {what}")
        full = disk_percent()
    if full > keep["disk_max_percent"]:
        said.append(f"[log_keep] the disk is {full:.0f} % full (log_keep allows {keep['disk_max_percent']} %) and "
                    f"no older run has photos left to delete — make room on it")
    return said


def _log_pump(process: subprocess.Popen, stream: LogStream, log_dir: Optional[str],
              on_exit: Callable[[int], None]) -> None:
    """Drain a Popen's merged stdout/stderr line-by-line, prepend a
    wall-clock timestamp, write it to ``stream`` — and, while a run is
    open, to that run's own files under ``log_dir`` (``_RunLog``). A
    "[run] start" line opens the stream's "run" mark.

    Must keep draining the pipe even if a single line raises during
    encode/format — letting the buffer fill (~64 KB on Linux) would
    block the workspace process on its next ``print`` and freeze the
    workflow silently. Hence the inner try/except around the per-line
    work.

    The pipe's EOF is the process ending: the pump waits for its exit
    code, writes the closing line and reports the code to ``on_exit`` —
    the one place the orchestrator learns a process is gone.
    """
    run = _RunLog(log_dir, lambda text: stream.write(f"[{_now_str()}] {text}\n"))
    try:
        for line in process.stdout:
            try:
                stamped = f"[{_now_str()}] {line}"
                stream.write(stamped, mark="run" if _RUN_START.match(line) else None)
                run.line(line, stamped)
            except Exception:
                # never let a single bad line kill the pump — the pipe
                # MUST keep draining or the workspace will block.
                pass
    except Exception:
        pass
    finally:
        code = process.wait()
        stream.write(f"--- EOF {_now_str()} (exit code {code}) ---\n")
        run.close()            # a run cut by the process ending keeps what it had
        on_exit(code)


def _free_port(port: int) -> None:
    """Best-effort: kill any process currently bound to ``port`` so the
    next workspace launch on this port doesn't hit ``[Errno 98] Address
    already in use``.

    Uses ``lsof`` + SIGTERM (then SIGKILL after a brief wait). Failures
    are swallowed — if there's nothing to kill, or if we don't have
    permission, the next ``listen()`` call surfaces the real error.
    """
    try:
        out = subprocess.check_output(
            ["sudo", "lsof", "-tiTCP:%d" % int(port), "-sTCP:LISTEN"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except subprocess.CalledProcessError:
        return  # nobody listening
    except Exception:
        return  # lsof missing or not allowed
    pids = [int(p) for p in out.split() if p.isdigit()]
    if not pids:
        return
    for pid in pids:
        try:
            subprocess.run(["sudo", "kill", "-TERM", str(pid)], check=False)
        except Exception:
            pass
    # Brief wait, then force-kill any stragglers.
    time.sleep(0.5)
    for pid in pids:
        try:
            subprocess.run(["sudo", "kill", "-KILL", str(pid)],
                           check=False, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def normalise_kwargs_schema(raw: Dict) -> Dict:
    """Each schema entry is either BARE or a SPEC — one deterministic rule.

      tubes: {"A1": 0.4, "A2": 0.4}     # bare — the value IS the default
      print_label: false                 # bare
      batch_size: {type: int, default: 4, min: 1}   # spec — for the
                                         # generic form's widgets/limits

    A dict entry containing the key ``"default"`` is a spec; anything
    else is a bare default and is wrapped as ``{"default": value}`` so
    every downstream reader sees one shape. (Corollary: a bare map
    default must not itself contain a key literally named "default" —
    use the spec form for that.) Keys starting with ``_`` are
    presentation hints, passed through untouched.
    """
    out: Dict = {}
    for k, v in (raw or {}).items():
        if str(k).startswith("_"):
            out[k] = v
        elif isinstance(v, dict) and "default" in v:
            out[k] = v
        else:
            out[k] = {"default": v}
    return out


def load_kwargs_schema(launch: Dict, project_dir) -> Optional[Dict]:
    """The project's kwargs schema, from launch.yaml.

    ``default:`` (alias: ``kwargs:``) accepts BOTH shapes, like
    ``scene``/``recipes`` do:

      * a dict  — declared inline (unchanged, every existing project)
      * a path  — ``kwargs: kwargs.j2`` / ``kwargs.yaml``, a separate
        file next to recipes.j2, rendered as Jinja2 then parsed. Its
        top level is the schema; a ``kwargs:`` key inside is unwrapped
        so the file can stand alone or mirror launch.yaml's shape.

    Entries are normalised (see :func:`normalise_kwargs_schema`) so a
    project may declare bare defaults only.

    Never raises — an unreadable/invalid file yields None (the caller
    shows "no parameters" rather than blocking the workspace).
    """
    from pathlib import Path as _P
    # ``default:`` is the canonical key — "the kwargs' defaults". The
    # old ``kwargs:`` key still LOADS (same meaning, ``default:`` wins
    # when both exist) but warns: every in-tree example and bench
    # project is migrated, so a stray old key should be renamed, not
    # silently indulged (compatibility rule 3 — deprecate loudly).
    spec = None
    if isinstance(launch, dict):
        spec = launch.get("default")
        if spec is None and launch.get("kwargs") is not None:
            print("[default] launch.yaml: `kwargs:` was renamed to "
                  "`default:` — it still loads, but rename it")
            spec = launch.get("kwargs")
    if isinstance(spec, dict):
        return normalise_kwargs_schema(spec)
    if spec is None:
        return None
    try:
        from workspace.j2 import render_text
        text = (_P(project_dir) / str(spec)).read_text()
        if str(spec).endswith(".j2") or "{%" in text or "{{" in text:
            text = render_text(text, (_P(project_dir) / str(spec)).parent)
        data = yaml.safe_load(text) or {}
        if isinstance(data, dict) and isinstance(data.get("kwargs"), dict):
            data = data["kwargs"]
        return normalise_kwargs_schema(data) if isinstance(data, dict) else None
    except Exception:
        return None


class WorkspaceInfo:
    """Holds workspace process info and metadata."""

    def __init__(self, name: str, path_to_file: str, port: int,
                 node_url: Optional[str] = None, label: str = ""):
        self.name = name
        self.path_to_file = path_to_file
        self.port = int(port)
        self.label = label or ""
        # a sandbox test of a project (devmode/sandbox.py): the project's name;
        # not a card on the Projects page, not saved in the list
        self.sandbox_of: Optional[str] = None

        # If set => this workspace is remote, and commands/status/logs are proxied to that orchestrator
        self.node_url: Optional[str] = node_url.strip().rstrip("/") if node_url else None

        # Current kwargs values (in-memory, set via modal, sent on start)
        self.kwargs_values: Dict = {}
        # What the run was STARTED with — the exact kwargs the last Start
        # sent (defaults filled in) and when. The Parameters tab shows this
        # record; cleared by the next Launch.
        self.run_kwargs: Optional[Dict] = None
        self.run_started: Optional[float] = None

        # scene_json: the rendered files it last read, and their JSON
        self._scene_lock = threading.Lock()
        self._scene_read: tuple = (None, "")

        # Local process handle (only for local workspaces)
        self.process: Optional[subprocess.Popen] = None

        # Log file lives in <project_dir>/log/workspace.log. Fixed
        # name regardless of the workspace's registered identifier so
        # renaming or re-registering doesn't orphan files. The
        # ``~/.workspace/log`` fallback applies for remote
        # workspaces and the rare case where path_to_file isn't a real
        # local file (namespace by ``<name>`` there because the dir is
        # shared — it was /tmp once, but tmpfs loses the logs on every
        # reboot; machine-local state lives in gui.data_home now).
        self._log_dir: str = self._compute_log_dir(path_to_file)
        # Per-run folders (log/<stamp>/) only in a PROJECT's own log/ — the
        # shared fallback holds every bare-name workspace's console.
        self.run_log_dir: Optional[str] = None if self._log_dir == FALLBACK_LOG_DIR else self._log_dir
        if self._log_dir == FALLBACK_LOG_DIR:
            self.log_path: str = os.path.join(self._log_dir, f"{name}.log")
        else:
            self.log_path: str = os.path.join(self._log_dir, "workspace.log")

        # The log file's one writer (LogStream above).
        self.log = LogStream(self.log_path)
        # This launch, from Launch until the runtime answers — the launch
        # card's source (Orchestrator.get_status: _orch.boot):
        #   {"started_at": epoch, "phase": "starting" | "ready" | "failed",
        #    "exit_code": the code when the process ended while starting}
        # None when nothing was launched, or the operator killed it.
        self.boot: Optional[Dict] = None

        # Orchestrator-level timing / error
        self.started_at: Optional[float] = None  # unix seconds; starts at LAUNCH for local
        self.finished_at: Optional[float] = None  # unix seconds; set when process stops
        self.last_error: Optional[str] = None

    @staticmethod
    def _compute_log_dir(path_to_file: str) -> str:
        """Project's log/ directory, or the ~/.workspace/log
        fallback for remote / bare-name workspaces. Created lazily on
        first launch."""
        try:
            # An empty path_to_file (remote / bare-name) must NOT fall
            # into Path("").parent == "." — that "exists" and used to
            # yield a RELATIVE log/ dir wherever the server happened
            # to be launched from.
            if path_to_file:
                parent = Path(path_to_file).parent
                if str(parent) and parent.exists():
                    return str(parent / "log")
        except Exception:
            pass
        return FALLBACK_LOG_DIR

    def ensure_log_dir(self) -> None:
        """Create <project_dir>/log/ on demand. Safe to call repeatedly."""
        try:
            Path(self._log_dir).mkdir(parents=True, exist_ok=True)
        except Exception:
            # Don't crash launch on a bookkeeping failure.
            pass

    def is_remote(self) -> bool:
        return bool(self.node_url)

    def has_trigger(self, trigger_name: str) -> bool:
        """Check if the protocol has a trigger state with the given name."""
        try:
            protocol_path = Path(self.path_to_file).parent / "protocol.yaml"
            if not protocol_path.is_file():
                return False
            with open(protocol_path) as f:
                data = yaml.safe_load(f)
            raw = data.get("states") or []
            states = [{"name": k, **v} for k, v in raw.items()] if isinstance(raw, dict) else raw
            for s in states:
                if s.get("trigger") == trigger_name:
                    return True
            return False
        except Exception:
            return False

    def scene(self) -> Dict:
        """The project's scene as its run reads it — launch.yaml's
        ``scene:`` files rendered and merged by ``workspace/scene.py``,
        the one reader the workspace itself builds from. The DECLARED
        scene (the files), not the live tree. Raises when it cannot be
        read; a remote workspace's scene lives on its node."""
        from workspace.scene import load_scene
        return load_scene(self._scene_files())

    def scene_json(self) -> str:
        """``scene()`` as JSON text, for the pages: parsed in a process of its
        own (parsing holds this one's interpreter, and every page with it) and
        kept until a scene file renders to something else. Blocks: call it on
        a thread."""
        from workspace.scene import scene_texts
        with self._scene_lock:
            texts = scene_texts(self._scene_files())
            if texts != self._scene_read[0]:
                r = subprocess.run([sys.executable, "-m", "workspace.scene"], input=json.dumps(texts),
                                   cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
                if r.returncode:
                    raise ValueError(r.stderr.strip() or f"the scene reader ended with {r.returncode}")
                self._scene_read = (texts, r.stdout)
            return self._scene_read[1]

    def _scene_files(self) -> List[Path]:
        from workspace.scene import scene_paths
        if self.is_remote():
            raise ValueError(f"{self.name} is remote — its scene is read on its own node")
        launch_path = Path(self.path_to_file).parent / "launch.yaml"
        with open(launch_path) as f:
            launch = yaml.safe_load(f) or {}
        return scene_paths(launch_path.parent, launch)

    def launch_config(self) -> Optional[Dict]:
        """Read launch.yaml from the workspace directory and return the
        kwargs schema.

        The schema declares WHAT a run takes — names, types, defaults,
        limits — and nothing about how it looks. A project that wants a
        richer run-setup screen than the generic form ships its own,
        declared as ``setup:`` and surfaced here as the reserved
        ``_setup`` key (see ``setup_spec``); its own view of the Replan
        choice, ``replan:``, rides along as ``_replan``, and its own
        screen for a run's questions, ``recover:``, as ``_recover``.
        """
        try:
            launch_path = Path(self.path_to_file).parent / "launch.yaml"
            if not launch_path.is_file():
                return None
            with open(launch_path) as f:
                data = yaml.safe_load(f)
            schema = load_kwargs_schema(data, launch_path.parent)
            for key, spec in (("_setup", self.setup_spec(data, launch_path.parent)),
                              ("_replan", self.replan_spec(data, launch_path.parent)),
                              ("_recover", self.screen_spec("recover", data, launch_path.parent))):
                if spec:
                    schema = dict(schema or {})
                    schema[key] = spec
            return schema
        except Exception:
            return None

    def setup_spec(self, launch: Optional[Dict] = None,
                    proj: Optional[Path] = None) -> Optional[Dict]:
        """``setup:`` — the project's own run-setup screen (see
        ``screen_spec``). None → the generic Parameters form."""
        return self.screen_spec("setup", launch, proj)

    def replan_spec(self, launch: Optional[Dict] = None,
                    proj: Optional[Path] = None) -> Optional[Dict]:
        """``replan:`` — the project's own view of the Replan choice
        (bt-framework-guide §8.6). None → the platform's plain list."""
        return self.screen_spec("replan", launch, proj)

    def screen_spec(self, key: str, launch: Optional[Dict] = None,
                    proj: Optional[Path] = None) -> Optional[Dict]:
        """Resolve a browser-only screen key of launch.yaml (``setup:``,
        ``replan:``, ``recover:``) — a path to a ``.js`` or ``.html`` file, relative
        to the project.

        Returns ``{"src": "setup.js", "kind": "html"|"js",
        "css": "setup.css"|None, "dir": <the file's folder>}`` — the
        orchestrator serves that folder, same-origin with the page — or
        None when the project declares none and the platform's own
        surface is used.
        """
        try:
            if launch is None:
                launch_path = Path(self.path_to_file).parent / "launch.yaml"
                if not launch_path.is_file():
                    return None
                with open(launch_path) as f:
                    launch = yaml.safe_load(f) or {}
                proj = launch_path.parent
            rel = (launch or {}).get(key)
            if not rel or not isinstance(rel, str):
                # Renamed from ``params:`` (too close to ``kwargs:`` to
                # tell apart). Don't drop the screen in silence.
                if key == "setup" and (launch or {}).get("params"):
                    print("[setup] launch.yaml: `params:` was renamed to "
                          "`setup:` — the screen is NOT loaded until you "
                          "rename it")
                return None
            f = Path(proj) / rel
            if not f.is_file():
                print(f"[{key}] launch.yaml: `{key}: {rel}` — no such file; "
                      f"the platform's default is used")
                return None
            suffix = f.suffix.lower()
            if suffix not in (".html", ".htm", ".js"):
                return None
            css = f.with_suffix(".css")
            return {
                "src": f.name,
                "kind": "js" if suffix == ".js" else "html",
                "css": css.name if css.is_file() else None,
                "dir": str(f.parent),
            }
        except Exception:
            return None

    def file_kwargs_keys(self) -> set:
        """Return the set of kwargs keys that are type=file."""
        schema = self.launch_config() or {}
        return {k for k, v in schema.items() if isinstance(v, dict) and v.get("type") == "file"}

    def close_log(self) -> None:
        """Stop the log pump (if running) then close the file.

        Order matters: the daemon pump thread writes the stream one
        timestamped line at a time, its exit line last. We join it
        (briefly) before closing so that line lands; the timeout guards
        against a wedged readline (e.g. a stuck child whose stdout never
        closed). After timeout we close anyway — daemon=True ensures the
        thread can't keep the orchestrator alive.
        """
        t = getattr(self, "_log_thread", None)
        if t is not None and t.is_alive():
            try:
                t.join(timeout=2.0)
            except Exception:
                pass
        self._log_thread = None
        self.log.close()

    def clear_uploads(self) -> None:
        """Remove the _uploads folder and clear file kwargs from kwargs_values."""
        try:
            upload_dir = Path(self.path_to_file).parent / "_uploads"
            if upload_dir.is_dir():
                import shutil
                shutil.rmtree(upload_dir, ignore_errors=True)
        except Exception:
            pass
        # Clear file kwargs from stored values
        file_keys = self.file_kwargs_keys()
        for k in file_keys:
            self.kwargs_values.pop(k, None)

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "label": self.label,
            "path_to_file": self.path_to_file,
            "port": self.port,
            "node_url": self.node_url or "",
            "sandbox_of": self.sandbox_of or "",
        }
