# workspace/recordings.py
"""A camera's live video, kept as a file from a start to a stop.

    cam.record_start("Filling")        # a continuous camera (Inspection)
    cam.record_stop("Filling")
    with cam.recording("Filling"): ...

``Runtime.recordings`` holds them, one thread each: it reads the camera's
video from its vision server (``/live/<serial>.flv``, the pictures the
Watch section shows: H.264, as the camera made it, nothing is encoded
again and nothing is drawn on it) and writes it down.

WHERE. Started in a run: ``log/<run>/photos/recording_…mp4``, and it ends
with that run at the latest. Started outside one: ``log/recordings/``, and
it goes on until it is stopped or the project closes. How long they stay
is launch.yaml's ``log_keep``.

NOTHING HERE WAITS, AND NOTHING HERE FAILS A RUN: what goes wrong while
recording is a warning step, and the file holds what came until then. A
file plays wherever it is cut (fragmented MP4: a Kill, the power), and is
an ordinary MP4 once stopped. It has no end of its own, so a disk with
less than ``DISK_LEFT_GB`` left ends it.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from typing import List, Optional

from workspace.project_dirs import RECORDINGS_DIR, hand_back

KEPT = 200              # in the list, the newest; the files are in Files -> Log
SILENT_S = 5.0          # no picture for this long: the camera is gone
DISK_LEFT_GB = 1.0      # the platform's own: a full disk stops everything
DISK_EVERY_S = 10.0


class _Recording(threading.Thread):
    def __init__(self, owner: "Recordings", camera: str, title: str, url: str, path: str, run: Optional[str]):
        super().__init__(daemon=True, name=f"recording-{camera}")
        self.owner, self.url, self.path, self.run_dir = owner, url, path, run
        self.end = threading.Event()
        self.entry = {"t": round(time.time(), 3), "camera": camera, "title": title, "state": "recording",
                      "seconds": 0, "mb": 0, "file": os.path.relpath(path, owner.root()), "why": ""}

    def run(self) -> None:
        try:
            why = self._write()
        except OSError as ex:                           # FFmpeg's are too
            why = f"{'the camera has no video now' if not self.entry['seconds'] else 'the video ended'} ({ex.strerror})"
        except Exception as ex:
            why = f"{type(ex).__name__}: {ex}"
        whole = os.path.isfile(self.path) and os.path.getsize(self.path) > 0
        if whole:
            hand_back(self.path)
        self.owner._ended(self, why, whole)

    def _write(self) -> str:
        """Until ``end`` -> "", or why it ended before."""
        import av
        looked = 0.0
        # analyzeduration: by itself FFmpeg studies a stream for 5 s first
        with av.open(self.url, format="flv", timeout=SILENT_S, options={"analyzeduration": "200000"}) as video, \
             av.open(self.path, "w", format="mp4", options={"movflags": "hybrid_fragmented+frag_keyframe",
                                                             "flush_packets": "1"}) as out:
            source = video.streams.video[0]
            out.metadata.update(title=self.entry["title"], artist=self.entry["camera"])     # Recordings._earlier
            stream = out.add_stream_from_template(source)
            for packet in video.demux(source):
                if self.end.is_set():
                    return ""
                if packet.dts is None:                  # the last, empty one
                    continue
                self.entry["seconds"] = round(float(packet.pts * packet.time_base), 1)
                packet.stream = stream
                out.mux(packet)
                if time.monotonic() - looked > DISK_EVERY_S:
                    looked = time.monotonic()
                    if shutil.disk_usage(self.path).free < DISK_LEFT_GB * 1e9:
                        return f"the disk is full: less than {DISK_LEFT_GB:g} GB is left"
        return "" if self.end.is_set() else "the camera's video ended"


class Recordings:
    """``rt.recordings``."""

    def __init__(self, rt):
        self._rt = rt
        self._lock = threading.Lock()
        self._going: List[_Recording] = []
        self._list: List[dict] = []         # oldest first
        self._read = False                  # those of earlier launches are in it
        self._n = 0                         # new on every change (rt.op ``recordings_n``)

    @staticmethod
    def root() -> Optional[str]:
        return os.environ.get("WORKSPACE_LOG_DIR")

    def start(self, camera: str, title: str, url: str) -> None:
        """Record ``url`` as ``camera``'s ``title``. One of that name that
        is going on just goes on."""
        root, run = self.root(), self._rt.run_log_dir
        if not root:
            raise RuntimeError("Nothing is recorded: the project was not launched from its page, so it has no log folder.")
        with self._lock:
            if any(r.entry["camera"] == camera and r.entry["title"] == title for r in self._going):
                return
            now = time.time()
            clock = time.strftime("%H-%M-%S" if run else "%Y-%m-%d_%H-%M-%S", time.localtime(now))
            folder = os.path.join(run, "photos") if run else os.path.join(root, RECORDINGS_DIR)
            if not os.path.isdir(folder):
                os.makedirs(folder, exist_ok=True)
                hand_back(folder)
            path = os.path.join(folder, f"recording_{clock}.{int(now % 1 * 1000):03d}_{camera}.mp4")
            rec = _Recording(self, camera, title, url, path, run)
            self._going.append(rec)
            self._list = (self._list + [rec.entry])[-KEPT:]
        self._rt.episode.line("recording", camera=camera, title=title, file=rec.entry["file"])
        rec.start()
        self.changed()

    def stop(self, camera: str, title: str) -> None:
        """End it; nothing when it is not going on."""
        for r in self._which(lambda r: r.entry["camera"] == camera and r.entry["title"] == title):
            r.end.set()

    def run_ended(self) -> None:
        """What was started in the run ends with it."""
        for r in self._which(lambda r: r.run_dir):
            r.end.set()

    def going(self, camera: str, title: str) -> bool:
        return bool(self._which(lambda r: r.entry["camera"] == camera and r.entry["title"] == title and not r.end.is_set()))

    def list(self) -> dict:
        """``GET /recordings``: this launch's, and those made outside a run
        before it, oldest first. ``file``: its path under ``/log/``;
        ``state``: recording, saved or failed."""
        with self._lock:
            if not self._read:
                self._read = True
                have = {e["file"] for e in self._list}
                self._list = ([e for e in self._earlier() if e["file"] not in have] + self._list)[-KEPT:]
            return {"n": self._n, "recordings": [dict(e) for e in self._list]}

    def _earlier(self) -> List[dict]:
        """What ``log/recordings/`` holds: each file says what it is."""
        import av
        folder, out = os.path.join(self.root() or "", RECORDINGS_DIR), []
        for name in sorted(os.listdir(folder)) if self.root() and os.path.isdir(folder) else []:
            path = os.path.join(folder, name)
            try:
                with av.open(path) as c:
                    m, seconds = c.metadata, round(float(c.duration or 0) / 1e6, 1)
                t = time.mktime(time.strptime(name[10:29], "%Y-%m-%d_%H-%M-%S"))
            except (OSError, ValueError):
                continue                                # cut before its first picture, or not one of ours
            out.append({"t": t, "camera": m.get("artist") or name[34:-4], "title": m.get("title") or "Recording",
                        "state": "saved", "seconds": seconds, "mb": round(os.path.getsize(path) / 1e6, 1),
                        "file": f"{RECORDINGS_DIR}/{name}", "why": ""})
        return out

    def changed(self) -> None:
        with self._lock:
            self._n += 1
            n = self._n
        self._rt._op_write({"recordings_n": n})        # the page then asks for them

    def _which(self, is_it) -> List[_Recording]:
        with self._lock:
            return [r for r in self._going if is_it(r)]

    def _ended(self, rec: _Recording, why: str, whole: bool) -> None:
        with self._lock:
            self._going.remove(rec)
            rec.entry.update(state="saved" if whole else "failed", why=why,
                             mb=round(os.path.getsize(rec.path) / 1e6, 1) if whole else 0)
        if why:
            self._rt.step(f"{rec.entry['title']} ({rec.entry['camera']}): the recording ended. {why}", level="warning")
        self.changed()
