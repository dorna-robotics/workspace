"""This system's side of the account's AI chat history. The record is on the
Dorna account server (builder/device_sync.py); ``~/.workspace/ai`` holds the
chats this system works with, as a cache:

    sessions/<sid>.json     what was said ("unit": the robot that started it)
    uploads/<sid>/…         files attached to it
    shots/<sid>/…           pictures the assistant showed

    push       each chat this system started goes to the server soon after every
               turn (kick()), and on a pass every SYNC_EVERY_S — only chats changed
               since they were last sent, only contents the server doesn't have
    list       server_chats(): this person's chats from every system on the account
    fetch      download(sid): a chat into the cache, to read or carry on (a chat
               another system started continues as a copy: gui/ai/agent.fork)
    delete     delete(sid): gone from the server, so from every system (queued
               while offline); chats deleted elsewhere leave the cache (prune)

    POST   /s/device/api/chats/<sid>        {unit, session: {h, s, m}, files: [{p, h, s}]} → {need}
    POST   /s/device/api/sync/blob/<sha256> a needed content's bytes
    GET    /s/device/api/chats              → {chats, deleted}
    GET    /s/device/api/chats/<sid>        → {unit, unit_name, h, s, files}
    GET    /s/device/api/chats/blob/<sha256>
    DELETE /s/device/api/chats/<sid>

Never sent: secrets (.env*, account.json, key / token / *secret* / *passw* /
*credential* files), temp files, files over DORNA_SYNC_MAX_FILE_MB. It never
blocks a page or a run: its own thread at the lowest CPU priority, uploads
throttled (slower while a project is launched), backing off when the server
can't be reached.

Settings (environment): DORNA_SYNC=0 keeps chats on this system only;
DORNA_SYNC_EVERY_MIN, DORNA_SYNC_KBPS, DORNA_SYNC_MAX_FILE_MB.
"""
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request

from gui.data_home import data_home, data_path

SYNC_EVERY_S = float(os.environ.get("DORNA_SYNC_EVERY_MIN", "20")) * 60
FIRST_DELAY_S = float(os.environ.get("DORNA_SYNC_FIRST_S", "30"))
KICK_DELAY_S = 2                      # after a turn: the chat is on the server seconds later
KBPS = float(os.environ.get("DORNA_SYNC_KBPS", "512"))       # upload bandwidth
BUSY_KBPS = min(KBPS, 128.0)          # ... while a project is launched
MAX_FILE = int(float(os.environ.get("DORNA_SYNC_MAX_FILE_MB", "100")) * (1 << 20))   # an upload's own limit (gui/ai/uploads.py)
LIST_TTL_S = 15
BACKOFF_MAX_S = 3600
KINDS = ("uploads", "shots")
SKIP_SUFFIX = (".pyc", ".pyo", ".tmp", ".part", ".swp", ".lock")
# the same test the server applies (builder/device_sync.py _SECRET)
SECRET = re.compile(r"(^|/)(\.env(\..*)?|account\.json|\.netrc|id_[a-z0-9]+(\.pub)?|[^/]*\.(pem|p12|pfx))$"
                    r"|(^|/)[^/]*(secret|passw|credential)[^/]*$"
                    r"|(^|/)([^/]*[-_.])?(api[-_]?key|private[-_]?key|access[-_]?key|keys?|tokens?)([-_.][^/]*)?$", re.I)
_SID = re.compile(r"^[0-9a-f]{1,32}$")


def enabled():
    return os.environ.get("DORNA_SYNC", "1").strip() not in ("0", "false", "no", "off")


def unit_id():
    """A stable id for this unit (survives logging in again): a hash of the machine id."""
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(p) as f:
                mid = f.read().strip()
            if mid:
                return hashlib.sha256(("dorna-unit:" + mid).encode()).hexdigest()[:24]
        except OSError:
            pass
    path = data_path("unit_id")
    try:
        with open(path) as f:
            u = f.read().strip()
        if re.fullmatch(r"[0-9a-f]{24}", u):
            return u
    except OSError:
        pass
    u = os.urandom(12).hex()
    try:
        with open(path, "w") as f:
            f.write(u)
    except OSError:
        pass
    return u



def _low_priority():
    """This thread only (Linux: a thread's nice is its own): CPU and disk at the back of the queue."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
    except (AttributeError, OSError):
        pass
    try:                                # IOPRIO_CLASS_IDLE for this thread
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        nr = {"aarch64": 31, "x86_64": 251, "armv7l": 315}.get(os.uname().machine)
        if nr:
            libc.syscall(nr, 1, threading.get_native_id(), 3 << 13)
    except Exception:                   # noqa: BLE001 — best effort
        pass



class HashCache:
    """sha256 by (path, size, mtime_ns), kept in ~/.workspace/sync_cache.json: an unchanged
    file is never read again."""
    def __init__(self):
        self.path = data_path("sync_cache.json")
        try:
            with open(self.path) as f:
                self.d = json.load(f)
        except (OSError, ValueError):
            self.d = {}
        self.used, self.dirty = set(), False

    def get(self, path, st, tail):
        key = f"{path}|{tail}"
        self.used.add(key)
        v = self.d.get(key)
        if v and v[0] == st.st_size and v[1] == st.st_mtime_ns:
            return v[2]
        h = _sha(path, st.st_size - tail if tail else 0)
        if h:
            self.d[key] = [st.st_size, st.st_mtime_ns, h]
            self.dirty = True
        return h

    def save(self):
        if not self.dirty and len(self.used) == len(self.d):
            return
        self.d = {k: v for k, v in self.d.items() if k in self.used}
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.d, f)
            os.replace(tmp, self.path)
        except OSError:
            pass
        self.dirty = False


def _sha(path, offset=0):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            n = 0
            while True:
                b = f.read(256 << 10)
                if not b:
                    break
                h.update(b)
                n += len(b)
                if n >= 8 << 20:        # a pause every 8 MB: the disk stays free for a run
                    time.sleep(0.02)
                    n = 0
    except OSError:
        return None
    return h.hexdigest()


# ── the cache ─────────────────────────────────────────────────────────
def _ai(*parts):
    return os.path.join(data_home(), "ai", *parts)


def session_file(sid):
    return _ai("sessions", f"{sid}.json")


class State:
    """~/.workspace/chat_sync.json: {sent: {sid: digest}, foreign: {sid: unit_name},
    deleting: [sid]} — what reached the server, the chats downloaded from other
    robots (never pushed from here), the deletes still to send."""
    _lock = threading.Lock()

    def __init__(self):
        self.path = data_path("chat_sync.json")

    def read(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        return {"sent": dict(d.get("sent") or {}), "foreign": dict(d.get("foreign") or {}),
                "deleting": list(d.get("deleting") or [])}

    def update(self, fn):
        with self._lock:
            d = self.read()
            fn(d)
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(d, f)
                os.replace(tmp, self.path)
            except OSError:
                pass
            return d


STATE = State()


def own_chats():
    """The chats this system started (or had before chats lived on the server)."""
    foreign = STATE.read()["foreign"]
    try:
        names = os.listdir(_ai("sessions"))
    except OSError:
        return []
    return [n[:-5] for n in sorted(names) if n.endswith(".json") and _SID.match(n[:-5]) and n[:-5] not in foreign]


def foreign_name(sid):
    """The robot a chat in the cache came from, when another system started it; else None."""
    return STATE.read()["foreign"].get(sid)


def chat_refs(sid, cache):
    """(session {h, s, m, _abs}, files [{p, h, s, _abs}]) of one chat, or None."""
    sf = session_file(sid)
    try:
        st = os.stat(sf)
    except OSError:
        return None
    h = cache.get(sf, st, 0)
    if not h:
        return None
    files = []
    for kind in KINDS:
        root = _ai(kind, sid)
        for dirpath, dirs, names in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(dirpath, d)))
            for n in sorted(names):
                ap = os.path.join(dirpath, n)
                rel = f"{kind}/" + os.path.relpath(ap, root).replace(os.sep, "/")
                try:
                    fst = os.lstat(ap)
                except OSError:
                    continue
                if (not os.path.isfile(ap) or os.path.islink(ap) or SECRET.search(rel)
                        or n.endswith(SKIP_SUFFIX) or fst.st_size > MAX_FILE):
                    continue
                fh = cache.get(ap, fst, 0)
                if fh:
                    files.append({"p": rel, "h": fh, "s": fst.st_size, "_abs": ap})
    return {"h": h, "s": st.st_size, "m": st.st_mtime, "_abs": sf}, files


def _digest(session, files):
    return hashlib.sha256(json.dumps([session["h"], [(f["p"], f["h"]) for f in files]]).encode()).hexdigest()[:16]


def remove_local(sid):
    """A chat out of the cache: its file, uploads and pictures."""
    try:
        os.remove(session_file(sid))
    except OSError:
        pass
    for kind in KINDS:
        shutil.rmtree(_ai(kind, sid), ignore_errors=True)

    def drop(d):
        d["sent"].pop(sid, None)
        d["foreign"].pop(sid, None)
    STATE.update(drop)


# ── talking to the server ─────────────────────────────────────────────
def busy():
    """A project is launched on this unit (its runtime is up): sync slower."""
    tools = sys.modules.get("gui.ai.tools")
    orch = getattr(tools, "ORCH", None) if tools else None
    try:
        return bool(orch) and any(orch.is_launched(n) for n in list(orch.workspaces))
    except Exception:                   # noqa: BLE001
        return False


class Offline(Exception):
    pass


class SignedOut(Exception):
    pass


def _call(method, path, token, body=None, timeout=60, content_type="application/json", length=None, raw=False):
    """→ (status, JSON answer — or the bytes when ``raw``). Offline / SignedOut."""
    from gui.account.client import server_url
    req = urllib.request.Request(server_url() + path, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", content_type)
    req.add_header("Authorization", f"Bearer {token}")
    if length is not None:
        req.add_header("Content-Length", str(length))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data, code = r.read(), r.status
    except urllib.error.HTTPError as e:
        data, code = e.read(), e.code
    except OSError as e:
        raise Offline(str(e))
    if code == 401:
        raise SignedOut()
    if raw:
        return code, data
    try:
        return code, json.loads(data.decode() or "null")
    except ValueError:
        return code, None


def _throttled(path, offset, length, stop):
    """The file's bytes in 64 KB pieces, at most KBPS (BUSY_KBPS while a project is launched)."""
    with open(path, "rb") as f:
        f.seek(offset)
        left, t0, sent = length, time.monotonic(), 0
        while left > 0:
            if stop.is_set():
                raise Offline("stopping")
            b = f.read(min(64 << 10, left))
            if not b:
                break
            left -= len(b)
            sent += len(b)
            yield b
            rate = (BUSY_KBPS if busy() else KBPS) * 1024
            ahead = sent / rate - (time.monotonic() - t0)
            if ahead > 0:
                time.sleep(min(ahead, 2.0))


def _token():
    from gui.account.client import account
    tok = account.token() if enabled() else None
    if not tok:
        raise SignedOut()
    return tok


_list = {"at": 0.0, "rows": None, "deleted": []}


def server_chats(force=False):
    """This person's chats on the account (every system): ([{id, unit, unit_name,
    title, project, m, turns}], [deleted sid…]) — or (None, []) when the server
    can't be reached or this system isn't signed in."""
    if not force and _list["rows"] is not None and time.time() - _list["at"] < LIST_TTL_S:
        return _list["rows"], _list["deleted"]
    try:
        code, j = _call("GET", "/s/device/api/chats", _token(), timeout=10)
    except (Offline, SignedOut):
        return None, []
    if code != 200 or not isinstance(j, dict):
        return None, []
    _list.update(at=time.time(), rows=list(j.get("chats") or []), deleted=list(j.get("deleted") or []))
    return _list["rows"], _list["deleted"]


def prune(deleted):
    """Chats deleted on the server (from any robot) leave this cache."""
    for sid in deleted:
        if _SID.match(str(sid)) and os.path.exists(session_file(sid)):
            remove_local(sid)


def download(sid):
    """The chat from the server into the cache → True; False when the server
    doesn't have it (or can't be reached). Its session file is written last, so
    a half download is never opened."""
    if not _SID.match(str(sid or "")):
        return False
    try:
        tok = _token()
        code, rec = _call("GET", f"/s/device/api/chats/{sid}", tok, timeout=20)
        if code != 200 or not isinstance(rec, dict):
            return False

        def fetch(h, dst):
            c, data = _call("GET", f"/s/device/api/chats/blob/{h}", tok, timeout=300, raw=True)
            if c != 200 or hashlib.sha256(data).hexdigest() != h:
                raise Offline(f"{dst}: download failed ({c})")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dst)

        for f in rec.get("files") or []:
            kind, _, rel = str(f.get("p") or "").partition("/")
            parts = rel.split("/")
            if kind not in KINDS or not rel or any(x in ("", ".", "..") for x in parts):
                continue
            fetch(f["h"], _ai(kind, sid, *parts))
        os.makedirs(_ai("sessions"), exist_ok=True)
        fetch(rec["h"], session_file(sid))
    except (Offline, SignedOut, KeyError, OSError):
        return False
    try:
        os.chmod(session_file(sid), 0o600)      # transcripts hold project content and an email: owner-only
    except OSError:
        pass
    mine = rec.get("unit") == unit_id()

    def mark(d):
        if mine:
            d["foreign"].pop(sid, None)
        else:
            d["foreign"][sid] = rec.get("unit_name") or "another system"
        d["sent"][sid] = "downloaded"
    STATE.update(mark)
    return True


def delete(sid):
    """Delete the chat on the server too (every system): now, or on the next pass."""
    STATE.update(lambda d: d["deleting"].append(sid) if sid not in d["deleting"] else None)
    kick()


# ── the background thread ─────────────────────────────────────────────
class Syncer:
    def __init__(self, account):
        self.account = account
        self._lock = threading.Lock()
        self._thread = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._next = 0.0
        self._passing = False
        self._kick_at = None
        self.last = {}                  # the last pass: {at, chats, uploaded, bytes, error}

    def start(self, delay=FIRST_DELAY_S):
        """Start the background thread (once), its first pass after ``delay`` s."""
        if not enabled():
            return
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._next = time.time() + delay
            self._thread = threading.Thread(target=self._loop, name="account-sync", daemon=True)
            self._thread.start()

    def kick(self, delay=KICK_DELAY_S):
        """A chat changed: a pass soon (never sooner than ``delay`` s from now)."""
        if not enabled() or not self.account.logged_in():
            return
        self.start(delay)
        with self._lock:
            at = time.time() + delay
            self._kick_at = at if self._passing else None
            self._next = min(self._next, at) if self._next > time.time() else at
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def _loop(self):
        _low_priority()
        backoff = 60.0
        while not self._stop.is_set():
            wait = self._next - time.time()
            if wait > 0:
                self._wake.wait(min(wait, 60))
                self._wake.clear()
                continue
            token = self.account.token()
            if not token:
                return
            try:
                self._passing = True
                self.sync_once(token)
                backoff = 60.0
                with self._lock:        # a turn during the pass: another one soon
                    self._next = min(time.time() + SYNC_EVERY_S, self._kick_at or float("inf"))
                    self._kick_at = None
            except SignedOut:
                self.account.invalidate(token)
                continue                # a newer token carries on, none ends it above
            except Exception as e:      # noqa: BLE001 — offline / server trouble: later, less often
                self.last = {"at": time.time(), "error": str(e)[:200]}
                self._next = time.time() + backoff
                backoff = min(backoff * 2, BACKOFF_MAX_S)
            finally:
                self._passing = False

    def sync_once(self, token):
        """One pass: the deletes, then every chat of this system's changed since it
        was last sent → {chats, uploaded, bytes}. Raises Offline / SignedOut."""
        stats = {"at": time.time(), "chats": 0, "uploaded": 0, "bytes": 0, "error": None}
        for sid in STATE.read()["deleting"]:
            code, _ = _call("DELETE", f"/s/device/api/chats/{sid}", token, timeout=30)
            if code in (200, 404):
                STATE.update(lambda d: d["deleting"].remove(sid) if sid in d["deleting"] else None)
        cache, unit, sent = HashCache(), unit_id(), STATE.read()["sent"]
        try:
            for sid in own_chats():
                if self._stop.is_set():
                    break
                refs = chat_refs(sid, cache)
                if refs is None:
                    continue
                session, files = refs
                dg = _digest(session, files)
                if sent.get(sid) == dg:
                    continue
                self._send(token, unit, sid, session, files, dg, stats)
        finally:
            cache.save()
        _list["at"] = 0.0               # the next list asks the server again
        self.last = stats
        return stats

    def _send(self, token, unit, sid, session, files, dg, stats):
        body = {"unit": unit, "session": {k: session[k] for k in ("h", "s", "m")},
                "files": [{k: f[k] for k in ("p", "h", "s")} for f in files]}
        code, j = _call("POST", f"/s/device/api/chats/{sid}", token, json.dumps(body).encode(), timeout=60)
        if code == 410:                 # deleted from another system
            remove_local(sid)
            return
        if code == 409:                 # another system's chat (this cache lost its note): never pushed from here
            STATE.update(lambda d: d["foreign"].setdefault(sid, "another system"))
            return
        if code != 200 or not isinstance(j, dict):
            raise Offline(f"chat {sid}: server answered {code}")
        need, done, ok = set(j.get("need") or []), set(), True
        for f in [session, *files]:
            h = f["h"]
            if h not in need or h in done:
                continue
            done.add(h)
            try:
                gen = _throttled(f["_abs"], 0, f["s"], self._stop)
                code, _ = _call("POST", f"/s/device/api/sync/blob/{h}", token, gen,
                                timeout=max(60, f["s"] / max(BUSY_KBPS * 1024, 1) * 2),
                                content_type="application/octet-stream", length=f["s"])
            except FileNotFoundError:
                ok = False              # gone since it was read: the next pass has it right
                continue
            if code == 200:
                stats["uploaded"] += 1
                stats["bytes"] += f["s"]
            elif code == 507:
                raise Offline("the server's storage for this account is full")
            else:
                ok = False              # changed since it was read: sent again next pass
        stats["chats"] += 1
        if ok:
            STATE.update(lambda d: d["sent"].__setitem__(sid, dg))


_syncer = None


def syncer():
    global _syncer
    if _syncer is None:
        from gui.account.client import account
        _syncer = Syncer(account)
    return _syncer


def kick():
    """Call after an AI turn: the chat goes to the server in a few seconds (no-op when offline)."""
    try:
        syncer().kick()
    except Exception:                   # noqa: BLE001 — never break the caller
        pass
