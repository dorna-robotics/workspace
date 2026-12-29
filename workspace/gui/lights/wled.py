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

``setup`` writes the controller's LED output (GET/POST /json/cfg) to
the frame's strip, once, when it differs.

Short timeouts on purpose: the lights are never worth waiting for.
"""
from __future__ import annotations

import time

import requests

TIMEOUT = 1.5
SETUP_S = 5                    # after an LED setup: WLED restarts its outputs
COLOR_ORDER = {"GRB": 0, "RGB": 1, "BRG": 2, "RBG": 3, "BGR": 4, "GBR": 5}    # WLED's codes


class Wled:
    def __init__(self, host: str):
        self.host = host
        host = host.strip().rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = "http://" + host
        self.base = host
        self._fx: list[str] | None = None
        self._len: int | None = None
        self.ready = False                     # its LED output checked against the frame's strip

    def state(self) -> dict:
        r = requests.get(f"{self.base}/json/state", timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()

    def send(self, state: dict) -> None:
        r = requests.post(f"{self.base}/json/state", json=state, timeout=TIMEOUT)
        r.raise_for_status()

    def length(self) -> int:
        """The RGB strip's sections (the controller's LED count), read once."""
        if self._len is None:
            r = requests.get(f"{self.base}/json/info", timeout=TIMEOUT)
            r.raise_for_status()
            self._len = max(1, int((r.json().get("leds") or {}).get("count") or 1))
        return self._len

    def effect(self, name: str) -> int:
        """An effect's id by its name (ids differ between WLED builds)."""
        if self._fx is None:
            r = requests.get(f"{self.base}/json/effects", timeout=TIMEOUT)
            r.raise_for_status()
            self._fx = list(r.json())
        return self._fx.index(name)

    def setup(self, pin: int, sections: int, order: str) -> bool:
        """Make the controller's LED output the frame's strip: one output
        on ``pin``, ``sections`` long, colour order ``order`` ("RGB" …).
        A new controller comes with WLED's defaults (two 30-LED outputs,
        GRB), which show the wrong colours over the wrong length. Writes
        only when something differs; True when it wrote."""
        code = COLOR_ORDER[order.upper()]
        r = requests.get(f"{self.base}/json/cfg", timeout=TIMEOUT)
        r.raise_for_status()
        led = r.json()["hw"]["led"]
        ins = led.get("ins") or []
        if (len(ins) == 1 and ins[0].get("pin") == [pin] and ins[0].get("start") == 0
                and ins[0].get("len") == sections and ins[0].get("order") == code):
            return False
        bus = {**(ins[0] if ins else {"type": 22}), "start": 0, "len": sections, "pin": [pin],
               "order": code, "rev": False, "skip": 0}
        r = requests.post(f"{self.base}/json/cfg", json={"hw": {"led": {"total": sections, "ins": [bus]}}},
                          timeout=5)
        r.raise_for_status()
        time.sleep(SETUP_S)                    # WLED restarts its outputs
        self.send({"seg": [{"id": 0, "start": 0, "stop": sections}]})
        self.forget()
        return True

    def forget(self) -> None:
        """After a failure: read the strip and the effects again (a
        recut strip, a firmware update)."""
        self._fx = None
        self._len = None
