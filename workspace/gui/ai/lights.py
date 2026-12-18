"""The camera frame's lights (gui/lights): the white work light and the RGB
status bar — the same switches as the top bar's Lights panel, no approval
(nothing moves).

    lights    no input: what is on, what the status lights show, the
              start-up defaults; with input: change any of them
"""
import json

from .tools import ToolError, _local, _tool

TOOLS = [
    _tool("lights", "The camera frame's lights: the white work light over the bench and the status lights (the "
          "coloured bar: green ready, a blue bar filling with a run's progress, yellow paused or parked, flashing "
          "red needs a person, solid blue run finished). With no input: what is on now, what the status lights "
          "show, and what is on when the system starts. With input: change them, as the top bar's Lights panel "
          "does. The two share one power switch: the white light off turns the status lights off too, the status "
          "lights on turn the white light on. white / status / all change the lights now; white_default / "
          "status_default say what is on when the system starts (e.g. 'keep the white light off by default').",
          {"white": {"type": "boolean", "description": "The white light on or off now."},
           "status": {"type": "boolean", "description": "The status (RGB) lights on or off now."},
           "all": {"type": "boolean", "description": "Every light on or off now."},
           "white_default": {"type": "boolean", "description": "The white light on when the system starts."},
           "status_default": {"type": "boolean", "description": "The status lights on when the system starts."},
           "brightness": {"type": "integer", "description": "The status lights' brightness, 1-255."},
           "host": {"type": "string", "description": "The light controller's address (e.g. 10.0.6.108). Only when "
                                                    "the user gives it or asks to change it."}}),
]


def t_lights(session, a):
    if a:
        code, j = _local("POST", "/api/lights", a, timeout=10)
    else:
        code, j = _local("GET", "/api/lights", timeout=10)
    if code != 200 or not isinstance(j, dict):
        raise ToolError((j or {}).get("error") if isinstance(j, dict) else f"lights failed ({code})")
    if not j.get("configured"):
        return "The light controller's address is not set (the top bar's Lights panel, or host here).", []
    on = lambda b: "on" if b else "off"
    out = [f"White light: {on(j['white'])}. Status lights: {on(j['status'])}"
           + (f", showing {j['look_text']}" if j["status"] else "") + ".",
           f"When the system starts: white light {on(j['white_default'])}, status lights {on(j['status_default'])}.",
           f"Brightness {j['brightness']}. Controller {j['host']}"
           + ("" if j.get("reachable") is not False else f": does not answer ({j.get('error') or 'no reply'})") + "."]
    return "\n".join(out), []


HANDLERS = {"lights": t_lights}


def _label(a):
    if not a:
        return "Checking the lights"
    if "all" in a:
        return f"Turning all the lights {'on' if a['all'] else 'off'}"
    if "white" in a or "status" in a:
        return "Switching the lights"
    return "Setting the lights' defaults"


LABELS = {"lights": _label}
