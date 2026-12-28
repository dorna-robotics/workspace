# workspace/episode.py
"""What a run did, kept so it can be looked at — and worked out — later
(data-collection-guide): in the run's folder ``log/<run>/``

    episode.jsonl     every action, stop, pause, fact and photo, one line each
    photos/           the photos and videos those lines name
    scene.yaml        the scene the run was built from, one file
    calibrate.json    the station's calibration, as it was

NOTHING HERE WAITS, AND NOTHING HERE FAILS A RUN. The run only says what
happened (``action_started`` … put a line in a queue); one thread writes
the lines, one thread per camera fetches its photos from the vision
server, which has them in memory already. What could not be saved is a
line in the console.

Photos come from the cameras the scene makes continuous
(``camera_cfg.acquisition: "continuous"``, vision-guide). Run folders
exist only under the orchestrator (``Runtime.run_log_dir``): without one
nothing is written.

    before_action    the last photo before the action started
    after_action     the first one AFTER_S after it ended
    alarm            the robot stopped (an alarm, it hit something, or
                     a watcher halted it): the last ``history_s``
                     seconds as a video, and the last photo in full

The stops of the run are also kept in memory, for the pendant's Watch
section (``Episode.stops``).
"""
from __future__ import annotations

import copy
import json
import os
import queue
import threading
import time
from typing import Any, Callable, Iterable, List, Optional

import yaml

from workspace.journal import RUN_EPISODE_BYTES, Journal
from workspace.project_dirs import hand_back, workspace_project_dir

FORMAT = 1              # of episode.jsonl; a reader checks it
AFTER_S = 0.5           # an action's "after" photo: this long after its end
PHOTO_QUALITY = 90
# A photo asked for this long after the camera's memory passed it by is
# not asked for at all: a camera that is down must not hold up the next.
LATE_S = 2.0


def _say(text: str) -> None:
    print(f"[episode] {text}", flush=True)


def fact_text(f: Iterable[Any]) -> str:
    name, *args = f
    return f"{name}({', '.join(str(a) for a in args)})"


class _Run:
    """One run's folder."""

    def __init__(self, folder: str):
        self.dir = folder
        self.photos = os.path.join(folder, "photos")
        self.lines = Journal(os.path.join(folder, "episode.jsonl"), RUN_EPISODE_BYTES)
        self.action_no = 0          # the last action started
        self.cameras: list = []     # _Camera, one per continuous camera

    def save(self, name: str, data: bytes) -> str:
        """Write ``photos/<name>`` — whole or not at all -> its path in
        the run folder."""
        if not os.path.isdir(self.photos):
            os.makedirs(self.photos, exist_ok=True)
            hand_back(self.photos)
        path = os.path.join(self.photos, name)
        with open(path + ".part", "wb") as f:
            f.write(data)
        os.replace(path + ".part", path)
        hand_back(path)
        return f"photos/{name}"


class _Camera:
    """One continuous camera: its photos, fetched and saved in the order
    they were taken, on a thread of its own."""

    def __init__(self, episode: "Episode", name: str, vision):
        self.episode, self.name, self.vision = episode, name, vision
        self.jobs: "queue.Queue" = queue.Queue()
        threading.Thread(target=self._work, daemon=True, name=f"episode-{name}").start()

    def _work(self) -> None:
        while True:
            run, kind, no, t = self.jobs.get()
            wait = t - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                self._photo(run, kind, no, t)
            except Exception as ex:
                _say(f"{self.name}: no {kind} photo of action {no} — {type(ex).__name__}: {ex}")

    def _photo(self, run: _Run, kind: str, no: int, t: float) -> None:
        late = time.time() - t
        if late > self.vision.history_s + LATE_S:
            raise RuntimeError(f"asked {late:.1f} s late")
        jpeg, meta = self.vision.photo(quality=PHOTO_QUALITY,
                                       **({"before": t} if kind == "before_action" else {"after": t}))
        file = run.save(f"{no:04d}_{kind}_{self.name}.jpg", jpeg)
        self.episode._write(run, "photo", no, meta.pop("t"), photo_kind=kind, file=file, camera=self.name, **meta)

    def alarm(self, run: _Run, no: int, t: float, saved: Callable[..., None]) -> None:
        """The video and the full photo of a stop at ``t`` — on a thread
        of its own, at once: what it needs is about to leave the camera's
        memory. ``saved(photo=, video=)`` or ``saved(error=)`` when done."""
        def work():
            try:
                mp4, jpeg, meta = self.vision.clip(t - self.vision.history_s, t)
                name = f"alarm_{time.strftime('%H-%M-%S', time.localtime(t))}.{int(t % 1 * 1000):03d}_{self.name}"
                photo, frames = meta.pop("photo"), meta.pop("frames")
                still = run.save(name + ".jpg", jpeg)
                self.episode._write(run, "photo", no, photo.pop("t"), photo_kind="alarm", file=still,
                                    camera=self.name, size=meta["size"], scale=1, **photo)
                video = run.save(name + ".mp4", mp4)
                self.episode._write(run, "video", no, frames[0]["t"], photo_kind="alarm", file=video,
                                    camera=self.name, frames=frames, **meta)
                saved(photo=still, video=video, size=meta["size"])
            except Exception as ex:
                saved(error=str(ex))
                _say(f"{self.name}: no video of the stop — {type(ex).__name__}: {ex}")
        threading.Thread(target=work, daemon=True, name=f"episode-alarm-{self.name}").start()


class Episode:
    """The run's record. One per Runtime (``rt.episode``)."""

    def __init__(self, rt):
        self._rt = rt
        self._run: Optional[_Run] = None
        self._q: "queue.Queue" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._cameras: dict = {}        # component name -> _Camera
        self._stops: List[dict] = []    # this run's, until the next one starts
        self._stops_n = 0               # new on every change (rt.op ``robot_stops``)
        self._action = ""               # the last action started

    # ── what the platform tells it ───────────────────────────────────
    # From any thread, the runtime's lock held or not: a queue, no work.

    def run_started(self, folder: Optional[str]) -> None:
        """A run began; ``folder`` is its log folder, None without one."""
        self._action = ""
        self._stops_changed(self._stops.clear)
        self._run = _Run(folder) if folder else None
        if self._run is None:
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, daemon=True, name="episode")
            self._thread.start()
        run = self._run
        run.cameras = self._continuous()
        self._q.put(lambda: self._write_start(run, time.time()))

    def run_ended(self, state: str) -> None:
        """The run is over. Photos still on their way are saved in its
        folder; nothing new starts."""
        run, self._run = self._run, None
        if run is not None:
            self._write(run, "run_ended", run.action_no, time.time(), result=state)

    def action_started(self, action: str, args: dict) -> int:
        """-> the action's number in this run (1, 2, 3 …; every attempt
        its own), for action_ended and facts; 0 without a run folder."""
        run, t = self._run, time.time()
        self._action = action
        if run is None:
            return 0
        with self._lock:
            run.action_no += 1
            no = run.action_no
        for cam in run.cameras:
            cam.jobs.put((run, "before_action", no, t))
        self._write(run, "action_started", no, t, action=action, args=args, **self._robot(t))
        return no

    def action_ended(self, no: int, action: str, **outcome) -> None:
        run, t = self._run, time.time()
        if run is None or not no:
            return
        for cam in run.cameras:
            cam.jobs.put((run, "after_action", no, t + AFTER_S))
        self._write(run, "action_ended", no, t, action=action, **outcome, **self._robot(t))

    def facts(self, no: int, before: Iterable, after: Iterable, by: str) -> None:
        """What the run holds true changed: ``by`` whom."""
        run = self._run
        if run is None:
            return
        before, after = set(before), set(after)
        if before != after:
            self._write(run, "facts", no, time.time(), by=by, **{
                "+": sorted(fact_text(f) for f in after - before),
                "-": sorted(fact_text(f) for f in before - after)})

    def robot_stopped(self, stop: str, t: float, title: str, **about) -> None:
        """``stop``: "alarm" (the controller's), "hit" (an err halt) or
        "watcher" (workspace.bt.watcher); ``title``: what the operator
        reads."""
        run = self._run
        # the watcher's own camera first: its video is the one shown
        names = sorted((cam.name for cam in run.cameras), key=lambda n: n != about.get("camera")) if run else []
        cams = {n: {"name": n} for n in names}
        entry = {"t": round(t, 3), "stop": stop, "title": title, "action": self._action,
                 "folder": os.path.basename(run.dir) if run else None, "cameras": list(cams.values()),
                 "resumed_at": None, "answer": None}
        self._stops_changed(lambda: self._stops.append(entry))
        if run is None:
            return
        for cam in run.cameras:
            cam.alarm(run, run.action_no, t,
                      lambda mine=cams[cam.name], **files: self._stops_changed(lambda: mine.update(files)))
        self._write(run, "robot_stopped", run.action_no, t, stop=stop, title=title, **about, **self._robot(t))

    def resumed(self, to: str, answer: Optional[str], button: str) -> None:
        """The operator ended a pause with ``button``; ``answer``: its key
        when a question was asked."""
        def over():
            for s in self._stops:
                if s["resumed_at"] is None:
                    s.update(resumed_at=round(time.time(), 3), answer=button)
        if any(s["resumed_at"] is None for s in self._stops):
            self._stops_changed(over)
        self.event("resumed", to=to, answer=answer)

    def stops(self) -> dict:
        """This run's stops, oldest first (``GET /stops``). A camera has
        its ``photo`` and ``video`` (paths in ``log/<folder>/``) or
        ``error`` once they are saved."""
        with self._lock:
            return {"n": self._stops_n, "stops": copy.deepcopy(self._stops)}

    def event(self, what: str, **keys) -> None:
        """Any other line: ``paused``, ``watcher``."""
        run = self._run
        if run is not None:
            self._write(run, what, run.action_no, time.time(), **keys)

    # ── the pieces ───────────────────────────────────────────────────

    def _stops_changed(self, change: Callable[[], Any]) -> None:
        with self._lock:
            change()
            self._stops_n += 1
            n = self._stops_n
        self._rt._op_write({"robot_stops": n})      # the page then asks for them

    def _robot(self, t: float) -> dict:
        try:
            core = self._rt.robot_api
            tool = core.current_tool()
            return {"joints": core.joint_at(t), "tool": tool.name if tool is not None else None}
        except Exception:
            return {"joints": None, "tool": None}

    def _workspace(self):
        return self._rt.robot_api.workspace

    def _continuous(self) -> list:
        found = []
        for name, comp in list(self._workspace().components.items()):
            vision = getattr(comp, "vision", None)
            if getattr(vision, "continuous", False):
                if name not in self._cameras:
                    self._cameras[name] = _Camera(self, name, vision)
                found.append(self._cameras[name])
        return found

    def _write(self, run: _Run, what: str, no: int, t: float, **keys) -> None:
        self._q.put(lambda: self._line(run, what, no, t, keys))

    def _line(self, run: _Run, what: str, no: int, t: float, keys: dict) -> None:
        # The photo's own joints: where the REAL robot was as it was
        # taken (null when its link was down). Looked up here, not on the
        # run's thread.
        dorna = self._rt.robot_api.dorna
        if what == "photo":
            keys["joints"] = _round(dorna.joint_at(t))
        for frame in keys.get("frames", ()):
            frame["joints"] = _round(dorna.joint_at(frame["t"]))
        if what not in ("photo", "video") and keys.get("joints") is not None:
            keys["joints"] = _round(keys["joints"])
        run.lines.write(json.dumps({"t": round(t, 3), "action_no": no, "what": what, **keys},
                                   separators=(",", ":"), default=str))

    def _work(self) -> None:
        while True:
            job = self._q.get()
            try:
                job()
            except Exception as ex:
                _say(f"a line was not written — {type(ex).__name__}: {ex}")

    def _write_start(self, run: _Run, t: float) -> None:
        """The run's first line, and copies of what it was built from: a
        photo is worked out against the scene and calibration of ITS day."""
        ws = self._workspace()
        os.makedirs(run.dir, exist_ok=True)
        hand_back(run.dir)
        with open(os.path.join(run.dir, "scene.yaml"), "w") as f:
            yaml.dump(ws.scene_cfg, f, Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), sort_keys=False)
            hand_back(f.name)
        core = self._rt.robot_api
        core_dir = core._core_dir()
        if core_dir is not None and (core_dir / "calibrate.json").is_file():
            path = os.path.join(run.dir, "calibrate.json")
            with open(path, "wb") as f:
                f.write((core_dir / "calibrate.json").read_bytes())
            hand_back(path)
        project = workspace_project_dir(ws)
        cameras = []
        for cam in run.cameras:
            try:
                about = cam.vision.about()
            except Exception as ex:
                about = {"error": f"{type(ex).__name__}: {ex}"}
            cameras.append({"name": cam.name, "serial_number": cam.vision.serial_number,
                            "lens_pose": ws.components[cam.name].lens_pose(), **about})
        self._line(run, "run_started", 0, t, {
            "format": FORMAT, "project": project.name if project else None, "commit": _commit(project),
            "scene_hash": ws.scene_fingerprint, "simulation": bool(core._simulation_mode), "cameras": cameras})


def _round(joints) -> Optional[list]:
    return None if joints is None else [round(float(v), 3) for v in joints]


def _commit(project) -> Optional[str]:
    """The project's commit ("+changes" when files differ from it); None
    when it is not a git repository."""
    import subprocess
    if project is None:
        return None
    def git(*args):
        return subprocess.run(["git", "-c", f"safe.directory={project}", "-C", str(project), *args],
                              capture_output=True, text=True, timeout=10)
    try:
        head = git("rev-parse", "HEAD")
        if head.returncode:
            return None
        return head.stdout.strip() + ("+changes" if git("status", "--porcelain", "-uno").stdout.strip() else "")
    except Exception:
        return None
