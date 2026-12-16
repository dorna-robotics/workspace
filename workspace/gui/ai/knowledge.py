"""The Workspace knowledge the assistant reads: the guides (docs/), the skills
(.claude/skills/) and CLAUDE.md.

They are Dorna's, not shipped to robots: the account server keeps them in a
private repo and serves them to a signed-in robot only
(/s/device/api/knowledge/index | file | search). They are held here in memory
for a few minutes, never written to disk.

    index()                  {skills_index, docs: [{path, summary}], rev} or None
    serves(path)             the path is part of the served knowledge
    read(path)               {path, text} or {path, dir: [...]}
    search(pattern, path)    {hits: [...], more}

``Unavailable``: the server has no knowledge to give (an older server, or
none reachable) — the caller falls back to the copy this Workspace still has
in its repo, if any. ``Missing``: the server answered that the path isn't
part of the knowledge.
"""
import threading
import time
from urllib.parse import urlencode

from gui.account import account
from gui.account.client import _http

ROOTS = ("docs", ".claude/skills", "CLAUDE.md")
TTL_S = 600
_CACHE = {}
_LOCK = threading.Lock()


class Unavailable(Exception):
    pass


class Missing(Exception):
    pass


def serves(rel) -> bool:
    rel = str(rel or "").strip().strip("/")
    return any(rel == r or rel.startswith(r + "/") for r in ROOTS)


def _get(route, **params):
    key = (route, tuple(sorted(params.items())))
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[0] < TTL_S:
            return hit[1]
    token = account.token()
    if not token:
        raise Unavailable("this system isn't signed in")
    q = urlencode({k: v for k, v in params.items() if v})
    try:
        code, j = _http("GET", f"/s/device/api/knowledge/{route}" + (f"?{q}" if q else ""), token=token, timeout=20)
    except OSError as e:
        raise Unavailable(f"the account server can't be reached: {e}")
    if code == 200 and isinstance(j, dict):
        with _LOCK:
            if len(_CACHE) > 300:
                _CACHE.clear()
            _CACHE[key] = (time.time(), j)
        return j
    err = j.get("error") if isinstance(j, dict) else None
    if code == 404 and err:
        raise Missing(err)
    raise Unavailable(err or f"the account server answered {code}")


def index():
    try:
        return _get("index")
    except (Unavailable, Missing):
        return None


def read(rel):
    return _get("file", path=str(rel or "").strip().lstrip("/"))


def search(pattern, rel=None):
    return _get("search", pattern=str(pattern), path=str(rel or "").strip().lstrip("/"))
