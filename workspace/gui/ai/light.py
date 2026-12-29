"""The white work light over the bench (gui/orchestrator/light.py), no
approval (nothing moves).

    light    no input: is it on; {on}: switch it
"""
from .tools import ToolError, _local, _tool

TOOLS = [
    _tool("light", "The white work light over the bench. With no input: whether this system has one and whether it is "
          "on. With on: switch it.",
          {"on": {"type": "boolean", "description": "true: on, false: off."}}),
]


def t_light(session, a):
    code, j = _local("POST", "/api/light", a, timeout=10) if a else _local("GET", "/api/light", timeout=10)
    if code != 200 or not isinstance(j, dict):
        raise ToolError((j or {}).get("error") if isinstance(j, dict) else f"the light failed ({code})")
    if not j["found"]:
        return "No work light answers on this system's network. Not every system has one.", []
    return f"The white light is {'on' if j['on'] else 'off'}.", []


HANDLERS = {"light": t_light}
LABELS = {"light": lambda a: f"Turning the light {'on' if a['on'] else 'off'}" if a else "Checking the light"}
