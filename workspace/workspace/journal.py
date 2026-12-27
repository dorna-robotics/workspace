"""Journal — an append-only JSONL file that can never outgrow its cap.

Every platform journal (core/robot_log.jsonl, core/robot_errors.jsonl,
core/fusion_log.jsonl, a run's log/<stamp>/robot.jsonl and episode.jsonl) is
one of these,
so they all follow ONE rule:

    when the next line would take the file past ``max_bytes``, the file
    moves to ``<name>.old`` (replacing the previous .old) and a fresh
    file starts.

The size is checked on EVERY write against a byte count kept in memory
(no stat per line), so a process that stays up for weeks holds at most
``2 * max_bytes`` on disk per journal: the newest lines always survive,
the oldest go first.

The file is opened once (line-buffered: each line is on disk when
``write`` returns) and created through ``hand_back`` so the operator, not
root, owns it. Thread-safe. Never raises: a journal that cannot be
written says so once in the console and stays quiet after that — logging
must never break a motion.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any


class Journal:
    """Use ``Journal.at(path, max_bytes)``: one instance per file per
    process, so two writers of the same file (two robots in one project
    share its core folder) rotate it together instead of against each
    other."""

    _by_path: dict = {}
    _by_path_lock = threading.Lock()

    @classmethod
    def at(cls, path, max_bytes: int) -> "Journal":
        key = os.path.abspath(str(path))
        with cls._by_path_lock:
            j = cls._by_path.get(key)
            if j is None:
                j = cls._by_path[key] = cls(key, max_bytes)
            return j

    def __init__(self, path: str, max_bytes: int):
        self.path = str(path)
        self.max_bytes = int(max_bytes)
        self._lock = threading.Lock()
        self._f = None
        self._size = 0
        self._failed = False

    def write(self, rec: Any) -> None:
        """Append one row: a dict (JSON-encoded, compact) or a ready
        line. Never raises."""
        try:
            line = rec if isinstance(rec, str) else json.dumps(rec, separators=(",", ":"))
        except Exception:
            return
        if not line.endswith("\n"):
            line += "\n"
        data = line.encode("utf-8", errors="replace")
        with self._lock:
            if self._failed:
                return
            try:
                if self._f is None:
                    self._open()
                if self._size and self._size + len(data) > self.max_bytes:
                    self._rotate()
                self._f.write(data)
                self._size += len(data)
            except Exception as ex:
                self._failed = True
                self._close()
                print(f"[journal] cannot write {self.path}: {ex} — "
                      f"this journal is off until the next launch", flush=True)

    def close(self) -> None:
        with self._lock:
            self._close()

    # ── internal (lock held) ────────────────────────────────────────────

    def _open(self) -> None:
        from workspace.project_dirs import hand_back
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        new = not os.path.exists(self.path)
        self._f = open(self.path, "ab", buffering=0)
        self._size = self._f.tell()
        if new:
            hand_back(self.path)

    def _rotate(self) -> None:
        self._close()
        os.replace(self.path, self.path + ".old")
        self._open()

    def _close(self) -> None:
        f, self._f = self._f, None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass


# Caps, in one place. 2× each is the most a journal holds on disk.
ROBOT_LOG_BYTES = 4 * 1024 * 1024        # core/robot_log.jsonl — every wire command
ROBOT_ERRORS_BYTES = 1 * 1024 * 1024     # core/robot_errors.jsonl — errors only: months of them
FUSION_LOG_BYTES = 2 * 1024 * 1024       # core/fusion_log.jsonl
RUN_ROBOT_BYTES = 16 * 1024 * 1024       # log/<stamp>/robot.jsonl — one run's wire record
RUN_EPISODE_BYTES = 16 * 1024 * 1024     # log/<stamp>/episode.jsonl — thousands of actions
