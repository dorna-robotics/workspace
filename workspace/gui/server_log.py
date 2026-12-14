"""The GUI server's own console, kept: ``~/.workspace/log/server.log``.

Every line the server prints — stdout and stderr: the start-up lines, a
handler's traceback — goes to the terminal as before AND to this file,
timestamped like a project's ``log/workspace.log`` and capped by the same
rule (``MAX_LOG_BYTES``; past it, the older half is cut). A system that
starts the server at boot has no terminal to read: its lines are here.

Machine-local, so under ``gui.data_home`` and not in the install folder.

What Python writes through ``sys.stdout`` / ``sys.stderr`` is kept. A line
written straight to file descriptor 1 or 2 (a child process that inherits
them, a crash in C code) is not.
"""
from __future__ import annotations

import os
import sys
import threading

from gui.data_home import data_path
from gui.orchestrator.workspace_info import MAX_LOG_BYTES, _now_str, _truncate_log_if_needed


class _File:
    """The log file: one writer, capped at open and as it grows."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        _truncate_log_if_needed(path, MAX_LOG_BYTES)
        self._f = open(path, "ab", buffering=0)
        self._size = os.path.getsize(path)

    def write(self, text: str) -> None:
        """Append ``text``. A file that cannot be written (a full card) never
        stops the server's printing: the terminal already has the line."""
        data = text.encode("utf-8", errors="replace")
        with self._lock:
            try:
                self._f.write(data)
                self._size += len(data)
                if 0 < MAX_LOG_BYTES < self._size:
                    # Cut in place: the append handle carries on at the new end.
                    _truncate_log_if_needed(self.path, MAX_LOG_BYTES)
                    self._size = os.path.getsize(self.path)
            except OSError:
                pass


class _Tee:
    """``sys.stdout`` / ``sys.stderr`` with a copy of each line in the file,
    its time in front. Everything else is the stream's own."""

    def __init__(self, stream, file: _File):
        self._stream = stream
        self._file = file
        self._line_start = True

    def write(self, text):
        n = self._stream.write(text)
        if isinstance(text, str) and text:
            out = []
            for piece in text.splitlines(keepends=True):
                if self._line_start:
                    out.append(f"[{_now_str()}] ")
                out.append(piece)
                self._line_start = piece.endswith("\n")
            self._file.write("".join(out))
        return n

    def __getattr__(self, name):
        return getattr(self._stream, name)


def start() -> str:
    """Keep this process's console in ``~/.workspace/log/server.log`` from
    here on; returns the file's path. Called once, by gui/server.py, before
    the imports that print."""
    path = data_path("log", "server.log")
    file = _File(path)
    from workspace.project_dirs import hand_back
    hand_back(path)
    file.write(f"[{_now_str()}] --- SERVER START pid={os.getpid()} ---\n")
    sys.stdout = _Tee(sys.stdout, file)
    sys.stderr = _Tee(sys.stderr, file)
    return path
