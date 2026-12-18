"""A minimal WLED client — the camera frame's light controller.

The frame's lights hang off one WLED controller (a Gledopto on
Ethernet) and its JSON API:

    POST /json/state   on / bri / seg[...]
    GET  /json/state   the segments (the strip's length)
    GET  /json/effects the effect names, in id order

Two loads share the controller's power switch: the white light is wired
to its plain V+ / GND terminals, so it is lit whenever WLED's master
``on`` is true; the RGB strip is segment 0. Hence the rule the
controller (lights.py) keeps: white off means the RGB strip is off too,
and the RGB strip on means the white light is on.

Short timeouts on purpose: the lights are never worth waiting for.
"""
from __future__ import annotations

import requests

TIMEOUT = 1.5


class Wled:
    def __init__(self, host: str):
        host = (host or "").strip().rstrip("/")
        if host and not host.startswith(("http://", "https://")):
            host = "http://" + host
        self.base = host
        self._fx: list[str] | None = None
        self._len: int | None = None

    def state(self) -> dict:
        r = requests.get(f"{self.base}/json/state", timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def send(self, state: dict) -> None:
        r = requests.post(f"{self.base}/json/state", json=state, timeout=TIMEOUT)
        r.raise_for_status()

    def length(self) -> int:
        """The RGB strip's sections (segment 0's length), read once."""
        if self._len is None:
            seg = (self.state().get("seg") or [{}])[0]
            self._len = max(1, int(seg.get("len") or (seg.get("stop", 1) - seg.get("start", 0))))
        return self._len

    def effect(self, name: str) -> int:
        """An effect's id by its name (ids differ between WLED builds)."""
        if self._fx is None:
            r = requests.get(f"{self.base}/json/effects", timeout=TIMEOUT)
            r.raise_for_status()
            self._fx = list(r.json())
        return self._fx.index(name)

    def forget(self) -> None:
        """After a failure: read the strip and the effects again (a
        recut strip, a firmware update)."""
        self._fx = None
        self._len = None
