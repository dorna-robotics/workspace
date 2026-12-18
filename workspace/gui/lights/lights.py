"""The camera frame's lights: the white work light and the RGB status bar.

One controller per system, in the GUI server (it is always up, a
project or not). It follows the local projects' run state through the
orchestrator's status broadcast (``follow``) and shows it on the RGB
strip:

    green           nothing running — the system is ready
    blue bar        a run in progress: the sections fill with the run's progress
    yellow          paused, parking, parked, or stopped by a person
    red, flashing   needs a person: an error, a run whose runtime died,
                    a device the run depends on is down
    solid blue      the run finished; until the next run or the project closes

The operator switches (``set``): the white light, the status (RGB)
lights, and both at once. The controller's one power switch feeds both
loads (wled.py), so the white light off takes the status lights with it,
and the status lights on bring the white light on; ``status`` is kept as
the operator left it, so the white light back on brings it back.

Settings (~/.workspace/lights.json): the controller's address, whether
each light is on when the system starts, the RGB brightness. Nothing is
sent while no address is set.
"""
from __future__ import annotations

import json
import os
import threading
import time

from gui.data_home import data_path
from gui.lights.wled import Wled

PATH = data_path("lights.json")
DEFAULTS = {"host": "", "white_default": True, "status_default": True, "brightness": 200}

GREEN = [0, 255, 0]
BLUE = [0, 40, 255]
BLUE_DIM = [0, 4, 26]          # the empty part of the progress bar
YELLOW = [255, 150, 0]
RED = [255, 0, 0]
OFF = [0, 0, 0]

RESEND_S = 60                  # the same look again now and then: a rebooted controller, its own app
RETRY_S = 10                   # an unreachable controller: try again after

# Which look wins when several projects are launched.
_RANK = {"alert": 4, "paused": 3, "running": 2, "done": 1, "idle": 0}
LOOK_TEXT = {"idle": "Ready (green)", "running": "Running (blue progress bar)", "paused": "Paused or parked (yellow)",
             "alert": "Needs a person (flashing red)", "done": "Run finished (solid blue)"}


def _load() -> dict:
    try:
        with open(PATH) as f:
            d = json.load(f)
        return {**DEFAULTS, **{k: v for k, v in d.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def _save(d: dict) -> None:
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, PATH)


class _Run:
    """What one project's statuses have shown so far — the lights need
    the transitions (parked vs finished, an error that is new) that a
    single status does not carry."""

    def __init__(self):
        self.prev = ""
        self.err = None            # the last error already seen
        self.alert = False         # an error since the run last moved
        self.ended = None          # "done" | "parked" | "stopped" | None
        self.stop_asked = False    # Stop pressed: the runtime going away is no crash


class Lights:
    def __init__(self):
        self.cfg = _load()
        self.white = bool(self.cfg["white_default"])
        self.status = bool(self.cfg["status_default"])     # the operator's status switch
        self.look = "idle"
        self.progress = -1
        self.runs: dict[str, _Run] = {}
        self.reachable = None      # None: not tried yet
        self.error = ""
        self._dev = Wled(self.cfg["host"]) if self.cfg["host"] else None
        self._cv = threading.Condition()
        self._dirty = True
        self._sent = None
        self._sent_at = 0.0
        threading.Thread(target=self._loop, name="lights", daemon=True).start()

    # ── operator / AI ──────────────────────────────────────────────
    def snapshot(self) -> dict:
        return {"configured": bool(self.cfg["host"]), "host": self.cfg["host"],
                "white": self.white, "status": self.white and self.status,
                "white_default": self.cfg["white_default"], "status_default": self.cfg["status_default"],
                "brightness": self.cfg["brightness"],
                "look": self.look, "look_text": LOOK_TEXT[self.look], "progress": self.progress,
                "reachable": self.reachable, "error": self.error}

    def set(self, white=None, status=None, all=None, white_default=None, status_default=None,
            brightness=None, host=None) -> dict:
        with self._cv:
            if all is not None:
                self.white = bool(all)
                if all:
                    self.status = True
            if white is not None:
                self.white = bool(white)
            if status is not None:
                self.status = bool(status)
                if status:
                    self.white = True          # one power switch: the strip needs it on
            save = False
            if white_default is not None:
                self.cfg["white_default"] = bool(white_default)
                save = True
            if status_default is not None:
                self.cfg["status_default"] = bool(status_default)
                save = True
            if brightness is not None:
                self.cfg["brightness"] = max(1, min(255, int(brightness)))
                save = True
            if host is not None:
                self.cfg["host"] = str(host).strip()
                self._dev = Wled(self.cfg["host"]) if self.cfg["host"] else None
                self.reachable, self.error = None, ""
                save = True
            if save:
                _save(self.cfg)
            self._dirty = True
            self._cv.notify()
        return self.snapshot()

    def stop_asked(self, name: str) -> None:
        """The orchestrator's Stop: the runtime leaving is the operator's doing."""
        self.runs.setdefault(name, _Run()).stop_asked = True

    # ── the run state ──────────────────────────────────────────────
    def follow(self, statuses: dict) -> None:
        """Every status broadcast (gui/orchestrator/websockets.py): each
        local project's status → one look for the whole system."""
        best, prog = "idle", -1
        for name, st in statuses.items():
            look, p = self._one(name, st or {})
            if _RANK[look] > _RANK[best]:
                best, prog = look, p
        for gone in set(self.runs) - set(statuses):
            self.runs.pop(gone, None)
        with self._cv:
            if (best, prog) != (self.look, self.progress):
                self.look, self.progress = best, prog
                self._dirty = True
                self._cv.notify()

    def _one(self, name, st):
        state = str(st.get("state") or "").upper()
        if state.startswith("REMOTE"):
            return "idle", -1                  # another system's run has its own lights
        r = self.runs.setdefault(name, _Run())
        prev, r.prev = r.prev, state
        err = st.get("last_error") or None
        if state == "LAUNCHED_NOT_READY":
            r.prev = prev                      # booting, or a status that did not come: no change
            state = prev
        if prev == "NOT_LAUNCHED" and state != "NOT_LAUNCHED":
            r.alert, r.ended = False, None     # launched again: the person has dealt with it
        if state == "NOT_LAUNCHED":
            if prev in ("RUNNING", "PAUSED", "PARKING") and not r.stop_asked:
                r.alert = True                 # the runtime died mid-run
            elif prev and prev != "NOT_LAUNCHED":
                r.alert, r.ended = False, None
            r.stop_asked = False
            r.err = None
            return ("alert" if r.alert else "idle"), -1
        if err and err != r.err:
            r.alert = True                     # a new error
        r.err = err
        if state == "RUNNING" and prev != "RUNNING":
            r.alert, r.ended = False, None     # started or resumed: the person has seen it
        if state == "ERROR":
            r.alert = True
        if state == "IDLE" and prev in ("RUNNING", "PAUSED", "PARKING"):
            r.ended = "parked" if prev == "PARKING" else "done"
        if state == "KILLED":
            r.ended = "stopped"
        blocking = ((st.get("devices_summary") or {}).get("blocking") or 0) > 0
        if r.alert or blocking:
            return "alert", -1
        if state in ("PAUSED", "PARKING", "KILLED") or r.ended in ("parked", "stopped"):
            return "paused", -1
        if state == "RUNNING":
            p = (st.get("step") or {}).get("progress", -1)
            return "running", (p if isinstance(p, (int, float)) else -1)
        if r.ended == "done":
            return "done", -1
        return "idle", -1

    # ── the controller ─────────────────────────────────────────────
    def _frame(self, dev: Wled) -> dict:
        """The WLED state for the switches and the look."""
        status_on = self.white and self.status
        out = {"on": self.white, "bri": self.cfg["brightness"], "transition": 4}
        if not status_on:
            out["seg"] = [{"id": 0, "on": False}]
            return out
        seg = {"id": 0, "on": True, "frz": False}
        if self.look == "running":
            n = dev.length()
            fill = max(0.0, min(1.0, (self.progress if self.progress >= 0 else 0) / 100.0)) * n
            px = []
            for i in range(n):
                k = max(0.0, min(1.0, fill - i))      # this section's share of the bar
                px.append([round(d + (b - d) * k) for d, b in zip(BLUE_DIM, BLUE)])
            seg.update(fx=0, i=px)
        elif self.look == "alert":
            seg.update(fx=dev.effect("Blink"), sx=200, ix=128, col=[RED, OFF, OFF])
        else:
            seg.update(fx=0, col=[{"idle": GREEN, "paused": YELLOW, "done": BLUE}[self.look], OFF, OFF])
        out["seg"] = [seg]
        return out

    def _loop(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._dirty, timeout=RESEND_S if self.reachable is not False else RETRY_S)
                self._dirty = False
                dev = self._dev
            if dev is None:
                continue
            try:
                frame = self._frame(dev)
                if frame != self._sent or time.time() - self._sent_at >= RESEND_S:
                    dev.send(frame)
                    self._sent, self._sent_at = frame, time.time()
                if self.reachable is not True:
                    print(f"[lights] the light controller at {dev.base} answers", flush=True)
                self.reachable, self.error = True, ""
            except Exception as e:                     # noqa: BLE001 — the lights never stop the system
                if self.reachable is not False:
                    print(f"[lights] the light controller at {dev.base} does not answer: {e}", flush=True)
                self.reachable, self.error = False, str(e)[:200]
                self._sent = None
                dev.forget()


LIGHTS: Lights | None = None


def lights() -> Lights:
    """The system's lights, made on first use."""
    global LIGHTS
    if LIGHTS is None:
        LIGHTS = Lights()
    return LIGHTS
