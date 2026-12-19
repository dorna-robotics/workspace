"""One machine-local data directory for every workspace surface.

``~/.workspace/`` — in the INVOKING user's home, SUDO_USER-resolved so
the sudo-run servers and plain dev runs land on the same files — holds
every piece of machine-local state the platform persists outside a
project folder: the orchestrator registry, the logs of remote or
bare-name workspaces, scene-builder perf samples. One place, on
purpose: /tmp is tmpfs (wiped every reboot) and install trees are
replaced by upgrades — both have silently eaten user data before
(orchestrator.py's registry history).

Deliberate exception: bytecode caches stay in ``/tmp/pycache`` — that
is volatile BY DESIGN, protecting the Pi's SD card.
"""

import os


def _invoker():
    """(name, pwd entry) of the user Workspace belongs to, or (None, None).

    Run with sudo: the sudo invoker. Run as root without sudo (a root shell,
    a boot service): the owner of this Workspace install, so the projects
    folder and ~/.workspace stay that user's (/home/<user>/Downloads/projects)
    and never move to /root. A plain user run: None (their own home)."""
    import pwd
    user = os.environ.get("SUDO_USER", "").strip()
    if user and user != "root":
        try:
            return user, pwd.getpwnam(user)
        except Exception:
            pass
    if os.geteuid() == 0:
        try:
            pw = pwd.getpwuid(os.stat(os.path.dirname(os.path.abspath(__file__))).st_uid)
            if pw.pw_uid != 0:
                return pw.pw_name, pw
        except Exception:
            pass
    return None, None


def data_home() -> str:
    """``~/.workspace`` of the invoking user, created on demand and
    handed to that user even when a sudo-run server creates it."""
    _, pw = _invoker()
    home = pw.pw_dir if pw else os.path.expanduser("~")
    path = os.path.join(home, ".workspace")
    try:
        os.makedirs(path, exist_ok=True)
        if pw and os.geteuid() == 0:
            os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass
    return path


def data_path(*parts: str) -> str:
    """A path under :func:`data_home`; parent dirs created (and owned
    by the invoking user) on the way."""
    path = os.path.join(data_home(), *parts)
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, exist_ok=True)
        _, pw = _invoker()
        if pw and os.geteuid() == 0:
            os.chown(parent, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass
    return path
