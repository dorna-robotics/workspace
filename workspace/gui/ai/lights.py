"""The camera frame's lights (gui/lights): the white work light and the RGB
status bar — Settings → LED and more, no approval (nothing moves).

    lights    no input: what is on, what the status lights show, every
              situation's look, the start-up defaults; with input: change any of them
"""
from .tools import ToolError, _local, _tool

_LOOK = {"type": "object", "description": "A look: {color: [r, g, b] 0-255, effect: solid | blink | breathe | "
         "progress (the run's progress bar in that colour) | any WLED effect by name (Rainbow, Fire 2012, Colorloop, "
         "Twinkle, Scanner, Chase Rainbow, Pacifica …), speed: 0-255}. Any part may be left out (kept). null: back to "
         "the default."}

TOOLS = [
    _tool("lights", "The camera frame's lights: the white work light over the bench and the status lights (the RGB "
          "bar). With no input: what is on now, what the status lights show and why, every situation's look, and what "
          "is on when the system starts. With input: change any of it.\n"
          "The two share one power switch: the white light off turns the status lights off too, the status lights on "
          "turn the white light on. white / status / all switch them now; white_default / status_default say what is "
          "on when the system starts ('keep the white light off by default').\n"
          "The status lights show the most urgent SITUATION, each with a look the user can change (looks): alert "
          "(flashing red: an error, a runtime that died, a critical device down), operator (blinking blue: the run "
          "asks the operator for something — rt.notice), paused (yellow: paused, parking, parked, stopped), project "
          "(a project's own look), calibration (solid purple: a calibration running), running (blue progress bar), "
          "done (solid blue), launched (blinking blue: launched, no run yet), ready (green: nothing launched). "
          "E.g. 'make paused orange and breathing' → looks {paused: {color: [255, 90, 0], effect: 'breathe'}}.\n"
          "For a look of the project's own, for its own reasons ('rainbow while the shaker runs', 'pink when a tube "
          "is rejected'), edit the project's actions to call rt.light([r, g, b], effect, speed) — or "
          "rt.light('<situation>') for one of the looks above — and rt.light(None) to go back; it lasts the run at "
          "most and shows over running / done, under an error, a notice or a pause. Its docstring: Runtime.light in "
          "workspace/workspace/runtime.py (read_docs).",
          {"white": {"type": "boolean", "description": "The white light on or off now."},
           "status": {"type": "boolean", "description": "The status (RGB) lights on or off now."},
           "all": {"type": "boolean", "description": "Every light on or off now."},
           "white_default": {"type": "boolean", "description": "The white light on when the system starts."},
           "status_default": {"type": "boolean", "description": "The status lights on when the system starts."},
           "brightness": {"type": "integer", "description": "The status lights' brightness, 1-255."},
           "looks": {"type": "object", "description": "Situations' looks to change: {situation: look | null}, "
                     "situation one of alert, operator, paused, calibration, running, done, launched, ready. "
                     + _LOOK["description"]},
           "host": {"type": "string", "description": "The light controller's address (e.g. 10.0.6.108); empty: the default, "
                                                    ".50 on the system's own network. Only when "
                                                    "the user gives it or asks to change it."}}),
]


def _rgb(c):
    return "[" + ", ".join(str(v) for v in c) + "]" if isinstance(c, list) else "?"


def t_lights(session, a):
    if a:
        code, j = _local("POST", "/api/lights", a, timeout=10)
    else:
        code, j = _local("GET", "/api/lights", timeout=10)
    if code != 200 or not isinstance(j, dict):
        raise ToolError((j or {}).get("error") if isinstance(j, dict) else f"lights failed ({code})")
    on = lambda b: "on" if b else "off"
    out = []
    host = j["host"] or j["default_host"]
    if not j["reachable"]:
        out.append(f"No light controller answers at {host or 'any address (no network)'}"
                   + ("" if j["host"] else ", the default address; not every system has lights")
                   + ": nothing reaches the lights until one does (its address: Settings → LED, or host here).")
    now = j.get("showing") or {}
    out += [f"White light: {on(j['white'])}. Status lights: {on(j['status'])}"
            + (f", showing '{j['situation']}' ({j['situation_text']}): {_rgb(now.get('color'))} {now.get('effect')}"
               if j["status"] else "") + ".",
            f"When the system starts: white light {on(j['white_default'])}, status lights {on(j['status_default'])}.",
            f"Brightness {j['brightness']}. Controller {host}.",
            "Looks (most urgent first; * = changed from the default):"]
    for n in j.get("order") or []:
        lk = (j.get("looks") or {}).get(n)
        if lk:
            out.append(f"  {n}{'*' if lk.get('changed') else ''}: {_rgb(lk.get('color'))} {lk.get('effect')}"
                       + (f" speed {lk['speed']}" if "speed" in lk else ""))
        elif n == "project":
            out.append("  project: the project's own rt.light, while it runs")
    if j.get("error"):
        out.append("Note: " + j["error"])
    return "\n".join(out), []


HANDLERS = {"lights": t_lights}


def _label(a):
    if not a:
        return "Checking the lights"
    if "looks" in a:
        return "Changing the lights' colours"
    if "all" in a:
        return f"Turning all the lights {'on' if a['all'] else 'off'}"
    if "white" in a or "status" in a:
        return "Switching the lights"
    return "Setting the lights' defaults"


LABELS = {"lights": _label}
