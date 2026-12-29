"""The camera frame's lights: the white work light and the RGB status bar.

One controller per system, in the GUI server (it is always up, a
project or not). It follows the local projects' run state through the
orchestrator's status broadcast (``follow``) and shows one LOOK on the
RGB strip — the most urgent situation wins:

    alert        flashing red    needs a person: an error, a runtime that died
                                 mid-run, a critical device down, a notice of level error
    operator     blinking blue   the operator is asked for something (rt.notice)
    paused       yellow          paused, parking, parked, or stopped by a person
    project      (the project's) a project's own look (rt.light) during its run
    calibration  purple          a calibration is running (Developer mode)
    running      blue bar        a run: from off, the finished sections fill solid and
                                 the section being worked on pulses slowly
    done         solid blue      the run finished; until the next run or the project closes
    launched     blinking blue   a project is launched, no run started yet
    ready        green           no project launched

Every look's colour, effect and speed is a setting (``looks``): effect
solid | blink | breathe | progress (the bar, in that colour) | any WLED
effect by name ("Rainbow", "Fire 2012" …). A project shows its own look
with ``rt.light`` (workspace/runtime.py) and may name one of these.

The operator switches (``set``): the white light, the status (RGB)
lights, and both at once. The controller's one power switch feeds both
loads (wled.py), so the white light off takes the status lights with it,
and the status lights on bring the white light on; ``status`` is kept as
the operator left it, so the white light back on brings it back.

The controller sits at .50 on the system's own network (10.0.6.20 →
10.0.6.50), unless the settings name another address. Not every system
has lights: with nothing there, the server just looks again now and then.

Settings (~/.workspace/lights.json): the controller's address (empty: the
default above), the frame (``frame``: core_500 by default), whether each light is on when
the system starts, the RGB brightness, the looks.

The frame names its strip (STRIPS: the output pin, the sections, the
colour order); before its first look a controller is set up to that
strip (wled.py ``setup``), so a new controller out of the box shows the
right colours over the whole bar. A frame with no strip here is left as
its controller is set.
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time

from gui.data_home import data_path
from gui.lights.wled import Wled
from gui.orchestrator.system import machine

PATH = data_path("lights.json")

# The situations, most urgent first, and their looks out of the box.
ORDER = ("alert", "operator", "paused", "project", "calibration", "running", "done", "launched", "ready")
LOOKS = {
    "alert":       {"color": [255, 0, 0],   "effect": "blink", "speed": 200},
    "operator":    {"color": [0, 40, 255],  "effect": "blink", "speed": 120},
    "paused":      {"color": [255, 150, 0], "effect": "solid"},
    "calibration": {"color": [150, 0, 255], "effect": "solid"},
    "running":     {"color": [0, 40, 255],  "effect": "progress"},
    "done":        {"color": [0, 40, 255],  "effect": "solid"},
    "launched":    {"color": [0, 40, 255],  "effect": "blink", "speed": 60},
    "ready":       {"color": [0, 255, 0],   "effect": "solid"},
}
TEXT = {"alert": "Needs a person", "operator": "Operator asked for something", "paused": "Paused or parked",
        "project": "The project's own light", "calibration": "Calibration running", "running": "Running",
        "done": "Run finished", "launched": "Launched, not started", "ready": "Ready"}
BAR_PULSE_SX = 60            # the progress bar's current section: a slow breathe (WLED speed 0-255)
EFFECTS = {"solid": "Solid", "blink": "Blink", "breathe": "Breathe"}     # ours → WLED's names; "progress" is ours
DEFAULTS = {"host": "", "frame": "core_500", "white_default": True, "status_default": True,
            "brightness": 255, "looks": {}}
# Each frame's RGB strip: the 24 V COB bar on the controller's IO16, in
# sections (one WLED "LED" each), and its colour order.
STRIPS = {
    "core_500": {"pin": 16, "sections": 11, "order": "RGB"},
}
FRAMES = ("core_500", "core_1000")

OFF = [0, 0, 0]
RESEND_S = 60                  # the same frame again now and then: a rebooted controller, its own app
RETRY_S = 10                   # an unreachable controller: try again after

# Other parts of the server that know of a situation (gui/devmode: a
# calibration running): name → () -> bool, asked on every follow.
CHECKS: dict = {}


def default_host() -> str:
    """The controller's address on every system that has one: .50 on the
    system's own network. Empty while the system has no network address."""
    own = machine()["address"]
    return own.rsplit(".", 1)[0] + ".50" if own else ""


def add_check(situation: str, fn) -> None:
    CHECKS[situation] = fn


def _load() -> dict:
    try:
        with open(PATH) as f:
            d = json.load(f)
        return {**copy.deepcopy(DEFAULTS), **{k: v for k, v in d.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULTS)


def _save(d: dict) -> None:
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, PATH)


def clean_look(spec) -> dict:
    """A look as the settings keep it: color [r,g,b], effect, speed (0-255)."""
    if not isinstance(spec, dict):
        raise ValueError("a look is {color, effect, speed}")
    out = {}
    if "color" in spec:
        c = spec["color"]
        if not (isinstance(c, (list, tuple)) and len(c) == 3):
            raise ValueError("color must be [r, g, b]")
        out["color"] = [max(0, min(255, int(v))) for v in c]
    if "effect" in spec:
        e = str(spec["effect"]).strip()
        if not e:
            raise ValueError("effect is empty")
        out["effect"] = e.lower() if e.lower() in (*EFFECTS, "progress") else e
    if "speed" in spec:
        out["speed"] = max(0, min(255, int(spec["speed"])))
    return out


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
        self.situation = "ready"
        self.progress = -1
        self.project_look = None   # the winning project's rt.light
        self.runs: dict[str, _Run] = {}
        self.reachable = None      # None: not tried yet
        self.error = ""
        self._dev = None           # made by the loop, for the address in use
        self._cv = threading.Condition()
        self._dirty = True
        self._sent = None
        self._sent_at = 0.0
        threading.Thread(target=self._loop, name="lights", daemon=True).start()

    # ── looks ──────────────────────────────────────────────────────
    def look_of(self, name: str) -> dict:
        return {**LOOKS[name], **(self.cfg["looks"].get(name) or {})}

    def looks(self) -> dict:
        return {n: {**self.look_of(n), "changed": n in self.cfg["looks"]} for n in LOOKS}

    # ── operator / AI ──────────────────────────────────────────────
    def snapshot(self) -> dict:
        return {"host": self.cfg["host"], "default_host": default_host(),
                "frame": self.cfg["frame"], "strip": STRIPS.get(self.cfg["frame"]),
                "white": self.white, "status": self.white and self.status,
                "white_default": self.cfg["white_default"], "status_default": self.cfg["status_default"],
                "brightness": self.cfg["brightness"],
                "situation": self.situation, "situation_text": TEXT[self.situation],
                "showing": self._current(), "progress": self.progress,
                "looks": self.looks(), "order": list(ORDER),
                "reachable": self.reachable, "error": self.error}

    def set(self, white=None, status=None, all=None, white_default=None, status_default=None,
            brightness=None, host=None, looks=None, frame=None) -> dict:
        if frame is not None and frame not in FRAMES:
            raise ValueError(f"no frame {frame!r} (one of {', '.join(FRAMES)})")
        if looks is not None:
            if not isinstance(looks, dict):
                raise ValueError("looks is {situation: {color, effect, speed} | null}")
            new = {}
            for n, spec in looks.items():
                if n not in LOOKS:
                    raise ValueError(f"no situation {n!r} (one of {', '.join(LOOKS)})")
                new[n] = None if spec is None else clean_look(spec)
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
                self._dev = None
                self.reachable, self.error = None, ""
                self._sent = None                     # a new controller: paint it now
                save = True
            if frame is not None:
                self.cfg["frame"] = frame
                if self._dev is not None:
                    self._dev.ready = False           # set its strip up again
                self._sent = None
                save = True
            if looks is not None:
                for n, spec in new.items():
                    if spec is None:
                        self.cfg["looks"].pop(n, None)        # back to the default
                    else:
                        self.cfg["looks"][n] = {**(self.cfg["looks"].get(n) or {}), **spec}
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
        local project's status → one situation for the whole system."""
        best, prog, plook = "ready", -1, None
        rank = {n: i for i, n in enumerate(ORDER)}
        found = [self._one(name, st or {}) for name, st in statuses.items()]
        for n, fn in CHECKS.items():
            try:
                if fn():
                    found.append((n, -1, None))
            except Exception:
                pass
        for sit, p, pl in found:
            if rank[sit] < rank[best]:
                best, prog, plook = sit, p, pl
        for gone in set(self.runs) - set(statuses):
            self.runs.pop(gone, None)
        with self._cv:
            if (best, prog, plook) != (self.situation, self.progress, self.project_look):
                self.situation, self.progress, self.project_look = best, prog, plook
                self._dirty = True
                self._cv.notify()

    def _one(self, name, st):
        """(situation, progress, project look) for one project."""
        state = str(st.get("state") or "").upper()
        if state.startswith("REMOTE"):
            return "ready", -1, None           # another system's run has its own lights
        r = self.runs.setdefault(name, _Run())
        prev, r.prev = r.prev, state
        err = st.get("last_error") or None
        if state == "LAUNCHED_NOT_READY":
            r.prev = prev                      # booting, or a status that did not come: no change
            state = prev or "IDLE"
        if prev == "NOT_LAUNCHED" and state != "NOT_LAUNCHED":
            r.alert, r.ended = False, None     # launched again: the person has dealt with it
        if state == "NOT_LAUNCHED":
            if prev in ("RUNNING", "PAUSED", "PARKING") and not r.stop_asked:
                r.alert = True                 # the runtime died mid-run
            elif prev and prev != "NOT_LAUNCHED":
                r.alert, r.ended = False, None
            r.stop_asked = False
            r.err = None
            return ("alert" if r.alert else "ready"), -1, None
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
        notice = st.get("notice") or None
        blocking = ((st.get("devices_summary") or {}).get("blocking") or 0) > 0
        if r.alert or blocking or (notice and notice.get("level") == "error"):
            return "alert", -1, None
        if notice:
            return "operator", -1, None
        if state in ("PAUSED", "PARKING", "KILLED") or r.ended in ("parked", "stopped"):
            return "paused", -1, None
        p = (st.get("step") or {}).get("progress", -1) if state == "RUNNING" else -1
        p = p if isinstance(p, (int, float)) else -1
        light = st.get("light")
        if isinstance(light, dict) and state in ("RUNNING", "PAUSED", "PARKING"):
            if "look" in light:                # a look by name: an unknown name shows nothing of its own
                if light["look"] in LOOKS:
                    return "project", p, {"look": light["look"]}
            else:
                try:
                    lk = clean_look(light)
                    if lk.get("color"):
                        return "project", p, lk
                except (ValueError, TypeError):
                    pass
        if state == "RUNNING":
            return "running", p, None
        if r.ended == "done":
            return "done", -1, None
        return "launched", -1, None

    # ── the controller ─────────────────────────────────────────────
    def _current(self) -> dict:
        """The look on the strip now."""
        if self.situation == "project" and self.project_look:
            if "look" in self.project_look:
                return self.look_of(self.project_look["look"])
            return {"effect": "solid", **self.project_look}
        return self.look_of(self.situation)

    def _frame(self, dev: Wled) -> dict:
        """The WLED state for the switches and the look."""
        status_on = self.white and self.status
        out = {"on": self.white, "bri": self.cfg["brightness"], "transition": 4}
        if not status_on:
            out["seg"] = [{"id": 0, "on": False}]
            return out
        look = self._current()
        color = look.get("color") or [255, 255, 255]
        effect = look.get("effect") or "solid"
        n = dev.length()
        if effect == "progress":
            out["seg"] = self._bar(dev, n, color)
            return out
        fx = dev.effect(EFFECTS.get(effect, effect))
        # one segment over the whole strip; the bar's extra segments go (stop 0)
        out["seg"] = [{"id": 0, "on": True, "frz": False, "start": 0, "stop": n,
                       "fx": fx, "col": [color, OFF, OFF], "sx": look.get("speed", 128)},
                      {"id": 1, "stop": 0}, {"id": 2, "stop": 0}]
        return out

    def _bar(self, dev: Wled, n: int, color) -> list:
        """The progress bar as WLED segments: the finished sections solid,
        the one being worked on breathing slowly (the controller animates
        it, so nothing is sent until the bar moves on), the rest off."""
        p = max(0.0, min(100.0, self.progress if self.progress >= 0 else 0.0))
        done = min(n, int(p / 100.0 * n))              # sections finished
        if done >= n:                                   # all done: one solid bar
            return [{"id": 0, "on": True, "frz": False, "start": 0, "stop": n, "fx": 0, "col": [color, OFF, OFF]},
                    {"id": 1, "stop": 0}, {"id": 2, "stop": 0}]
        cur = done                                      # the section being worked on
        segs = [{"id": 0, "on": True, "frz": False, "start": cur, "stop": cur + 1,
                 "fx": dev.effect(EFFECTS["breathe"]), "col": [color, OFF, OFF], "sx": BAR_PULSE_SX}]
        segs.append({"id": 1, "on": True, "frz": False, "start": 0, "stop": cur, "fx": 0, "col": [color, OFF, OFF]}
                    if cur > 0 else {"id": 1, "stop": 0})
        segs.append({"id": 2, "on": False, "start": cur + 1, "stop": n}
                    if cur + 1 < n else {"id": 2, "stop": 0})
        return segs

    def _loop(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._dirty, timeout=RESEND_S if self.reachable else RETRY_S)
                self._dirty = False
                host = self.cfg["host"] or default_host()
                if not host:
                    continue                           # no network yet
                if self._dev is None or self._dev.host != host:
                    self._dev, self._sent = Wled(host), None
                dev = self._dev
            try:
                warn = ""
                if not dev.ready:
                    strip = STRIPS.get(self.cfg["frame"])
                    if strip and dev.setup(strip["pin"], strip["sections"], strip["order"]):
                        print(f"[lights] set the light controller at {dev.base} up for the "
                              f"{self.cfg['frame']} strip: {strip['sections']} sections on IO{strip['pin']}, "
                              f"{strip['order']}", flush=True)
                        self._sent = None              # its outputs restarted: paint again
                    dev.ready = True
                try:
                    frame = self._frame(dev)
                except ValueError:                     # a look names an effect this controller lacks
                    warn = f"this light controller has no effect {self._current().get('effect')!r}: shown solid"
                    look = self._current()
                    frame = {"on": self.white, "bri": self.cfg["brightness"],
                             "seg": [{"id": 0, "on": self.white and self.status, "frz": False, "fx": 0,
                                      "col": [look.get("color") or [255, 255, 255], OFF, OFF]}]}
                if frame != self._sent or time.time() - self._sent_at >= RESEND_S:
                    dev.send(frame)
                    self._sent, self._sent_at = frame, time.time()
                if self.reachable is not True:
                    print(f"[lights] the light controller at {dev.base} answers", flush=True)
                self.reachable, self.error = True, warn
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
