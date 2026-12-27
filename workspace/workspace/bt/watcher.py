# workspace/bt/watcher.py
"""Watchers: something looks at the bench all the time, beside the run,
and stops the robot when it sees what it looks for.

Not a step of the plan: a class in the project's actions module, named
in ``WATCHERS`` there, with its camera and detection in recipes.j2
(workspace.recipes.watcher).

    class HandWatcher(Watcher):
        recipe = "hand_watcher"
        name   = "Hand watcher"
        title  = "Hand on the bench"
        text   = "Take the hand out and check that nothing moved."

    WATCHERS = [HandWatcher]

WHAT HAPPENS. Each photo of the camera is looked at. ``confirm`` photos
in a row show it (``found``): the run pauses, the robot halts where it
is, and the operator reads ``title`` and ``text`` over the picture.
Resume finishes the motion; inside a station Clear is offered too
(workspace.recovery) — also in an action with ``on_stop``: a watcher's
stop is not a failure of the step. NOTHING IS REMEMBERED: still there
after Resume, and the robot stops again.

Only the robot is halted; a device's own step (a pump, a shaker) ends by
itself. In the pendant's Watcher section, during the run too, the
operator switches a watcher off and on (kept until the next launch) and
draws the area it watches (kept in the detection's config file).

IT PROTECTS THE RUN, NOT PEOPLE. It can miss, and it needs a few tenths
of a second: it replaces no guard and no emergency stop.
"""
from __future__ import annotations

import threading
import time
from typing import Any, List, Optional

import numpy as np

PICTURE_S = 1.0         # the section's picture is renewed this often
RETRY_S = 1.0           # a camera that does not answer is asked again after

AREAS = {"own": "the drawn polygon", "plates": "the fixture plates",
         "whole": "the whole picture (the camera fit did not find the fixture plates)"}


class Watcher:
    """One thing to look for (module docstring). ``self.ctx`` as an
    action's: runtime, recipes, workspace."""

    recipe: str = ""            # its WatcherCamera in recipes.j2
    name: str = ""              # in the Watcher section and the steps
    title: str = ""             # the question's title ...
    text: str = ""              # ... and what the operator does before Resume
    on: bool = True             # when a run starts for the first time after a launch

    def __init__(self, ctx: Any):
        self.ctx = ctx

    def found(self, results: List[dict]) -> bool:
        """Is this it? ``results``: what the detection found on one photo."""
        return bool(results)


class Watchers:
    """The run's watchers, one thread each: made as the run starts,
    ``close()`` as it ends."""

    def __init__(self, ctx: Any, classes: List[type]):
        for cls in classes:
            if not (isinstance(cls, type) and issubclass(cls, Watcher)):
                raise TypeError(f"WATCHERS: {cls!r} is not a Watcher class")
            missing = [k for k in ("recipe", "name", "title") if not getattr(cls, k)]
            if missing:
                raise ValueError(f"{cls.__name__}: no {', '.join(missing)}")
        self.rt = ctx.runtime
        self.all = [_Watch(self, cls(ctx)) for cls in classes]
        if self.all:
            self.rt.watchers = self
            self.publish()
            for w in self.all:
                w.start()

    def publish(self) -> None:
        """The Watcher section's content (rt.op ``watchers``)."""
        self.rt._op_write({"watchers": [w.shown() for w in self.all]})

    def _get(self, key: str) -> "_Watch":
        w = next((w for w in self.all if w.key == key), None)
        if w is None:
            raise ValueError(f"no watcher {key!r} in this run")
        return w

    def switch(self, key: str, on: bool) -> None:
        """The operator's switch; ValueError when there is no such watcher."""
        self._get(key).switch(bool(on))

    def set_area(self, key: str, roi: Optional[dict]) -> Optional[str]:
        """The operator's area, a detection's ``roi`` in the camera's
        pixels; None = the fixture plates. Used at once -> the config file
        it belongs in, None when the detection has none (its settings are
        written in recipes.j2: the area lasts until the run ends)."""
        w = self._get(key)
        w.set_area(roi)
        return w.camera.preset.get("config")

    def close(self) -> None:
        for w in self.all:
            w.stop()
        if self.all:
            self.rt.watchers = None
            self.rt._op_write({"watchers": None})


class _Watch(threading.Thread):
    def __init__(self, owner: Watchers, watcher: Watcher):
        super().__init__(daemon=True, name=f"watcher-{type(watcher).__name__}")
        self.owner, self.rt, self.watcher = owner, owner.rt, watcher
        self.key = type(watcher).__name__
        self.camera = watcher.ctx.recipes[watcher.recipe]
        # the operator's choice holds for every run of this launch
        self.on = self.rt.watcher_choice.get(self.key, bool(watcher.on))
        self.state, self.why, self.img = "starting", "", None   # starting | sim | off | watching | stopped | down
        self.area = None                    # which of AREAS; None = not found yet
        self._find = threading.Event()      # the area is to be found (again)
        self._find.set()
        self.stops, self.stopped_at = 0, None
        self.stopped = False                # by this watcher, and not resumed yet
        self._end = threading.Event()
        self._changed = threading.Event()

    def shown(self) -> dict:
        area = self.camera.area if self.area else {}
        many = area.get("corners") or []
        if many and np.ndim(many[0]) == 1:          # one polygon, or several
            many = [many]
        return {"key": self.key, "name": self.watcher.name, "on": self.on, "state": self.state, "why": self.why,
                "img": self.img, "size": self.camera.size, "confirm": self.camera.confirm,
                "area": self.area, "corners": [[[round(v) for v in p] for p in poly] for poly in many],
                "inv": bool(area.get("inv")), "stops": self.stops, "stopped_at": self.stopped_at}

    def _say(self, state: str, why: str = "") -> None:
        if (state, why) != (self.state, self.why):
            self.state, self.why = state, why
            self.owner.publish()

    def set_area(self, roi: Optional[dict]) -> None:
        self.camera.own = roi
        self._find.set()                            # before the next photo
        self.rt.step(f"{self.watcher.name}: the operator chose {AREAS['own' if roi else 'plates']}")
        self.rt.episode.event("watcher", watcher=self.key, area=roi)

    def switch(self, on: bool) -> None:
        if on == self.on:
            return
        self.on = self.rt.watcher_choice[self.key] = on
        self.rt.step(f"{self.watcher.name}: switched {'on' if on else 'off'} by the operator")
        self.rt.episode.event("watcher", watcher=self.key, on=on)
        self.owner.publish()
        self._changed.set()

    def stop(self) -> None:
        self._end.set()
        self._changed.set()

    def run(self) -> None:
        if self.camera.simulation:
            self._say("sim")
            return
        down = None
        seen, last, pictured = 0, time.time(), 0.0
        while not self._end.is_set():
            if not self.on:
                self._say("off")
                self._changed.wait()
                self._changed.clear()
                seen, last = 0, time.time()
                continue
            try:
                if self._find.is_set():
                    self._find.clear()
                    try:
                        self.area = self.camera.find_area()
                    except Exception:
                        self._find.set()
                        raise
                    self.rt.step(f"{self.watcher.name}: watching {AREAS[self.area]}")
                    seen, last = 0, time.time()
                want = time.time() - pictured >= PICTURE_S
                results, jpeg, last = self.camera.look(last, img=want)
                hit = self.watcher.found(results)
            except Exception as ex:
                if self._end.is_set():
                    return
                if down is None:
                    self.rt.step(f"{self.watcher.name}: NOT watching — {type(ex).__name__}: {ex}", level="warning")
                down, seen, last = str(ex), 0, time.time()
                self._say("down", down)
                self._end.wait(RETRY_S)
                continue
            if down is not None:
                down = None
                self.rt.step(f"{self.watcher.name}: watching again")
            seen = seen + 1 if hit and self.rt.may_halt else 0
            if want:
                pictured = time.time()
                self.img = self.rt.asset(f"watcher_{self.key}", jpeg)
                self.stopped = self.stopped and not self.rt.may_halt
                self.state, self.why = "stopped" if self.stopped else "watching", ""
                self.owner.publish()
            if seen >= self.camera.confirm and self.on:
                seen = 0
                if self.rt.halt_robot(self.watcher.title, self.watcher.text, img=jpeg,
                                      watcher=self.key, found=results, photo_t=last):
                    self.stops, self.stopped_at, self.stopped = self.stops + 1, last, True
                    self.state = "stopped"
                    self.owner.publish()
