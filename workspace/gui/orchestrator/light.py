"""The white work light over the bench: on or off by hand (Settings →
Appearance, the assistant's ``light`` tool).

    GET  /api/light    {found, on}
    POST /api/light    {on: true | false}

It hangs off a WLED controller at .50 on the system's own network
(10.0.6.20 → 10.0.6.50); not every system has one. The controller is the
truth: nothing is kept here, and nothing is sent but on a switch.

The white light is wired to the controller's power, which its RGB strip
shares, so a switch also turns the strip's segments off: only the white
light is ever lit from here.
"""
import asyncio
import json

import requests
import tornado.web

from gui.orchestrator.handlers import AuthedHandler
from gui.orchestrator.system import machine

TIMEOUT = 1.5


def _url() -> str:
    own = machine()["address"]
    if not own:
        raise ConnectionError("this system has no network address")
    return f"http://{own.rsplit('.', 1)[0]}.50/json/state"


def read() -> dict:
    """The controller's state; raises when there is none."""
    r = requests.get(_url(), timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def switch(on: bool) -> None:
    strip = [{"id": s["id"], "on": False} for s in read()["seg"]]
    requests.post(_url(), json={"on": on, "seg": strip}, timeout=TIMEOUT).raise_for_status()


class LightHandler(AuthedHandler):
    async def get(self):
        self.set_header("Cache-Control", "no-store")
        try:
            state = await asyncio.to_thread(read)
            self.write({"found": True, "on": state["on"]})
        except (OSError, ValueError, KeyError):        # nothing at .50, or not a light controller
            self.write({"found": False, "on": False})

    async def post(self):
        if not self.ensure_auth():
            return
        try:
            on = json.loads(self.request.body)["on"]
        except (ValueError, KeyError, TypeError):
            on = None
        if not isinstance(on, bool):
            self.set_status(400)
            self.write({"error": "on must be true or false"})
            return
        try:
            await asyncio.to_thread(switch, on)
        except (OSError, ValueError, KeyError):
            self.set_status(502)
            self.write({"error": "the light does not answer"})
            return
        self.write({"found": True, "on": on})
