# workspace/runtime.py
from __future__ import annotations

from collections import deque
import csv
import io
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, Optional, TypeVar

from workspace import simclock
from workspace.episode import Episode
from workspace.recordings import Recordings

T = TypeVar("T")

# The rt.op key (and rt.asset key) rt.notice publishes under — the
# pendant frame draws it; rt.op refuses it from a project.
NOTICE_KEY = "notice"
# The robot commands that move it: what a halt can interrupt.
MOTIONS = ("jmove", "lmove", "cmove", "cjmove", "clmove", "smove", "tmove")


class RTState(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    PARKING = "PARKING"
    ERROR = "ERROR"
    KILLED = "KILLED"


class KillRequested(SystemExit):
    """Raised to terminate the gate/worker thread immediately (cooperative thread-exit)."""

class ActionCancelled(BaseException):
    """Raised at the next ``checkpoint()`` on a BT worker thread whose
    leaf was terminated (replan, park, abort) and has no graceful stop
    of its own. BaseException, like KillRequested: a recipe's
    ``except Exception`` must not swallow it — the worker unwinds."""


class ParkRequested(Exception):
    """Raised to gracefully park the workflow — finish current action, run trigger:park handler, then exit."""


class RobotFault(BaseException):
    """A robot command came back negative inside ``Runtime.raising()``:
    the motion did not finish. BaseException, like ActionCancelled: a
    recipe's ``except Exception`` must not swallow it. The recipe that
    sent the motion catches it and hands it to the action's recovery
    (workspace.recovery).

    ``code`` the controller's stat, ``cmd`` the command."""

    def __init__(self, code, cmd=""):
        self.code = int(code)
        self.cmd = str(cmd)
        super().__init__(code, cmd)

    def __str__(self):
        return f"{self.cmd} returned {self.code}"


class ErrTrip(RobotFault):
    """Stat ERR_HALT_STAT: the motion's err limits (``err=``) halted it
    — the joint lagged its setpoint (a collision, a jam). The robot is
    healthy and stopped on the path."""
    CODE = -700


class WatcherHalt(RobotFault):
    """A watcher (workspace.bt.watcher) halted the robot: it is healthy
    and stopped on the path. ``title``, ``text``, ``img``: the watcher's
    question."""

    def __init__(self, code, cmd, asked):
        super().__init__(code, cmd)
        self.title, self.text, self.img = asked


class RobotAlarm(RobotFault):
    """Any other negative stat (-600 halted / alarm, refusals): the
    robot cannot move until the operator clears the alarm."""


def robot_fault(code, cmd="") -> RobotFault:
    """The fault for a negative stat — the one mapping."""
    return (ErrTrip if int(code) == ErrTrip.CODE else RobotAlarm)(code, cmd)


@dataclass
class RTStatus:
    state: RTState = RTState.IDLE
    last_error: Optional[str] = None
    job_runs: int = 0
    job_pauses: int = 0
    job_resumes: int = 0
    kills: int = 0


class Runtime:
    """
    Scalable, thread-safe runtime gate.

    - Dynamic robot API forwarding via __getattr__ (no wrapper maintenance).
    - pause/resume gates via checkpoint().
    - kill() terminates the gate/worker thread (exits loops).
    - Can run a workflow in a dedicated internal thread.
    """

    def __init__(self, robot_api: Any = None, *, sleep_fn: Callable[[float], None] = time.sleep):
        self.robot_api = robot_api
        self._sleep = sleep_fn

        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)

        self._status = RTStatus()
        # halt_robot: the halts sent, the commands under way, the question
        self._halts = 0
        self._under_way = 0
        self._halt_asked: tuple = ("", "", None)
        self._pause_why: Optional[tuple] = None     # (title, text) of a pause without its card yet
        self._halt_owned = False                # it stopped a motion: that one's recovery asks
        self.watchers = None                    # the run's (bt.watcher.Watchers)
        self.watcher_choice: dict = {}          # the operator's switches, for this launch

        # ── operator value channel (rt.op) ──────────────────────────
        # Current values an operator surface binds to — NOT a timeline.
        # ``rt.step`` appends events; ``rt.op`` replaces values. Held in
        # memory only (nothing on the SD card), cleared at run start.
        # Writes mark keys dirty; the server drains them on its own
        # cadence (see ``op_drain``) so a hot loop cannot flood the
        # socket. Bounded by construction — see the caps below.
        self._op: dict = {}
        self._op_sizes: dict = {}   # key -> serialized bytes, for the total cap
        self._op_rev = 0
        self._op_dirty: set = set()
        self._op_unset: set = set()
        self._op_dropped: set = set()   # keys already warned about
        # Assets rt.op passes BY REFERENCE (rt.asset): key -> (n, mime,
        # bytes), served by the runtime server at /op/asset/<key>. Same
        # lifetime as the values: memory only, cleared at run start.
        self._assets: dict = {}
        self._asset_n = 0

        # ── per-item records (rt.record) ────────────────────────────
        # One record per ITEM the run works on (a sample, a vial, a
        # plate), keyed by the project's own identity for it (an
        # L-number, a slot). ``rt.op`` is the operator's current view;
        # this is the AUDIT: every write is also an append-only line in
        # the run's ``records.jsonl`` and the finished run is exported
        # as ``records.csv``. Same discipline as rt.op — the workflow
        # thread only writes memory; the server drains on its cadence
        # (``record_drain``) and does the file IO there.
        self._records: dict = {}          # item -> {field: value}
        self._rec_fields: list = []       # field names, first-seen order
        self._rec_rev = 0
        self._rec_dirty: dict = {}        # item -> {field: value} pending push
        self._rec_unset: dict = {}        # item -> set(field) pending push
        self._rec_lines: list = []        # jsonl lines pending write
        self._rec_carry: list = []        # (run_dir, lines, csv) from a cleared run
        self._rec_finalize = False        # write records.csv on next drain
        self._rec_run_dir: Optional[str] = None
        # The run's name, "2026-10-17_14-05-33": its records folder
        # (results/<stamp>) and its log folder (log/<stamp>, written by the
        # orchestrator from the "[run] start/end" console lines) share it.
        self.run_stamp: Optional[str] = None
        # The open run's log folder, log/<stamp>/ — the folder the
        # orchestrator's pump writes workspace.log / steps.log into, and
        # where workspace-side writers put the run's own files
        # (Core.robot_journal -> robot.jsonl). Set while a run is open,
        # None otherwise. Only under the orchestrator: it passes the
        # project's log/ folder as WORKSPACE_LOG_DIR; a notebook or a
        # bare script has none, so no run folder (same as steps.log).
        self.run_log_dir: Optional[str] = None
        self._rec_dropped: set = set()
        # Where runs land: ``<project>/runs``. Set by RuntimeServer from
        # the project dir; a script sets it itself. None = memory only.
        self.record_dir: Optional[str] = None

        # Project counters (rt.count) — totals that outlive runs and
        # upgrades, kept in the file launch.yaml's ``counts:`` names.
        # Same discipline as rt.record: the workflow thread only adds in
        # memory; the server's drain writes the file.
        self._counts: dict = {}           # name -> {field: total}
        self._count_dirty = False
        self._count_saved_at = 0.0
        self._count_dropped: set = set()
        self._count_file: Optional[str] = None
        self._count_io = threading.Lock()   # one save at a time (drain thread vs exit)

        # start-token handshake
        self._start_token = 0
        self._seen_start_token = 0

        # kill flag (kills thread loops) and why — kill(reason); "" while alive
        self._killed = False
        self._kill_reason = ""

        # stop flag (graceful stop — finish current action then stop)
        self._parking = False

        # cleanup flag — suppresses ParkRequested in checkpoint() during trigger:park / release
        self._in_cleanup = False

        # Replan (operator) — see ``replan``. ``None``, or the request's
        # public state: {"phase": "finishing", "waiting": [...]} while
        # the in-flight actions end, then {"phase": "choose", "items":
        # [...]} while the operator picks what to remove.
        self._replan: Optional[dict] = None
        self._replan_choice: Optional[dict] = None
        self._replan_hold = False
        self._replan_engine = False     # a BT run that can apply one (attach_replan)
        # Threads standing in checkpoint()'s pause wait (paused_workers).
        self._paused_threads: set = set()
        # The question the run is paused on (ask_operator).
        self._clear_offered = False
        self._choices: dict = {}        # ... and its own buttons (ask)
        self._paused_from: Optional[RTState] = None     # the state the last pause began in
        self._answer = "resume"

        # prevent concurrent worker() runs
        self._in_worker = False

        # internal workflow thread
        self._workflow_thread: Optional[threading.Thread] = None

        # thread-local operator marker — see operator_call() / _is_workflow_thread()
        self._op_tl = threading.local()

        self.on_state_change: Optional[Callable[[RTState, RTState], None]] = None
        # Fired on every state transition with the complete RTStatus
        # snapshot (state, last_error, job_runs, …). Wired by
        # ``RuntimeServer`` to broadcast on ``/ws/status`` so the UI
        # reacts to state changes within milliseconds rather than
        # waiting on the slower HTTP /status polling. Safe to call
        # under the runtime lock — the wired listener schedules the
        # broadcast on the IO loop and returns immediately.
        self.on_status: Optional[Callable[[dict], None]] = None
        # Sends the rt.op values written so far to the pages now, not at
        # the server's next flush. Wired by ``RuntimeServer``; for a
        # writer that keeps its own pace (a watcher: once a photo).
        self.on_op: Optional[Callable[[], None]] = None
        # Callback signature: (steps_snapshot: list, progress: int) → None.
        # ``progress`` is 0-100 or -1 when not set. Fired on every
        # workflow step (including progress-only updates) so the UI's
        # WS push never lags the polled HTTP /status — important for
        # the final 100% emission landing reliably in the operator UI.
        self.on_step: Optional[Callable[[list, int], None]] = None

        # workflow step tracking — the timeline is the LAST STEP_MAX
        # entries, by construction; a tab that connects gets that tail
        # once (step_info) and ONE ENTRY per step after (on_step), never
        # the list again. Unbounded and shipped whole on every step, a
        # 2800-disc apc run reached ~33 000 entries, ~3 MB per step to
        # each tab every second or two plus a 33 000-card redraw — the
        # tab's main thread starved and the 3D view "froze" after a few
        # hours. The total keeps counting past the tail.
        self._steps: deque = deque(maxlen=self.STEP_MAX)
        self._steps_total: int = 0
        self._progress: int = -1  # -1 = no progress, 0-100 = percentage

        # Per-RUN timing (Unix seconds). ``run_started_at`` is set the
        # moment the runtime first enters RUNNING for a given run, kept
        # across pause/resume, reset on the next cold start. ``run_
        # finished_at`` is set when the run terminates (RUNNING/PAUSED/
        # PARKING → IDLE/ERROR/KILLED). Lets ``/status`` report a stable
        # "Up" value the orchestrator can pass through unchanged — no
        # race with the orchestrator's polling loop.
        self.run_started_at: Optional[float] = None
        self.run_finished_at: Optional[float] = None
        # A fresh run's PREPARATION: True from the moment it begins (the
        # [run] start line, below) until the workflow says the robot is
        # about to move (``prepared()`` — the BT launcher calls it as the
        # engine starts), or the run ends. /status carries it as
        # ``preparing``; the pages show the run's card while it holds.
        self._preparing: bool = False
        # Run lifecycle hooks, fired at the SAME moment the stamps above
        # are set — the one authoritative "a run began" / "the run is
        # over" in the platform. ``on_run_end(state)`` receives the
        # terminal state ("IDLE", "ERROR" or "KILLED"). Anything that
        # must follow the run (the replay recorder) hangs off these,
        # never off a status broadcast. Called under the runtime lock:
        # do brief work, or schedule it.
        self.on_run_start: Optional[Callable[[], None]] = None
        self.on_run_end: Optional[Callable[[str], None]] = None
        # The run's record, log/<run>/episode.jsonl + photos (episode.py).
        self.episode = Episode(self)
        # Cameras' live video kept as files (recordings.py).
        self.recordings = Recordings(self)

    # ---------------------------------------------------------------------
    # Status helpers
    # ---------------------------------------------------------------------

    @property
    def status(self) -> RTStatus:
        with self._lock:
            return RTStatus(**self._status.__dict__)

    @property
    def state(self) -> RTState:
        with self._lock:
            return self._status.state

    @property
    def paused(self) -> bool:
        """True while the operator has the run paused. The BT engine
        polls this to hold its tick/replan loop — without it, an action
        failing before its first checkpoint would burn replans (and hit
        the abort cap) during a pause. PARKING is not paused: park needs
        the engine ticking to run the cleanup subtree."""
        with self._lock:
            return self._status.state == RTState.PAUSED

    def _set_state(self, new_state: RTState, *, err: Optional[str] = None) -> None:
        old = self._status.state
        if old == new_state and err is None:
            return
        self._status.state = new_state
        if err is not None:
            self._status.last_error = err
        # A notice is the pause's question (rt.notice) — it closes with
        # the pause, whichever way the run leaves it: Resume, Park, Kill.
        if old == RTState.PAUSED and new_state != RTState.PAUSED:
            self._fire(self._episode_resumed, new_state)
            self.notice(None)
        elif new_state == RTState.PAUSED:
            self._fire(self._episode_paused)

        # Per-run timing — single source of truth. Set when the run
        # actually begins, frozen when it ends. Pause/resume preserve
        # ``run_started_at`` so the operator's wall-clock view of a
        # paused-then-resumed run matches their expectation. ``time``
        # imported at the top of the module.
        if new_state in (RTState.RUNNING, RTState.PARKING) and old not in (
            RTState.RUNNING,
            RTState.PARKING,
        ):
            if old == RTState.PAUSED:
                self.run_finished_at = None  # resume — keep started
            else:
                self.run_started_at = time.time()
                self.run_finished_at = None
                self.run_stamp = self._new_run_stamp(self.run_started_at)
                if self.record_dir:
                    self._rec_run_dir = os.path.join(self.record_dir, self.run_stamp)
                log_root = os.environ.get("WORKSPACE_LOG_DIR")
                self.run_log_dir = os.path.join(log_root, self.run_stamp) if log_root else None
                # The run's boundary, IN THE CONSOLE: the orchestrator's log
                # pump opens log/<stamp>/ on this line (workspace_info.py).
                print(f"[run] start {self.run_stamp}", flush=True)
                self._preparing = True
                self._fire(self.episode.run_started, self.run_log_dir)
                self._fire(self.recordings.changed)     # rt.op was cleared
                self._fire(self.on_run_start)
        elif (
            new_state in (RTState.IDLE, RTState.ERROR, RTState.KILLED)
            and old in (RTState.RUNNING, RTState.PAUSED, RTState.PARKING)
        ):
            if self.run_started_at and not self.run_finished_at:
                self.run_finished_at = time.time()
            if self.run_started_at:
                # The run's own clock — the GUI's "Up": start to end, paused included.
                self.count("run.time", n=1, s=round(self.run_finished_at - self.run_started_at, 3))
            self._rec_finalize = True
            self._count_saved_at = 0.0        # the run's counts are written on the next drain
            self._preparing = False
            self.run_log_dir = None
            print(f"[run] end {self.run_stamp} ({new_state.value})", flush=True)
            self._fire(self.episode.run_ended, new_state.value)
            self._fire(self.recordings.run_ended)
            self._fire(self.on_run_end, new_state.value)

        self._cv.notify_all()
        self._push_status()

    def _episode_paused(self) -> None:
        self._paused_from = self._pre_pause_state
        note = self._op.get(NOTICE_KEY) or {}
        title, text = self._pause_why or (note.get("title") or "", note.get("text") or "")
        self.episode.line("paused", reason=title, text=text)

    def _episode_resumed(self, state: RTState) -> None:
        answer = self._answer if self._op.get(NOTICE_KEY) else None
        if state == RTState.KILLED:
            button = "Kill"
        elif state == RTState.PARKING and self._paused_from != RTState.PARKING:
            button = "Park"
        else:
            button = self._choices.get(answer) or ("Clear" if answer == "clear" else "Resume")
        self.episode.resumed(state.value, answer, button)

    def _push_status(self) -> None:
        """Push the status snapshot to any wired listener (e.g. the
        runtime_server's /ws/status broadcaster). The listener is
        expected to schedule its work asynchronously, so calling it
        under the runtime lock is safe."""
        cb = self.on_status
        if cb is not None:
            try:
                cb({
                    "state": str(self._status.state),
                    "last_error": self._status.last_error,
                    "job_runs": self._status.job_runs,
                    "job_pauses": self._status.job_pauses,
                    "job_resumes": self._status.job_resumes,
                    "kills": self._status.kills,
                    "preparing": self._preparing,
                })
            except Exception:
                pass

    @property
    def preparing(self) -> bool:
        """True while a fresh run prepares — see ``prepared``."""
        with self._lock:
            return self._preparing

    def prepared(self) -> None:
        """The run's preparation is over: the robot moves from here. The
        workflow calls it once, at that boundary — the BT launcher as its
        engine starts. Until then (planning, recipes, caches) the pages
        show the run's card over the console, so a wait before the first
        motion never reads as a frozen bench."""
        with self._lock:
            if not self._preparing:
                return
            self._preparing = False
            self._push_status()

    def _new_run_stamp(self, started: float) -> str:
        """Human-readable, sorts by time, no spaces: 2026-09-12_15-35-17;
        two runs in one second get _2, _3 — unique against the records
        folder, which shares the name."""
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(started))
        cand, n = stamp, 1
        while self.record_dir and os.path.exists(os.path.join(self.record_dir, cand)):
            n += 1
            cand = f"{stamp}_{n}"
        return cand

    @staticmethod
    def _fire(cb, *args) -> None:
        """Call a lifecycle hook; a hook must never break a state change."""
        if cb is None:
            return
        try:
            cb(*args)
        except Exception:
            pass

    def _set_state_with_callback(self, new_state: RTState, *, err: Optional[str] = None) -> None:
        cb = None
        old = None
        with self._lock:
            old = self._status.state
            self._set_state(new_state, err=err)
            cb = self.on_state_change
        if cb is not None:
            try:
                cb(old, new_state)
            except Exception:
                pass

    # ---------------------------------------------------------------------
    # Workflow step tracking
    # ---------------------------------------------------------------------

    _STEP_LEVELS = ("info", "success", "warning", "error", "progress")

    def event(self, title: str, text: str = "", *, camera=None, **about: Any) -> None:
        """Something happened that is worth looking at later, and the run
        goes on: an entry in the pendant's Watch section, with the video
        that led up to it, and a line in the run's record.

            rt.event("Tube missing", f"Rack 2, {well}", camera="inspection_oak_w_1")

        ``camera``: the component, or a list of them, whose last
        ``history_s`` seconds go with it (continuous cameras,
        vision-guide §2); None: no video. ``about``: the project's own keys
        for the record (``episode.jsonl``).

        From an action, a recipe, a component or a Watcher. Observability,
        as ``step``: it never pauses, never waits for the video and never
        fails the run. To stop the robot: a Watcher, or ``ask``."""
        cameras = [camera] if isinstance(camera, str) else list(camera or ())
        self.episode.noted(time.time(), str(title), str(text), cameras,
                           by=getattr(threading.current_thread(), "_bt_leaf", None), **about)

    def step(self, label, level: str = "info") -> None:
        """Mark a workflow step. Accumulates as a timeline in the dashboard.

        **Not pause-aware.** ``step`` is pure observability — it records a
        timeline entry and returns. It deliberately does NOT call
        ``checkpoint()`` so logging a step never blocks. If the runtime
        is paused, the pause is observed by the next pause-aware call
        (``rt.sleep`` / ``rt.delay`` / ``rt.<robot_method>`` /
        ``rt.checkpoint``). See docs/project-guide.md §9 for the
        full pause-aware/not-pause-aware map.

        level: 'info' (default), 'success', 'warning', 'error', or 'progress'.
        For progress: label is a number 0-100 (percentage).
        """
        if level not in self._STEP_LEVELS:
            level = "info"

        if level == "progress":
            # Progress: label is a number 0-100, stored separately, not in timeline
            val = max(0, min(100, int(label)))
            print(f"[STEP][progress] {val}%")
            with self._lock:
                self._progress = val
                total_snapshot = self._steps_total
            cb = self.on_step
            if cb is not None:
                try:
                    cb(None, val, total_snapshot)       # a progress tick: no new entry
                except Exception:
                    pass
            return

        print(f"[STEP][{level}] {label}")
        entry = {"label": str(label), "level": level}
        with self._lock:
            self._steps.append(entry)          # the deque drops the oldest past STEP_MAX
            self._steps_total += 1
            progress_snapshot = self._progress
            total_snapshot = self._steps_total
        # on_step(entry, progress, total) — the ONE new entry (None on a
        # progress tick), the current progress and the running total. The
        # timeline itself is never handed over here; step_info is the
        # snapshot a newcomer reads once.
        cb = self.on_step
        if cb is not None:
            try:
                cb(dict(entry), progress_snapshot, total_snapshot)
            except Exception:
                pass

    @property
    def step_info(self) -> Optional[dict]:
        with self._lock:
            if not self._steps and self._progress < 0:
                return None
            d = {"steps": list(self._steps), "total": self._steps_total}
            if self._progress >= 0:
                d["progress"] = self._progress
            return d

    # ── Step timeline (rt.step) ─────────────────────────────────────
    # How many steps the timeline keeps — the tail the dashboard shows;
    # the count of all steps keeps climbing beside it (step_info "total").
    STEP_MAX = 1000

    # ── Operator values (rt.op) ─────────────────────────────────────
    # Bounded by construction: a runaway project must not be able to
    # grow the store without limit on a Pi.
    OP_MAX_KEYS = 200
    OP_MAX_VALUE_BYTES = 4096
    ASK_MAX_INFO_BYTES = 2048       # rt.ask's info: the question must fit one value
    OP_MAX_TOTAL_BYTES = 65536

    def op(self, **values: Any) -> None:
        """Publish current operator-facing values (HMI binds to these).

        Replace semantics — writing ``weight`` again overwrites it;
        ``None`` removes the key. Values must be JSON-able and small:
        images and other assets are passed BY REFERENCE (a URL), never
        inlined.

            rt.op(state="Filling tube 3 of 8")
            rt.op(weight=12.4, last_image="/captures/apc/d_0142.jpg")

        Observability never blocks (project-guide §8): this never
        pauses, never raises into the workflow, and never touches the
        socket. It writes memory and marks the key dirty; the server
        flushes on its own cadence. A value that is unserialisable or
        over the caps is DROPPED with one log line — never a crash,
        never unbounded memory.
        """
        if NOTICE_KEY in values:
            values = {k: v for k, v in values.items() if k != NOTICE_KEY}
            self._op_warn(NOTICE_KEY, f"{NOTICE_KEY!r} is the platform's key — publish it with rt.notice()")
        self._op_write(values)

    def _op_write(self, values: dict) -> None:
        """Store ``values`` under rt.op's rules — the one writer, for
        rt.op and rt.notice alike."""
        if not values:
            return
        with self._lock:
            for key, val in values.items():
                k = str(key)
                if val is None:
                    if k in self._op:
                        del self._op[k]
                        self._op_sizes.pop(k, None)
                        self._op_unset.add(k)
                        self._op_dirty.discard(k)
                    continue
                try:
                    blob = json.dumps(val)
                except (TypeError, ValueError):
                    self._op_warn(k, f"value is not JSON-able ({type(val).__name__})")
                    continue
                if len(blob) > self.OP_MAX_VALUE_BYTES:
                    self._op_warn(k, f"value is {len(blob)}B > {self.OP_MAX_VALUE_BYTES}B "
                                     f"— pass large data by reference (a URL)")
                    continue
                if k not in self._op and len(self._op) >= self.OP_MAX_KEYS:
                    self._op_warn(k, f"store already holds {self.OP_MAX_KEYS} keys")
                    continue
                # Store a DETACHED copy round-tripped through the json we
                # just produced — never the caller's object. A project that
                # keeps a dict and mutates it later (bd's SLOT_INFO did,
                # via a shallow copy's shared inner dicts) would otherwise
                # mutate the store in place, sneaking an unserialisable
                # object past validation and poisoning every later call.
                # loads(blob) is serialisable by construction, so nothing
                # in the store can ever make a dumps raise again.
                parsed = json.loads(blob)
                if self._op.get(k) == parsed:
                    continue                      # no change, no traffic
                self._op[k] = parsed
                self._op_sizes[k] = len(blob)
                self._op_dirty.add(k)
                self._op_unset.discard(k)
            # Total-size guard: drop the newest offenders rather than
            # let the store creep past the cap over a long run. Cached
            # per-key sizes — no re-serialising the whole store per call.
            while len(self._op) > 1 and sum(self._op_sizes.values()) > self.OP_MAX_TOTAL_BYTES:
                k, _ = self._op.popitem()
                self._op_sizes.pop(k, None)
                self._op_dirty.discard(k)
                self._op_unset.add(k)
                self._op_warn(k, "store over total size cap — dropped")

    def _op_warn(self, key: str, why: str) -> None:
        """One line per distinct REASON, ever.

        Deduping on the key is not enough: hitting the key cap rejects a
        different key every call, so a loop would still flood. The
        reason is the thing worth saying once (the display-log lesson).
        """
        if why in self._op_dropped:
            return
        self._op_dropped.add(why)
        print(f"[op] dropped {key!r}: {why} (further of this kind suppressed)")

    def op_drain(self) -> Optional[dict]:
        """Pending delta, or None when nothing changed.

        ``{"rev": n, "set": {...}, "unset": [...]}``. The revision is
        monotonic so a client can spot a gap and resync rather than sit
        on a stale value.
        """
        with self._lock:
            if not self._op_dirty and not self._op_unset:
                return None
            self._op_rev += 1
            payload = {"rev": self._op_rev}
            if self._op_dirty:
                payload["set"] = {k: self._op[k] for k in self._op_dirty if k in self._op}
            if self._op_unset:
                payload["unset"] = sorted(self._op_unset)
            self._op_dirty.clear()
            self._op_unset.clear()
            return payload

    def op_snapshot(self) -> dict:
        """Full current state — what a connecting client gets."""
        with self._lock:
            return {"rev": self._op_rev, "set": dict(self._op), "snapshot": True}

    # ── The operator notice (rt.notice) ─────────────────────────────
    NOTICE_LEVELS = ("warning", "error", "info")

    def notice(self, title: Optional[str], text: str = "", *, level: str = "warning",
               img: Optional[bytes] = None, caption: str = "", clear: bool = False,
               choices: Optional[Dict[str, str]] = None,
               screen: str = "", info: Optional[dict] = None) -> None:
        """Ask the operator for something, on the pendant — a modal the
        FRAME draws over the project's screen, with Resume (the bar's
        own command) and Dismiss.

            rt.notice("Cap still on the tube in A1",
                      "Make sure the cap sits on the tube, not tight.",
                      img=jpeg, caption="presence 0.93")
            rt.pause()
            rt.checkpoint()          # blocks until Resume

        A notice is the PAUSE's question: publish it with rt.pause() as
        above; the runtime takes it down when the run leaves the pause —
        Resume, Park or Kill — so never clear it yourself. The frame
        draws whatever is set. A second notice in the same
        pause replaces the first; ``None`` takes it down early.
        ``level``: warning ("Operator needed") | error ("Run stopped") |
        info ("Notice"). ``img`` is a picture's bytes (a JPEG), held as
        the ``notice`` rt.asset; ``caption`` is drawn on it. ``clear``
        adds the Clear button, ``choices`` a question's own buttons in
        the place of Resume, ``screen`` / ``info`` the project's own
        screen for it (ask_operator's and ask's; not for a project's own
        notice — nothing would answer them: use rt.ask).

        Observability never blocks (project-guide §8): never pauses,
        never raises — an unknown level is drawn as a warning, with a
        log line."""
        if title is None:
            self.asset(NOTICE_KEY, None)
            self._op_write({NOTICE_KEY: None})
            return
        if level not in self.NOTICE_LEVELS:
            print(f"[notice] level {level!r} is not one of {self.NOTICE_LEVELS} — drawn as a warning")
            level = "warning"
        path = self.asset(NOTICE_KEY, img)          # None removes a previous picture
        self._op_write({NOTICE_KEY: dict(level=level, title=str(title), text=str(text or ""),
                                         img=path, caption=str(caption or ""), clear=bool(clear),
                                         choices=[[k, v] for k, v in (choices or {}).items()],
                                         screen=str(screen or ""), info=info or {})})

    # ── Assets (rt.asset) ────────────────────────────────────────────
    # What rt.op passes BY REFERENCE — a picture an operator screen shows,
    # held in memory (never the SD card) and served by the runtime server.
    # Bounded like the values: a handful of keys, each a few MB at most.
    ASSET_MAX_KEYS = 16
    ASSET_MAX_BYTES = 4 * 1024 * 1024
    _ASSET_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

    def asset(self, key: str, data: Optional[bytes], mime: str = "image/jpeg") -> Optional[str]:
        """Hold ``data`` (bytes — a JPEG, a PNG) in memory as ``key`` and
        return the path the runtime server serves it at —
        ``/op/asset/<key>?v=<n>``, ``n`` new on every write so a screen
        never shows a stale copy. Put the path in rt.op; the screen loads
        it over HTTP (``api.url(path)`` on a project pendant), so the
        socket carries only the reference.

            rt.op(inspection={..., "img": rt.asset("inspection", jpeg)})

        Replace semantics; ``None`` removes. Memory only, cleared at run
        start. Observability never blocks (project-guide §8): never
        raises — a bad key, a non-bytes value or one over the caps is
        DROPPED with one log line per reason, and returns None."""
        k = str(key)
        if not self._ASSET_KEY.match(k):
            self._op_warn(k, "asset key must be 1-64 of A-Z a-z 0-9 _ . -")
            return None
        with self._lock:
            if data is None:
                self._assets.pop(k, None)
                return None
            if not isinstance(data, (bytes, bytearray)):
                self._op_warn(k, f"asset is {type(data).__name__}, not bytes")
                return None
            if len(data) > self.ASSET_MAX_BYTES:
                self._op_warn(k, f"asset is {len(data)}B > {self.ASSET_MAX_BYTES}B")
                return None
            if k not in self._assets and len(self._assets) >= self.ASSET_MAX_KEYS:
                self._op_warn(k, f"already holding {self.ASSET_MAX_KEYS} assets")
                return None
            self._asset_n += 1
            self._assets[k] = (self._asset_n, str(mime), bytes(data))
            return f"/op/asset/{k}?v={self._asset_n}"

    def asset_get(self, key: str):
        """``(mime, bytes)`` of an rt.asset, or None — the runtime
        server's read."""
        with self._lock:
            a = self._assets.get(str(key))
            return None if a is None else (a[1], a[2])

    def _clear_ops(self) -> None:
        self._op.clear()
        self._assets.clear()
        self._op_sizes.clear()
        self._op_dirty.clear()
        self._op_unset.clear()
        self._op_dropped.clear()
        # rev keeps climbing across runs: a client that reconnects mid
        # transition must never see a revision go backwards.

    # ── Per-item records (rt.record) ─────────────────────────────────
    # A bound on memory, not a batch size: a row is a few hundred bytes,
    # so 10 000 rows is a few MB in the runtime and one snapshot of that
    # size on a pendant connect. apc runs two full holders — 3570 discs,
    # one row each — so the cap sits well above the largest known run.
    RECORD_MAX_ITEMS = 10000
    RECORD_MAX_VALUE_BYTES = 4096

    def record(self, item: Any, **fields: Any) -> None:
        """Attach fields to one item's record — the per-sample audit trail.

        ``item`` is the project's identity for the thing being worked
        on (an L-number, a slot name); ``fields`` are plain JSON-able
        values. Merge semantics per item: writing ``weight_g`` again
        overwrites it, ``None`` removes it. With no fields the item is
        only registered, which is how a Start action seeds every row
        before anything is measured.

            rt.record("L2508-0142", barcode=code, barcode_ok=code == expected)
            rt.record("L2508-0142", weight_g=12.34)
            rt.record("L2508-0142", status="done")

        Write a value where it is PRODUCED — the action that read the
        device, at the moment the reading is valid — never from a
        summary at the end. Every call is one append-only line in the
        run's ``records.jsonl`` with a timestamp, so the file is the
        history and the CSV (``record_csv``) is a projection of it.

        Never blocks (project-guide §8): memory only from the workflow
        thread; the server's drain does the file IO. Over-cap or
        unserialisable values are dropped with one log line per reason.
        """
        key = str(item)
        with self._lock:
            rec = self._records.get(key)
            new = rec is None
            if new:
                if len(self._records) >= self.RECORD_MAX_ITEMS:
                    self._rec_warn(key, f"store already holds {self.RECORD_MAX_ITEMS} items")
                    return
                rec = self._records[key] = {}
            set_: dict = {}
            unset: list = []
            for f, val in fields.items():
                name = str(f)
                if val is None:
                    if name in rec:
                        del rec[name]
                        unset.append(name)
                    continue
                try:
                    blob = json.dumps(val)
                except (TypeError, ValueError):
                    self._rec_warn(name, f"value is not JSON-able ({type(val).__name__})")
                    continue
                if len(blob) > self.RECORD_MAX_VALUE_BYTES:
                    self._rec_warn(name, f"value is {len(blob)}B > {self.RECORD_MAX_VALUE_BYTES}B")
                    continue
                parsed = json.loads(blob)          # detached copy
                if name not in self._rec_fields:
                    self._rec_fields.append(name)
                if name in rec and rec[name] == parsed:
                    continue                       # no change, no line
                rec[name] = parsed
                set_[name] = parsed
            if not new and not set_ and not unset:
                return
            d = self._rec_dirty.setdefault(key, {})
            d.update(set_)
            if unset:
                u = self._rec_unset.setdefault(key, set())
                for name in unset:
                    u.add(name)
                    d.pop(name, None)
            line: dict = {"t": round(time.time(), 3), "item": key}
            if set_ or new:
                line["set"] = set_
            if unset:
                line["unset"] = unset
            self._rec_lines.append(line)

    def _rec_warn(self, key: str, why: str) -> None:
        if why in self._rec_dropped:
            return
        self._rec_dropped.add(why)
        print(f"[record] dropped {key!r}: {why} (further of this kind suppressed)")

    def records(self) -> dict:
        """Every item's record — a detached copy, in first-seen order."""
        with self._lock:
            return json.loads(json.dumps(self._records))

    def record_columns(self) -> list:
        with self._lock:
            return list(self._rec_fields)

    @property
    def record_run_dir(self) -> Optional[str]:
        """This run's folder under ``record_dir`` once anything was written."""
        return self._rec_run_dir

    def record_csv(self, columns: Optional[list] = None) -> str:
        """The records as CSV text — ``item`` first, then ``columns`` (or
        every field in first-seen order). Nested values are JSON."""
        with self._lock:
            cols = list(columns) if columns else list(self._rec_fields)
            rows = [(k, dict(v)) for k, v in self._records.items()]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["item"] + cols)
        for key, rec in rows:
            w.writerow([key] + [self._csv_cell(rec.get(c)) for c in cols])
        return buf.getvalue()

    @staticmethod
    def _csv_cell(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, str):
            return v
        return json.dumps(v)

    def record_snapshot(self) -> dict:
        """Full current state — what a connecting client gets."""
        with self._lock:
            return {"rev": self._rec_rev, "columns": list(self._rec_fields),
                    "set": json.loads(json.dumps(self._records)), "snapshot": True}

    def record_drain(self) -> Optional[dict]:
        """Pending delta (or None), and the file IO for what was written.

        Called by the server on the op cadence; a script without a server
        calls it itself once at the end. Appends the pending jsonl lines
        under ``record_dir/<run stamp>/records.jsonl`` and, once the run
        has ended, writes ``records.csv`` beside them.
        """
        with self._lock:
            lines, self._rec_lines = self._rec_lines, []
            finalize, self._rec_finalize = self._rec_finalize, False
            carry, self._rec_carry = self._rec_carry, []
            delta = None
            if self._rec_dirty or self._rec_unset:
                self._rec_rev += 1
                delta = {"rev": self._rec_rev, "columns": list(self._rec_fields)}
                if self._rec_dirty:
                    delta["set"] = {k: dict(v) for k, v in self._rec_dirty.items()}
                if self._rec_unset:
                    delta["unset"] = {k: sorted(v) for k, v in self._rec_unset.items()}
                self._rec_dirty.clear()
                self._rec_unset.clear()
            csv_text = self.record_csv() if (finalize and self._records) else None
            started = self.run_started_at
        for run_dir, c_lines, c_csv in carry:
            self._record_persist(run_dir, c_lines, c_csv)
        if lines or csv_text:
            if self._rec_run_dir is None and self.record_dir:
                # Recorded outside a run (a script): name it as a run would be.
                self._rec_run_dir = os.path.join(
                    self.record_dir, self._new_run_stamp(started or time.time()))
            self._record_persist(self._rec_run_dir, lines, csv_text)
        return delta

    def _record_persist(self, run_dir: Optional[str], lines: list, csv_text: Optional[str]) -> None:
        if not run_dir:
            return
        try:
            fresh = not os.path.isdir(run_dir)
            os.makedirs(run_dir, exist_ok=True)
            if fresh:
                # The server runs under sudo, so this folder would be
                # root's — and the operator's file browser could see a
                # run it cannot delete. Hand it to whoever launched.
                from workspace.project_dirs import hand_back
                hand_back(run_dir)
            path = os.path.join(run_dir, "records.jsonl")
            if lines:
                fresh = not os.path.exists(path)
                with open(path, "a") as fp:
                    if fresh:
                        fp.write(json.dumps({"meta": {
                            "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "run_dir": run_dir}}) + "\n")
                    for ln in lines:
                        fp.write(json.dumps(ln, separators=(",", ":")) + "\n")
            if csv_text:
                with open(os.path.join(run_dir, "records.csv"), "w") as fp:
                    fp.write(csv_text)
        except OSError as ex:
            self._rec_warn(run_dir, f"cannot write run records: {ex}")

    # ── Project counters (rt.count) ──────────────────────────────────
    #: At most one write of counts.json per this many seconds while a run
    #: counts — the file lives on the Pi's SD card. Run end and process
    #: exit write at once (count_drain(force=True)).
    COUNT_SAVE_S = 5.0

    def count(self, name: str, **amounts: Any) -> None:
        """Add to a project counter — totals that survive runs, restarts
        and upgrades, in the file launch.yaml's ``counts:`` names.

        EXPLICIT: every keyword adds its value to the field of the same
        name, and nothing else changes — there is no implicit "+1".

            rt.count("dose.MeCl", n=1, ul=3000)    # one more dose, 3000 µL more
            rt.count("tube.moved", n=1)

        ``name`` is any text (the dot is only a convention for grouping).
        Amounts are numbers ≥ 0 — a counter only grows. A call with an
        invalid amount is dropped WHOLE (never half-applied), with one
        log line per reason.

        Count what really happened, where it happened — the action that
        did it, after it succeeded. The platform counts what it is told:
        a simulated run counts too unless the project says otherwise.

        Never blocks: memory only from the workflow thread; the server's
        drain writes the file. With no file set (no ``counts:`` in
        launch.yaml) the totals stay in memory only — said once.
        """
        key = str(name)
        if not key:
            self._count_warn("", "empty counter name")
            return
        add: dict = {}
        for f, v in amounts.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                self._count_warn(key, f"{f}={v!r} is not a number")
                return
            if v != v or v in (float("inf"), float("-inf")) or v < 0:
                self._count_warn(key, f"{f}={v!r} — amounts are finite and ≥ 0")
                return
            add[str(f)] = v
        if not add:
            return
        if self._count_file is None and "no file" not in self._count_dropped:
            self._count_dropped.add("no file")
            print("[count] no counts file (launch.yaml has no counts: key) — "
                  "rt.count totals stay in memory only")
        with self._lock:
            row = self._counts.setdefault(key, {})
            for f, v in add.items():
                row[f] = row.get(f, 0) + v
            self._count_dirty = True

    def counts(self) -> dict:
        """Every counter's totals — a detached copy."""
        with self._lock:
            return json.loads(json.dumps(self._counts))

    @property
    def count_file(self) -> Optional[str]:
        """The file rt.count's totals live in (launch.yaml ``counts:``).
        Setting it loads the totals already there — the counters
        continue, they never restart. Set by RuntimeServer from the
        project; a script sets it itself and calls
        ``count_drain(force=True)`` at the end."""
        return self._count_file

    @count_file.setter
    def count_file(self, path: Optional[str]) -> None:
        loaded = self._count_load(path) if path else {}
        with self._lock:
            # Anything counted before the file was known adds on top.
            for name, row in self._counts.items():
                dst = loaded.setdefault(name, {})
                for f, v in row.items():
                    dst[f] = dst.get(f, 0) + v
            self._counts = loaded
            self._count_dirty = bool(path) and self._count_dirty
            self._count_file = path

    def _count_load(self, main: str) -> dict:
        """The counts file, else its ``.bak`` — a power cut between the
        two renames of a save leaves only the backup. Neither readable:
        the bad file is set aside (never overwritten) and counting starts
        from zero, said once."""
        for path in (main, main + ".bak"):
            if not os.path.exists(path):
                continue
            try:
                with open(path) as fp:
                    data = json.load(fp)
                counts = data.get("counts")
                if isinstance(counts, dict) and all(isinstance(r, dict) for r in counts.values()):
                    if path != main:
                        print(f"[count] {main} unreadable — continuing from {path}")
                    return counts
            except (OSError, ValueError, AttributeError):
                pass
        if os.path.exists(main):
            bad = f"{main}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
            try:
                os.replace(main, bad)
            except OSError:
                pass
            print(f"[count] {main} and its backup are unreadable — set aside as {bad}; "
                  f"counting from zero")
        return {}

    def count_drain(self, force: bool = False) -> None:
        """Write the counts file when something was counted — at most
        once per COUNT_SAVE_S, or now with ``force`` (run end, exit). The
        write is crash-safe: a temp file, fsync, the old file kept as
        ``<file>.bak``, then an atomic rename.

        Blocking file IO (an fsync on the SD card: ~5-30 ms) — call it
        from a thread of its own, never the workflow thread or the
        server's IO loop (RuntimeServer runs it on a worker). The
        folder is created when missing; a missing or deleted file is
        simply written again from the totals in memory."""
        with self._count_io:
            self._count_save(force)

    def _count_save(self, force: bool) -> None:
        with self._lock:
            if not self._count_dirty or not self._count_file:
                return
            if not force and time.time() - self._count_saved_at < self.COUNT_SAVE_S:
                return
            main = self._count_file
            blob = json.dumps({"updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                               "counts": self._counts}, indent=1, sort_keys=True)
            self._count_dirty = False
            self._count_saved_at = time.time()
        folder = os.path.dirname(main) or "."
        tmp = main + ".tmp"
        try:
            fresh = not os.path.isdir(folder)
            os.makedirs(folder, exist_ok=True)
            if fresh:
                from workspace.project_dirs import hand_back
                hand_back(folder)
            with open(tmp, "w") as fp:
                fp.write(blob)
                fp.flush()
                os.fsync(fp.fileno())
            if os.path.exists(main):
                os.replace(main, main + ".bak")
            os.replace(tmp, main)
            dfd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
            from workspace.project_dirs import hand_back
            hand_back(main)
        except OSError as ex:
            with self._lock:
                self._count_dirty = True          # try again next drain
            why = f"cannot write {main}: {ex}"
            if why not in self._count_dropped:
                self._count_dropped.add(why)
                print(f"[count] {why} — totals kept in memory, retried on the next save")

    def _count_warn(self, key: str, why: str) -> None:
        if why in self._count_dropped:
            return
        self._count_dropped.add(why)
        print(f"[count] dropped {key!r}: {why} (further of this kind suppressed)")

    def _clear_records(self) -> None:
        # Anything the last run left unwritten travels with its own run
        # dir so a Start right after an End never loses an audit line.
        if self._rec_lines or self._rec_finalize:
            csv_text = self.record_csv() if (self._rec_finalize and self._records) else None
            self._rec_carry.append((self._rec_run_dir, self._rec_lines, csv_text))
        self._records.clear()
        self._rec_fields.clear()
        self._rec_dirty.clear()
        self._rec_unset.clear()
        self._rec_lines = []
        self._rec_finalize = False
        self._rec_run_dir = None
        self._rec_dropped.clear()
        # rev keeps climbing across runs, like the op rev.

    def _clear_steps(self) -> None:
        self._steps.clear()
        self._steps_total = 0
        self._progress = -1

    # ---------------------------------------------------------------------
    # Control API
    # ---------------------------------------------------------------------

    def start(self) -> None:
        """Issue a start token, or resume if paused."""
        with self._lock:
            if self._killed:
                return  # dead runtime

            st = self._status.state
            if st == RTState.PAUSED:
                pre = getattr(self, "_pre_pause_state", None) or RTState.RUNNING
                self._pre_pause_state = None
                if self._parking or pre != RTState.IDLE:
                    self._status.job_resumes += 1
                    # Park is a sticky flag: if the user parked, then paused
                    # mid-park, then resumed, we go back to PARKING (not
                    # RUNNING) so the park-cleanup pipeline keeps draining.
                    self._set_state(RTState.PARKING if self._parking else RTState.RUNNING)
                    # No token bump here — the state transition itself wakes
                    # everyone via cv.notify_all. ``wait_for_start`` accepts
                    # state==RUNNING as an exit condition (so a thread that
                    # hasn't yet consumed a start token still wakes), and
                    # ``checkpoint`` exits on state!=PAUSED. Bumping the
                    # token would queue a phantom restart that fires after
                    # the current workflow completes — replaying the full
                    # protocol unintendedly.
                    self._cv.notify_all()
                    return
                # Paused-from-IDLE + Start: there is no run to resume —
                # this is a REAL start. Drop back to IDLE and fall
                # through to the token bump so the run begins with
                # proper stamping (claiming RUNNING here would make the
                # gate skip the run_started_at stamp: uptime/started
                # would read null for the whole run).
                self._set_state(RTState.IDLE)

            if st in (RTState.RUNNING, RTState.PARKING):
                return

            self._start_token += 1
            self._status.last_error = None
            self._clear_steps()
            self._clear_ops()
            self._clear_records()
            self._set_state(RTState.IDLE)
            self._cv.notify_all()

    def pause(self) -> None:
        with self._lock:
            if self._killed:
                return
            # PARKING is also pausable — Park is a flag, the workflow is
            # still executing recipes until the next checkpoint catches
            # ParkRequested, and the operator must be able to halt it
            # mid-stride (e.g. to clear a robot alarm before cleanup).
            if self._status.state in (RTState.RUNNING, RTState.IDLE, RTState.PARKING):
                self._pre_pause_state = self._status.state
                self._status.job_pauses += 1
                self._set_state(RTState.PAUSED)
                self._cv.notify_all()

    # The drives' settle after a motors-on, before any work goes on.
    MOTOR_SETTLE_S = 0.5

    def motors_on(self, settle: Optional[float] = None) -> bool:
        """The operator pressed Start or Resume: the robot may move now,
        so its motors come on first, then ``MOTOR_SETTLE_S`` for the
        drives before anything continues. Called by the runtime server
        for those presses (and Clear, which moves the robot too) only — never on its own (Replan never
        turns the motors on; an operator who switched them off to move
        the arm by hand gets them back with the press that means "go").

        An operator call: it passes the pause gate. A refusal (robot in
        alarm: a negative code) or a dead link (ConnectionError) is put
        on the timeline as a warning and the press goes on — the first
        motion then fails and pauses with its cause. In sim it reaches
        the simulator. Returns True when the motors answered on."""
        if self.robot_api is None or self._killed:
            return False
        try:
            with self.operator_call():
                rc = self.motor(1)
        except Exception as ex:
            self.step(f"Motors on failed: {type(ex).__name__}: {ex}", level="warning")
            return False
        if isinstance(rc, (int, float)) and not isinstance(rc, bool) and rc < 0:
            self.step(f"Motors on refused (code {int(rc)}) — clear the robot alarm", level="warning")
            return False
        self._sleep(self.MOTOR_SETTLE_S if settle is None else float(settle))
        return True

    def resume(self) -> None:
        with self._lock:
            if self._killed:
                return
            if self._status.state == RTState.PAUSED:
                # A Replan still open (not applied) closes with the
                # pause: Replan lives inside Pause, never after it.
                if self._replan is not None and self._replan_choice is None \
                        and self._replan.get("phase") != "applying":
                    self._replan = None
                self._status.job_resumes += 1
                # Restore the PRE-PAUSE state — resuming an idle pause
                # must return to IDLE, not claim RUNNING: the workflow
                # gate would then start the real run with the state
                # already RUNNING, skipping the run_started_at stamp
                # (uptime/started read null in the GUI forever after).
                # A park flag still wins: resume to PARKING so the
                # cleanup pipeline keeps draining.
                pre = getattr(self, "_pre_pause_state", None) or RTState.RUNNING
                if self._parking:
                    self._set_state(RTState.PARKING)
                elif pre == RTState.IDLE:
                    self._set_state(RTState.IDLE)
                else:
                    self._set_state(RTState.RUNNING)
                self._pre_pause_state = None
                self._cv.notify_all()

    def park(self) -> None:
        """Request graceful park — current action finishes, then
        ParkRequested is raised at next checkpoint, followed by every
        ``trigger="park"`` Action class running once in sequence."""
        with self._lock:
            if self._killed or self._parking:
                return
            self._parking = True
            self._replan = None             # Park wins over a pending Replan
            self._replan_choice = None
            self._replan_hold = False
            self._set_state(RTState.PARKING)
            # If paused, resume so the checkpoint can see the stop flag
            self._cv.notify_all()

    @property
    def parking(self) -> bool:
        return self._parking

    # ── Replan: the operator removes items, inside Pause ─────────────
    #
    # Replan exists only inside Pause — it adds no new way of stopping
    # the robot. The flow (bt-framework-guide §8.6), each step a status
    # push on ``status["replan"]``:
    #
    #   replan()          operator, PAUSED only  -> {"phase": "opening"}
    #   replan_offer()    engine: the items      -> {"phase": "choose", "items"}
    #                     or why there are none  -> {"phase": "unavailable", "why"}
    #   replan_choose()   operator: the choice   -> {"phase": "applying", ...}
    #   replan_done()     engine: applied        -> None (a step says what was done)
    #   replan_failed()   engine: refused        -> {"phase": "choose", "error"}
    #   replan_cancel()   operator, or Resume    -> None, nothing changed
    #
    # The engine does the work (BTEngine._replan_paused): it waits until
    # every worker thread stands at a checkpoint, checks everything,
    # then terminates the actions tied to the removed items, removes
    # them from the plan and the 3D scene, and replans.

    def attach_replan(self, on: bool) -> None:
        """Engine: a BT run that can apply a Replan is in progress
        (BTEngine.run, for its whole duration) — or no longer."""
        with self._lock:
            self._replan_engine = bool(on)
            self._push_status()

    def _replan_why_not(self) -> Optional[str]:
        """Why a Replan cannot be opened now, or None when it can — THE
        rule, used by ``replan()`` and published as ``status.replan_ok``
        so a button is never clickable and then refused."""
        if self._killed:
            return "the run was killed"
        if self._parking:
            return "not while parking"
        if not getattr(self, "_replan_engine", False):
            return "no run in progress"
        if self._status.state != RTState.PAUSED:
            return "pause the run first — Replan works only while paused"
        return None

    @property
    def replan_available(self) -> tuple:
        """``(ok, why)`` — see ``_replan_why_not``."""
        with self._lock:
            why = self._replan_why_not()
            return (why is None, why or "")

    def replan(self) -> None:
        """Operator: open a Replan (see ``_replan_why_not``), one at a
        time."""
        with self._lock:
            why = self._replan_why_not()
            if why is not None:
                raise ValueError(f"Replan is not available: {why}")
            if self._replan is not None:
                return
            self._replan = {"phase": "opening"}
            self._replan_choice = None
            self._push_status()

    @property
    def replan_requested(self) -> bool:
        with self._lock:
            return self._replan is not None

    @property
    def replan_info(self) -> Optional[dict]:
        with self._lock:
            return None if self._replan is None else json.loads(json.dumps(self._replan, default=str))

    def replan_offer(self, items, unavailable: Optional[str] = None) -> None:
        """Engine: the items the operator may remove — or, when the run
        cannot take items out at all, why (the dialog says so; Cancel or
        Resume closes it)."""
        with self._lock:
            if self._replan is None or self._replan.get("phase") != "opening":
                return
            self._replan = ({"phase": "unavailable", "why": str(unavailable)} if unavailable
                            else {"phase": "choose", "items": list(items)})
            self._push_status()

    def replan_choose(self, items, reason: str = "") -> None:
        """Operator: the items to remove. Only while they are offered."""
        with self._lock:
            if self._replan is None or self._replan.get("phase") != "choose":
                raise ValueError("no Replan is waiting for a choice")
            offered = {json.dumps(r["item"]): r["item"] for r in self._replan.get("items", [])}
            chosen = []
            for it in items or []:
                key = json.dumps(it)
                if key not in offered:
                    raise ValueError(f"{it!r} is not an item of this run")
                if offered[key] not in chosen:
                    chosen.append(offered[key])
            if not chosen:
                raise ValueError("choose at least one item — or close the dialog")
            self._replan_choice = {"items": chosen, "reason": str(reason or "").strip()}
            self._replan = dict(self._replan, phase="applying", waiting=None, error=None)
            self._push_status()
            self._cv.notify_all()

    def replan_take(self) -> Optional[dict]:
        """Engine: the operator's choice, once (``None`` until made)."""
        with self._lock:
            c, self._replan_choice = self._replan_choice, None
            return c

    def replan_put_back(self, choice: dict, waiting: str) -> None:
        """Engine: not yet — the choice waits (``waiting`` says why)."""
        with self._lock:
            if self._replan is None:
                return
            self._replan_choice = choice
            if self._replan.get("waiting") != waiting:
                self._replan = dict(self._replan, waiting=waiting)
                self._push_status()

    def replan_failed(self, error: str) -> None:
        """Engine: the choice was refused; NOTHING was changed."""
        with self._lock:
            if self._replan is None:
                return
            self._replan = dict(self._replan, phase="choose", waiting=None, error=str(error))
            self._push_status()

    def replan_done(self) -> None:
        with self._lock:
            self._replan = None
            self._replan_choice = None
            self._push_status()

    def replan_cancel(self) -> None:
        """Operator: close the Replan without changing anything. Refused
        once the choice is being applied."""
        with self._lock:
            if self._replan is None:
                return
            if self._replan.get("phase") == "applying" and self._replan_choice is None:
                raise ValueError("the removal is being applied — it cannot be cancelled now")
            self._replan = None
            self._replan_choice = None
            self._push_status()

    @property
    def replan_hold(self) -> bool:
        """While True, no BT leaf starts: set by the engine between an
        applied Replan and the rebuild of the plan (the actions that
        were paused mid-way finish first). No exceptions."""
        return bool(getattr(self, "_replan_hold", False))

    def set_replan_hold(self, on: bool) -> None:
        self._replan_hold = bool(on)

    def paused_workers(self) -> set:
        """Idents of the workflow threads standing in the pause wait of
        ``checkpoint()`` right now — at a checkpoint, no robot command
        in flight from them."""
        with self._lock:
            return set(self._paused_threads)

    def wake_workers(self) -> None:
        """Wake every thread waiting in ``checkpoint()`` — a worker the
        engine just marked cancelled unwinds at once, still paused."""
        with self._lock:
            self._cv.notify_all()

    def _push_status(self) -> None:
        """A status change that is not a state transition (Replan) —
        the same push a transition makes."""
        cb = self.on_status
        if cb is not None:
            try:
                cb({"state": str(self._status.state)})
            except Exception:
                pass

    @property
    def killed(self) -> bool:
        return self._killed

    @property
    def kill_reason(self) -> str:
        """Why the run was killed — the ``reason`` given to ``kill``;
        "" while it is not."""
        return self._kill_reason

    def kill(self, reason: str) -> None:
        """Kill runtime and join workflow thread.

        ``reason`` — who ended the run and why, in the operator's words
        (required: a killed run always says why). It goes on the timeline
        and the console as an error, and into ``status.last_error`` (the
        dashboard's Last error). A killed runtime refuses every later
        command but Kill; the operator Kills and Launches to run again."""
        with self._lock:
            if self._killed:
                return
            self._killed = True
            self._kill_reason = str(reason)
            self._replan = None
            self._replan_choice = None
            self._replan_hold = False
            self._status.kills += 1
            self._set_state(RTState.KILLED, err=f"Run killed: {reason}")
            self._start_token += 1
            self._cv.notify_all()
        self.step(f"Run killed: {reason}. Kill and Launch to run again.", level="error")

        # join internal workflow thread outside lock
        if self._workflow_thread:
            self._workflow_thread.join()
            self._workflow_thread = None

    def reset(self) -> None:
        """Reset runtime after kill() or stop()."""
        with self._lock:
            self._killed = False
            self._kill_reason = ""
            self._parking = False
            self._in_cleanup = False
            self._replan = None
            self._replan_choice = None
            self._replan_hold = False
            self._status.last_error = None
            self._status.state = RTState.IDLE
            self._cv.notify_all()

    # ---------------------------------------------------------------------
    # Gate helpers for your thread model
    # ---------------------------------------------------------------------

    def mark_running(self) -> None:
        if self._killed:
            raise KillRequested()
        if self._parking:
            raise ParkRequested()
        # recipes, planner, caches built since the scene: long-lived too
        from workspace.lag import freeze_heap
        freeze_heap("run start")
        self._set_state_with_callback(RTState.RUNNING)

    def mark_idle(self) -> None:
        if self._killed:
            raise KillRequested()
        # Clear any pending park / cleanup flags from the run we're
        # leaving. Without this, after a Park the runtime transitions
        # to IDLE but ``_parking`` stays True — the next ``mark_running``
        # would immediately raise ParkRequested, killing the gate loop
        # before the new run can start.
        with self._lock:
            self._parking = False
            self._in_cleanup = False
            self._replan = None
            self._replan_choice = None
            self._replan_hold = False
        self._set_state_with_callback(RTState.IDLE)

    def mark_error(self, ex: Exception) -> None:
        self._set_state_with_callback(RTState.ERROR, err=f"{type(ex).__name__}: {ex}")

    def wait_for_start(self) -> None:
        """Block until start token; exits if killed or ended.

        Also exits when state transitions to RUNNING — covers the case
        where the operator paused before any workflow thread existed
        (e.g. a critical-device auto-pause between Launch and Start);
        the user clicks Start to resume, state goes RUNNING without
        bumping the token (because bumping would phantom-restart a
        live workflow), and a freshly-spawned gate-loop still wakes.
        """
        with self._lock:
            while True:
                if self._killed:
                    raise KillRequested()
                if self._parking:
                    raise ParkRequested()
                if self._seen_start_token != self._start_token:
                    self._seen_start_token = self._start_token
                    return
                if self._status.state == RTState.RUNNING:
                    self._seen_start_token = self._start_token
                    return
                self._cv.wait()

    # ---------------------------------------------------------------------
    # Optional worker loop (also exits on kill)
    # ---------------------------------------------------------------------

    def worker(self, job_fn: Callable[..., T], /, **kwargs) -> Optional[T]:
        with self._lock:
            if self._in_worker:
                raise RuntimeError("Runtime.worker() is already running in another thread.")
            self._in_worker = True

        result: Optional[T] = None
        try:
            while True:
                self.wait_for_start()
                self._set_state_with_callback(RTState.RUNNING)
                with self._lock:
                    self._status.job_runs += 1
                try:
                    result = job_fn(**kwargs)
                except KillRequested:
                    raise
                except Exception as ex:
                    self._set_state_with_callback(RTState.ERROR, err=f"{type(ex).__name__}: {ex}")
                self._set_state_with_callback(RTState.IDLE)
        finally:
            with self._lock:
                self._in_worker = False
        return result

    # ---------------------------------------------------------------------
    # Workflow thread
    # ---------------------------------------------------------------------

    def set_workflow_kwargs(self, kwargs: dict) -> None:
        """Update the kwargs passed to the workflow function on its
        next invocation. The gate-loop reads ``self._pending_kwargs``
        fresh each iteration, so a Start click that changed Parameters
        between runs (same workspace process, multiple back-to-back
        runs) actually picks up the new values — instead of using the
        kwargs frozen at first-Start time.

        Caller (the cmd handler) sets this before ``self.start()`` so
        the gate-loop sees the new values when it wakes up on the
        token bump.
        """
        self._pending_kwargs = dict(kwargs or {})

    def run_workflow_thread(self, workflow_fn: Callable[..., Any], *, workspace: Any, **extra_kwargs):
        """Run a workflow in its own internal thread, managed by this runtime."""
        if self._workflow_thread and self._workflow_thread.is_alive():
            raise RuntimeError("Workflow thread already running!")

        # Seed pending_kwargs with the kwargs from this initial call so
        # the very first run has them. Subsequent Starts can update via
        # ``set_workflow_kwargs``.
        if not hasattr(self, "_pending_kwargs"):
            self._pending_kwargs: dict = {}
        if extra_kwargs:
            self._pending_kwargs = dict(extra_kwargs)

        def _gate_loop():
            while True:
                try:
                    self.wait_for_start()
                    self.mark_running()
                    # Read kwargs fresh on every iteration so Parameters
                    # changes between runs take effect.
                    current_kwargs = dict(self._pending_kwargs)
                    workflow_fn(workspace=workspace, core=workspace.components["core"], **current_kwargs)
                    self.mark_idle()
                except KillRequested:
                    return
                except ParkRequested:
                    # Park was requested but never picked up by the
                    # framework's cleanup path. ``mark_idle`` resets
                    # the parking flag so the next Start works
                    # cleanly. We DON'T return — keep the gate loop
                    # alive for the next run.
                    self.mark_idle()
                except Exception as ex:
                    self.mark_error(ex)
                    import traceback
                    traceback.print_exc()
                    if self.state != RTState.KILLED:
                        self.mark_idle()

        th = threading.Thread(target=_gate_loop, daemon=True)
        th.start()
        self._workflow_thread = th
        return th

    # ---------------------------------------------------------------------
    # Pause gate + utilities (exits on kill)
    # ---------------------------------------------------------------------

    # ── a halt from beside the run (workspace.bt.watcher) ────────────

    @property
    def may_halt(self) -> bool:
        """The run is moving on: neither paused, over, nor not started."""
        with self._lock:
            return not self._killed and self._status.state in (RTState.RUNNING, RTState.PARKING)

    def halt_robot(self, title: str, text: str, *, img: Optional[bytes] = None, **about: Any) -> bool:
        """Pause the run and halt the robot in the middle of what it does;
        the operator reads ``title`` and ``text`` over the picture. From a
        thread beside the run. ``about``: the ``robot_stopped`` line's own
        keys. -> False when the run was not moving on.

        The pause comes first, so no new command starts; then the robot is
        halted until no command is under way: one that was just being sent
        would begin after the first halt.

        ONE QUESTION, once the robot stands still. A motion was stopped:
        it is recovered on its own line like any stop (workspace.recovery:
        Resume, Clear), and the recovery asks, with this title, text and
        picture. No motion was: it is asked here, Resume just goes on."""
        with self._lock:
            if not self.may_halt:
                return False
            self._halt_asked, self._halt_owned = (title, text, img), False
            self._pause_why = (title, text)
            try:
                self.pause()
            finally:
                self._pause_why = None
        self.episode.robot_stopped("watcher", time.time(), title, **about)
        while True:
            with self._lock:
                self._halts += 1
            self._require_robot().halt()
            with self._cv:
                if not self._cv.wait_for(lambda: not self._under_way or not self.paused, timeout=0.05):
                    continue
                # an alarm at the same moment asks its own question
                if self._halt_owned or not self.paused or self._op.get(NOTICE_KEY):
                    return True
                self._question(title, text + "\nPress Resume.", img=img)
                return True

    @contextmanager
    def one_command(self):
        """Several calls that are ONE robot command: a turn that returns at
        once, and the scanner read while it goes on. The pause holds this
        thread before it, never inside, and halt_robot waits for its end.
        A stop inside raises its RobotFault. An operator's call is not the
        run's: nothing to hold, nothing to wait for."""
        if not self._is_workflow_thread():
            yield
            return
        self._begin(True)
        prev = getattr(self._op_tl, "one_command", False)
        self._op_tl.one_command = True
        fault = None
        try:
            yield
        except RobotFault as ex:
            fault = ex
            raise
        finally:
            self._op_tl.one_command = prev
            self._ended(fault)

    def _begin(self, checkpoint: bool) -> int:
        """A robot command starts on the workflow's side -> the halts so
        far. With ``checkpoint``, never while paused: decided and counted
        in one go, so halt_robot misses none."""
        checkpoint = checkpoint and not getattr(self._op_tl, "one_command", False)
        while True:
            if checkpoint:
                self.checkpoint()
            with self._lock:
                if checkpoint and self._status.state == RTState.PAUSED:
                    continue
                self._under_way += 1
                return self._halts

    def _ended(self, fault: Optional[RobotFault]) -> None:
        """The command is over, with its fault: a halted motion's owner
        asks the operator, halt_robot does not."""
        with self._lock:
            if isinstance(fault, WatcherHalt):
                self._halt_owned = True
            self._under_way -= 1
            self._cv.notify_all()

    def _fault(self, result, name: str, halted: bool) -> Optional[RobotFault]:
        """The fault a robot command ended with, None when it did not. One
        a watcher halted ends on -600 — or on its ordinary reply, when a
        part of it was sent after the halt: stopped all the same."""
        if halted and (result >= 0 or int(result) == -600):
            return WatcherHalt(-600, name, self._halt_asked)
        return robot_fault(result, name) if result < 0 else None

    def _is_workflow_thread(self) -> bool:
        """Whether the calling thread is on the workflow side of the pause gate.

        The pause/kill gate holds the WORKFLOW only. But the workflow is a
        FAMILY of threads — the gate loop plus every ``bt-action-*`` worker
        the BT engine spawns — so membership can't be a thread-identity
        check against one thread. Instead the few operator entry points
        (device-panel actions arriving on server executor threads) mark
        themselves with ``operator_call()``; every unmarked thread — gate
        loop, BT workers, recipe helpers, direct/offline runs — counts as
        workflow and blocks while PAUSED. Pausing exists precisely so the
        operator can intervene, so marked threads pass the gate instead of
        hanging until Resume.
        """
        return not getattr(self._op_tl, "operator", False)

    @contextmanager
    def raising(self):
        """Inside the context a robot command that comes back negative on
        this thread RAISES RobotFault instead of pausing here: the caller
        knows the motion and hands the fault to the action's recovery
        (workspace.recovery)."""
        prev = getattr(self._op_tl, "raising", False)
        self._op_tl.raising = True
        try:
            yield
        finally:
            self._op_tl.raising = prev

    @contextmanager
    def operator_call(self):
        """Context manager marking the current thread as an operator call.

        Inside the context, ``checkpoint()`` passes straight through while
        PAUSED, and a robot alarm inside ``call()`` returns its code to the
        caller (the panel shows it) instead of entering the workflow's
        pause-and-wait dance.
        """
        prev = getattr(self._op_tl, "operator", False)
        self._op_tl.operator = True
        try:
            yield
        finally:
            self._op_tl.operator = prev

    def checkpoint(self) -> None:
        # End is honored only between states (see ORRunner.run), not mid-state,
        # so partially-completed atomic operations (e.g. tool swaps) can finish.
        # Kill and Pause are still observed here — but only for the
        # WORKFLOW side. Operator calls (marked via operator_call()) pass
        # straight through: holding them made every rt.*-touching operator
        # action hang while PAUSED.
        if not self._is_workflow_thread():
            return
        # A terminated leaf's worker (RecipeAction.terminate marks its
        # thread) unwinds here instead of running its loop to the end
        # on a tree that no longer exists.
        me = threading.current_thread()
        if getattr(me, "_bt_cancel", None) == "hard":
            raise ActionCancelled()
        inside = getattr(self._op_tl, "one_command", False)
        with self._lock:
            try:
                while True:
                    if self._killed:
                        raise KillRequested()
                    if inside:                  # held after the command, not in it
                        return
                    # Re-checked on EVERY wake: a worker the engine
                    # cancels while it waits here (Replan) must unwind
                    # now — never return into its next robot command
                    # on Resume.
                    if getattr(me, "_bt_cancel", None) == "hard":
                        raise ActionCancelled()
                    st = self._status.state
                    if st == RTState.PAUSED:
                        self._paused_threads.add(me.ident)
                        self._cv.wait()
                        continue
                    return
            finally:
                self._paused_threads.discard(me.ident)

    def settle(self, reason: str = "work", owner: Optional[str] = None) -> None:
        """Execute the robot's held motion tail, if any, before non-motion
        WORK: a device op (through the recipe's gated component), a
        sleep, a delay. The tail is a deferred exit — the robot still
        stands at its last deposit pose while the model says it has
        left — and work that acts on or measures the world must not run
        there. Motions never come here: the robot-api gate merges or
        flushes a tail itself. Workflow thread only: an operator call
        must not move a paused workflow's robot.

        THE TAIL IS THE ROBOT'S. On a BT worker whose leaf does not use
        the robot (a shake, a rest, a vortex run), the only tail this
        may clear is one hanging at the calling station — ``owner``,
        the recipe class the gate passes — because the robot stands in
        that station's way; every other tail is the robot thread's to
        merge, and stays (core.tail_flush only_owner)."""
        if not self._is_workflow_thread():
            return
        flush = getattr(self.robot_api, "tail_flush", None)
        if not callable(flush):
            return
        leaf = getattr(threading.current_thread(), "_bt_leaf", None)
        uses = getattr(leaf, "uses_robot", None)
        if leaf is not None and callable(uses) and not uses():
            flush(reason=reason, only_owner=owner or "")
            return
        flush(reason=reason)

    def call(self, fn: Callable[..., T], *a: Any, checkpoint: bool = True, **k: Any) -> T:
        ours = self._is_workflow_thread()
        while True:
            halts = self._begin(checkpoint) if ours else self._halts
            name = getattr(fn, "__name__", "robot command")
            fault = None
            try:
                result = fn(*a, **k)
                # Motion commands return int status: >=1 ok, <0 alarm/error
                if isinstance(result, (int, float)) and not isinstance(result, bool):
                    fault = self._fault(result, name, ours and self._halts != halts and name in MOTIONS)
            finally:
                if ours:
                    self._ended(fault)
            if fault is None:
                return result
            # Operator-thread call hit an alarm: surface the failure to the
            # caller (the panel shows it) instead of the workflow's
            # pause-and-wait dance — a non-workflow thread must not spin or
            # block here.
            if not ours:
                return result
            # A recipe's motion (Runtime.raising): the recipe hands the
            # fault to the action's recovery (workspace.recovery).
            # It hit something. (An alarm is told by the controller itself,
            # with its moment: Core._robot_alarm.)
            if isinstance(fault, ErrTrip):
                self.episode.robot_stopped("hit", time.time(), "The robot hit something", cmd=name)
            if getattr(self._op_tl, "raising", False):
                raise fault
            from workspace import recovery
            recovery.command_stopped(self, fault)
            # A direct command (a project's own rt.lmove, an output, a
            # script): it waits here and is sent again — the same rule,
            # the action goes on from the line it stopped on. A target
            # is absolute, so sending it again finishes the move.
            if isinstance(fault, WatcherHalt):
                self.ask_operator(fault.title, f"{fault.text}\nPress Resume: the robot finishes the move.", img=fault.img)
                continue
            self.ask_operator(
                f"Robot command {name} did not finish (code {int(result)})",
                "1. Fix the cause.\n2. Press Disable Alarm (Operator Controls).\n"
                "3. Check that the way to the end of this move is free: it goes there straight from where the robot stands.\n"
                "4. Press Resume: the command is sent again.")

    def _question(self, title: str, text: str, *, clear: bool = False, img: Optional[bytes] = None) -> None:
        """THE pause with a card that Resume (or Clear) answers, whatever
        stopped the run: on the pendant, on the timeline, and the run is
        paused. Does not wait."""
        with self._lock:
            self._clear_offered = bool(clear)
            self._answer = "resume"
        self.notice(title, text, level="warning", clear=clear, img=img)
        self.step(f"{title}: {text}", level="error")
        self.pause()

    def ask_operator(self, title: str, text: str, *, clear: bool = False, img: Optional[bytes] = None) -> str:
        """Pause the run with a question on the pendant (rt.notice) and
        wait for the operator -> ``"resume"``, or ``"clear"`` when Clear
        was offered (``clear=True``) and pressed. Park answers as Resume:
        the step is finished, then the run parks. Kill raises."""
        self._question(title, text, clear=clear, img=img)
        try:
            self.checkpoint()
            return self._answer
        finally:
            self._clear_offered = False

    def ask(self, title: str, text: str, choices: Dict[str, str], *,
            img: Optional[bytes] = None, caption: str = "",
            screen: str = "", info: Optional[dict] = None) -> str:
        """Pause the run with a question that has its own buttons, and
        wait -> the key the operator pressed:

            answer = rt.ask("The tube is not in the decapper",
                            "Straighten it in the gripper, or take it out.",
                            {"retry": "Try again", "remove": "Take the tube out"})

        Only one of its buttons answers it: Resume is refused, and after
        Park the question comes back (the step ends first, then the run
        parks). Kill raises. The robot may move once it is answered, so
        its motors come on, as on Resume. ``img`` / ``caption``: as
        rt.notice. For the workflow only.

        ``screen`` shows the question on the project's own screen instead
        of the small card: launch.yaml ``recover:`` names the file, and
        ``screen`` (a name of the project's) and ``info`` (a dict: the
        item, the slot …, up to 2 kB) are what that file is given. No
        such file: the card."""
        choices = {str(k): str(v) for k, v in choices.items()}
        if not choices:
            raise ValueError("rt.ask: no choices")
        if len(json.dumps(info or {})) > self.ASK_MAX_INFO_BYTES:
            raise ValueError(f"rt.ask: info is over {self.ASK_MAX_INFO_BYTES} bytes")
        if not self._is_workflow_thread():
            raise RuntimeError("rt.ask is a question of the run — not available from a panel")
        self.step(f"{title}: {text}", level="error")
        while True:
            with self._lock:
                self._choices, self._answer = choices, None
            self.notice(title, text, level="warning", img=img, caption=caption, choices=choices,
                        screen=screen, info=info)
            self.pause()
            try:
                self.checkpoint()
                if self._answer in choices:
                    return self._answer
            finally:
                self._choices = {}

    @property
    def choices(self) -> dict:
        """The buttons of the question the run is paused on (ask); empty
        when Resume answers the pause."""
        return dict(self._choices) if self.paused else {}

    def answer(self, key: str) -> None:
        """The operator pressed one of the question's own buttons."""
        with self._lock:
            if key not in self.choices:
                raise ValueError("This question is no longer open." if not self.choices else
                                 f"{key!r} is not an answer to the open question: {', '.join(self.choices)}")
            self._answer = key
            self.resume()

    @property
    def clear_offered(self) -> bool:
        """True while the run is paused on a question Clear answers."""
        return bool(self._clear_offered) and self.paused

    def clear(self) -> None:
        """The operator pressed Clear: take the robot out of the station.
        Only while it is offered (``clear_offered``) — else ValueError."""
        with self._lock:
            if not self.clear_offered:
                raise ValueError("Clear is not available: the robot is not stopped inside a station.")
            self._answer = "clear"
            self.resume()

    def sleep(self, seconds: float = 0.0, *, checkpoint: bool = True, step: float = 0.05, val: Optional[float] = None) -> None:
        if val is not None:
            seconds = float(val)
        if seconds <= 0:
            return
        if not checkpoint:
            simclock.sleep(seconds)
            return
        # A dwell is work: waiting AT a pose means the robot must be at
        # the pose the model says — a held exit executes first.
        self.settle("sleep")
        # on the sim clock: the speed control scales a dwell (always 1x
        # on real hardware)
        end = simclock.now() + seconds
        while True:
            self.checkpoint()
            now = simclock.now()
            if now >= end:
                return
            self._sleep(min(step, end - now) / simclock.rate())

    def delay(self, seconds: float = 0.0, **k: Any) -> None:
        if "val" in k and not seconds:
            seconds = float(k["val"])
        self.sleep(float(seconds), checkpoint=True)

    # ---------------------------------------------------------------------
    # Dynamic forwarding to robot_api (scalable)
    # ---------------------------------------------------------------------

    def _require_robot(self) -> Any:
        rb = self.robot_api
        if rb is None:
            raise RuntimeError("Runtime.robot_api is None.")
        if hasattr(rb, "robot_api"):
            inner = getattr(rb, "robot_api")
            if inner is not None:
                rb = inner
        return rb

    def __getattr__(self, name: str):
        rb = self._require_robot()
        attr = getattr(rb, name)
        if callable(attr):
            def _wrapped(*a, **k):
                return self.call(attr, *a, **k)
            _wrapped.__name__ = name
            return _wrapped
        return attr

    def cmove(self, **kwargs):
        """Forward cmove — dorna2.cmove and SimulationAPI.cmove share
        one signature (``joint=[mid, end]`` / ``pose=[mid, end]``,
        ``rel``, ``tool_pose``, ``space``, ``dim``, ``turn``, vaj), so
        this only guarantees ``space`` is on the wire: the platform's
        circle is CARTESIAN (space=1 — on the TCP's x, y, z, the way
        lmove draws a line, wrist and rail interpolating along the arc)
        unless a caller says ``space=0`` for a joint-space circle. It
        is sent explicitly so sim and real draw the same circle for
        the same call whatever the firmware's own default.
        """
        kwargs.setdefault("space", 1)
        rb = self._require_robot()
        return self.call(rb.cmove, **kwargs)

    def smove(self, points, **kwargs):
        """Forward smove with strictly duplicate-free waypoints.

        Consecutive identical waypoints form a zero-length spline
        segment; the controller firmware alarms on it (code -110).
        SimulationAPI.smove already drops them — this enforces the
        same contract on the real robot. Zero-length hops in a fused
        approach (e.g. a gap point that IK-solves onto the previous
        segment's endpoint) are the known producer.
        """
        pts = [list(p) for p in points]
        pts = [p for i, p in enumerate(pts)
               if i == 0 or any(abs(a - b) > 1e-9 for a, b in zip(p, pts[i - 1]))]
        rb = self._require_robot()
        return self.call(rb.smove, pts, **kwargs)