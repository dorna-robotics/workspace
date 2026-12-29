"""HTTP for the lights: Settings → LED and the AI's lights tool.

    GET  /api/lights    the switches, the start-up defaults, what the
                        status lights show, whether the controller answers
    POST /api/lights    any of: white, status, all (on/off now);
                        white_default, status_default (at start-up);
                        brightness (1-255); host (the controller's address, "" for the default);
                        frame (core_500 | core_1000: the strip it sets up);
                        looks {situation: {color, effect, speed} | null (default)}
"""
import json

import tornado.web

from gui.lights.lights import lights
from gui.orchestrator.handlers import AuthedHandler

_BOOL = ("white", "status", "all", "white_default", "status_default")


class LightsHandler(AuthedHandler):
    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")

    def get(self):
        self.write(lights().snapshot())

    def post(self):
        if not self.ensure_auth():
            return
        try:
            d = json.loads(self.request.body or b"{}")
            if not isinstance(d, dict):
                raise ValueError
        except ValueError:
            raise tornado.web.HTTPError(400, "bad JSON")
        kw = {}
        for k in _BOOL:
            if k in d:
                if not isinstance(d[k], bool):
                    raise tornado.web.HTTPError(400, f"{k} must be true or false")
                kw[k] = d[k]
        if "brightness" in d:
            kw["brightness"] = int(d["brightness"])
        if "host" in d:
            kw["host"] = str(d["host"])
        if "frame" in d:
            kw["frame"] = str(d["frame"])
        if "looks" in d:
            kw["looks"] = d["looks"]
        try:
            self.write(lights().set(**kw))
        except (ValueError, TypeError) as e:
            raise tornado.web.HTTPError(400, str(e))

    def write_error(self, status_code, **kwargs):
        exc = kwargs.get("exc_info")
        msg = exc[1].log_message if exc and isinstance(exc[1], tornado.web.HTTPError) and exc[1].log_message else self._reason
        self.finish({"error": msg})


def routes():
    lights()                       # start following at boot: the start-up defaults go out now
    return [(r"/api/lights", LightsHandler)]
