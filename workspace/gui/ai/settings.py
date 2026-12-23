"""The assistant's per-person settings on this system: which actions it asks
the user to approve first (Settings, AI, Approvals). The chat (Claude Code,
through mcp.py) and Dorna AI (agent.py) both follow it.

    all      ask before every action that needs it (the default)
    careful  ask before the robot moves, a device changes, or anything that
             can't be undone; file changes go ahead
    motion   ask only before the robot moves (launch / start / resume / park /
             kill / relaunch)
    none     never ask

Every approvable call has a kind (tools.approval_kind): motion, device,
undo (hard to undo) or change; a mode asks for the kinds it lists.
"""
import json
import os
import threading

from gui.data_home import data_path

MODES = ("all", "careful", "motion", "none")
DEFAULT = "all"
ASKS = {"all": {"motion", "device", "undo", "change"},
        "careful": {"motion", "device", "undo"},
        "motion": {"motion"},
        "none": set()}

_lock = threading.Lock()


def _path():
    return data_path("ai", "settings.json")


def _read():
    try:
        with open(_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def get(owner):
    """This person's settings: {approvals}."""
    mine = _read().get(owner or "device") or {}
    mode = mine.get("approvals")
    return {"approvals": mode if mode in MODES else DEFAULT}


def set_approvals(owner, mode):
    if mode not in MODES:
        raise ValueError(f"approvals: one of {', '.join(MODES)}")
    with _lock:
        d = _read()
        d.setdefault(owner or "device", {})["approvals"] = mode
        p = _path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, p)
    return get(owner)


def asks(owner, kind):
    """Whether this person approves an action of this kind first."""
    return kind in ASKS[get(owner)["approvals"]]
