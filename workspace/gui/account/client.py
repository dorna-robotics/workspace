"""This system's Dorna account: the system IS the account — no sign-in.

The system makes a secret key once (``~/.workspace/system.json``, mode 600)
and registers with it whenever it has no token and the account server
(``DORNA_ACCOUNT_SERVER``) can be reached. The server answers with the
system's public ID (``sys-xxxxxxxx``) and a token. The name the user gives
the system (Settings, System) is kept beside the key and stays here. Offline everything local keeps working with the
components it last got; online adds GitHub versions, new components and
the Dorna AI backend.

    register()     → POST /s/device/register     {token, system: {id, name}, account}
    status()       → GET  /s/device/api/me       (cached ~30 s)
    components()   → GET  /s/device/api/components (cached; offline → last copy)
    report_projects() → POST /s/device/api/projects (after login, then at most
                     every ~5 min on a status refresh, in its own thread; silent)

The AI chats (~/.workspace/ai) are copied to the server for the Dorna
team by sync.py (its own thread, started here); the projects go to their
own GitHub repositories (gui/orchestrator/github.py), not to the server.

The token lives in ``~/.workspace/account.json`` (mode 600) and is never
handed to a page: only this module and the AI client read it. Everything
here is synchronous (urllib) — handlers call it off the IOLoop.
"""
import base64
import hashlib
import io
import json
import os
import re
import socket
import stat
import threading
import time
import urllib.error
import urllib.request

from gui.data_home import data_path

DEFAULT_SERVER = "https://builder.developmenttest.online"
STATUS_TTL_S = 30          # /api/me is asked at most this often
COMPONENTS_TTL_S = 300
HTTP_TIMEOUT_S = 8
PROJECTS_EVERY_S = 300     # the project list goes to the server at most this often
PROJECTS_SAME_S = 3600     # ... and an unchanged one only this often
THUMB_MAX = 60 * 1024      # the server's cap on a project picture


def server_url() -> str:
    return (os.environ.get("DORNA_ACCOUNT_SERVER") or DEFAULT_SERVER).rstrip("/")


class AccountError(Exception):
    pass


def _links(j):
    """The account's linked GitHub accounts from the server's answer: [{login, can_edit, mine}]."""
    out = []
    for x in j.get("github_links") or ([{"login": j["github"], "can_edit": True, "mine": True}] if j.get("github") else []):
        if isinstance(x, dict) and x.get("login"):
            out.append({"login": str(x["login"]), "can_edit": bool(x.get("can_edit")), "mine": bool(x.get("mine"))})
    return out


def _http(method, path, body=None, token=None, timeout=HTTP_TIMEOUT_S):
    """(status, json-or-None). Raises OSError when the server can't be reached."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(server_url() + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, code = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(), e.code
    try:
        return code, json.loads(raw.decode() or "null")
    except ValueError:
        return code, None


REGISTER_EVERY_S = 60     # offline / unregistered: try the server at most this often


class Account:
    def __init__(self):
        self._lock = threading.Lock()
        self._registered_try = 0.0     # the last register attempt
        self._registering = False
        self._status = None            # last /api/me answer, and when
        self._status_at = 0.0
        self._components = None
        self._components_at = 0.0
        self._reported_at = 0.0        # the project list: when last sent, its hash, a run in flight
        self._reported_hash = None
        self._reported_sent = 0.0
        self._reporting = False
        self._refreshing = False       # a background status refresh in flight
        self._thumbs = {}              # thumb path → (mtime, size, base64 or None)

    # ── the stored token ─────────────────────────────────────────────
    @property
    def path(self):
        return data_path("account.json")

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if d.get("token") else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _chown(path):
        try:                            # a sudo-run server: the file stays the user's
            pw = __import__("gui.data_home", fromlist=["_invoker"])._invoker()[1]
            if pw and os.geteuid() == 0:
                os.chown(path, pw.pw_uid, pw.pw_gid)
        except Exception:
            pass

    def _save(self, d):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        try:                            # a sudo-run server: the file stays the user's
            pw = __import__("gui.data_home", fromlist=["_invoker"])._invoker()[1]
            if pw and os.geteuid() == 0:
                os.chown(self.path, pw.pw_uid, pw.pw_gid)
        except Exception:
            pass

    def _forget(self):
        try:
            os.remove(self.path)
        except OSError:
            pass
        self._status, self._status_at = None, 0.0
        self._components, self._components_at = None, 0.0
        self._reported_at, self._reported_hash, self._reported_sent = 0.0, None, 0.0
        try:
            os.remove(data_path("account_components.json"))
        except OSError:
            pass

    def token(self):
        d = self._load()
        return d["token"] if d else None

    def logged_in(self) -> bool:
        """A token is stored (fast: no network). The server may still have
        revoked it — status() finds that out and logs the unit out."""
        return self._load() is not None

    def invalidate(self, token):
        """The server refused this token: forgotten, unless a newer one took its place."""
        with self._lock:
            if self.token() == token:
                self._forget()

    # ── the system (no login) ────────────────────────────────────────
    def secret(self):
        """This system's secret key: made once, kept across restarts. It is the
        system — never shown, never sent anywhere but the register call."""
        d = self._load_system()
        k = d.get("secret")
        if isinstance(k, str) and len(k) >= 32:
            return k
        import secrets as _secrets
        k = _secrets.token_urlsafe(32)
        self._save_system({**d, "secret": k, "at": time.time()})
        return k

    @staticmethod
    def _load_system():
        """system.json, what this system keeps about itself: {secret, at, name?}."""
        try:
            with open(data_path("system.json")) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_system(self, d):
        path = data_path("system.json")
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
            f.flush()
            os.fsync(f.fileno())         # losing this file would make it a new system
        os.replace(path + ".tmp", path)
        self._chown(path)

    def rename(self, name):
        """The name the user gives this system, shown on its own pages only (blank: it
        shows its ID) → the system. The account and GitHub know the system by its ID."""
        name = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(name or ""))).strip()[:40]
        self.secret()                    # the file holds the key first
        with self._lock:
            self._save_system({**self._load_system(), "name": name})
        return self.system()

    def register(self, force=False):
        """Check this system in with the account server → True once a token is stored.
        Throttled (REGISTER_EVERY_S) unless force; never raises. A token from the old
        email sign-in goes along once, so its account carries over to the system."""
        with self._lock:
            if self._registering or (not force and time.time() - self._registered_try < REGISTER_EVERY_S):
                return self._load() is not None
            self._registering, self._registered_try = True, time.time()
        try:
            prev = self._load()
            try:
                code, j = _http("POST", "/s/device/register", {"secret": self.secret(), "hostname": socket.gethostname()},
                                token=(prev or {}).get("token"), timeout=10)
            except OSError:
                return prev is not None
            if code != 200 or not isinstance(j, dict) or not j.get("token"):
                return prev is not None
            self._adopt(j)
            return True
        finally:
            with self._lock:
                self._registering = False

    def register_soon(self):
        """register() in a background thread when due (never blocks a page). A system that
        has its token keeps it: a new one would revoke the one its pages are using."""
        if ((self._load() or {}).get("system") or {}).get("id"):
            return
        with self._lock:
            if self._registering or time.time() - self._registered_try < REGISTER_EVERY_S:
                return
        threading.Thread(target=self.register, name="account-register", daemon=True).start()

    def _adopt(self, j):
        """The server's token for this system → stored."""
        with self._lock:
            self._forget()
            self._save({"token": j["token"], "account": j.get("account"), "system": j.get("system") or {},
                        "is_admin": bool(j.get("is_admin")), "server": server_url(), "at": time.time()})
        self.report_projects_soon()      # outside the lock: it takes it
        try:                             # projects GitHub has nothing for: their first version
            from gui.orchestrator import github  # where installed; works without it
        except ImportError:
            github = None
        if github is not None:
            github.kick()

    def system(self, known=None):
        """{id, name}: the ID is the account server's (None before it was ever reached),
        the name is the user's (rename; None: pages show the ID)."""
        sy = known or (self._load() or {}).get("system") or {}
        return {"id": sy.get("id"), "name": self._load_system().get("name") or None}

    def github_link(self, cmd, link=None, login=None):
        """The account's GitHub accounts (Settings → Account): cmd "start" → {ok, user_code,
        verify_url, link, interval} (the code is entered on GitHub's page) or {ok, auth_url};
        "poll" {link} → {ok, status, login?, github_links?}; "unlink" {login} → {ok, github_links}."""
        d = self._load()
        if not d:
            return {"ok": False, "error": "not logged in"}
        if cmd not in ("start", "poll", "unlink"):
            return {"ok": False, "error": "bad request"}
        try:
            code, j = _http("POST", "/s/device/api/github/link",
                            {"cmd": cmd, "link": str(link or ""), "login": str(login or "")},
                            token=d["token"], timeout=20)
        except OSError:
            return {"ok": False, "error": "Couldn't reach the Dorna server — check this system's internet connection."}
        j = j if isinstance(j, dict) else {}
        if code != 200:
            return {"ok": False, "error": j.get("error") or f"The Dorna server answered {code}."}
        if "github_links" in j:
            with self._lock:
                if self._status:
                    self._status.update(github=j.get("github") or None, github_links=_links(j))
        return {"ok": True, **j, "github_links": _links(j)} if "github_links" in j else {"ok": True, **j}

    # ── status ───────────────────────────────────────────────────────
    def status(self, force=False):
        """The account's status, with this system's ID and name (_server_status has the rest)."""
        st = self._server_status(force)
        return {**st, "system": self.system(st.get("system"))}

    def _server_status(self, force):
        """What the account server says. Fresh within STATUS_TTL_S; once older, the last
        one is answered at once and a single background call refreshes it (a page
        never waits on the account server); force (and the first call) ask now."""
        d = self._load()
        base = {"server": server_url()}
        if not d:
            self.register_soon()
            return {**base, "logged_in": False}
        with self._lock:
            if not force and self._status:
                if time.time() - self._status_at >= STATUS_TTL_S and not self._refreshing:
                    self._refreshing = True
                    threading.Thread(target=self._refresh_bg, name="account-status", daemon=True).start()
                return dict(self._status)
        return self._refresh(d, base)

    def _refresh_bg(self):
        try:
            d = self._load()
            if d:
                self._refresh(d, {"server": server_url()})
        except Exception:               # noqa: BLE001 — the next stale read tries again
            pass
        finally:
            with self._lock:
                self._refreshing = False

    def _refresh(self, d, base):
        try:
            code, j = _http("GET", "/s/device/api/me", token=d["token"], timeout=5)
        except OSError:
            # a token but no server: still logged in (the last known identity)
            st = {**base, "logged_in": True, "reachable": False, "account": d.get("account"),
                  "system": d.get("system") or {}, "is_admin": bool(d.get("is_admin"))}
            if self._status and self._status.get("usage"):
                st["usage"] = self._status["usage"]
            with self._lock:
                self._status, self._status_at = st, time.time() - STATUS_TTL_S + 5   # retry soon
            return dict(st)
        if code == 401:                 # revoked: the same secret checks in again for a new one
            self.invalidate(d["token"])
            new = self._load() if self.register() else None
            if new:
                return self._refresh(new, base)
            return {**base, "logged_in": False, "revoked": True, "system": d.get("system") or {}}
        if code != 200 or not isinstance(j, dict):
            st = {**base, "logged_in": True, "reachable": False, "account": d.get("account"),
                  "system": d.get("system") or {}, "is_admin": bool(d.get("is_admin"))}
            if self._status and self._status.get("usage"):
                st["usage"] = self._status["usage"]
            with self._lock:            # a server error: ask again in ~5 s, not on every call
                self._status, self._status_at = st, time.time() - STATUS_TTL_S + 5
            return dict(st)
        usage = j.get("usage") or {}
        sysinfo = j.get("system") or d.get("system") or {}
        if sysinfo != d.get("system"):  # kept for offline
            with self._lock:
                if self.token() == d["token"]:
                    self._save({**d, "system": sysinfo})
        st = {**base, "logged_in": True, "reachable": True, "system": sysinfo,
              "github": j.get("github") or None, "github_links": _links(j),
              "account": j.get("account") or d.get("account"), "is_admin": bool(j.get("is_admin")),
              "ai_coauthor": j.get("ai_coauthor") or None,
              "usage": {"unlimited": bool(usage.get("unlimited")),
                        "percent": max(0.0, min(100.0, float(usage.get("percent") or 0)))}}
        if st["is_admin"]:              # admins (Dorna staff) may see the credits; customers never do
            for k in ("credits_left", "credits_granted"):
                if k in usage:
                    st["usage"][k] = usage[k]
        with self._lock:
            self._status, self._status_at = st, time.time()
        self.report_projects_soon()
        return dict(st)

    # ── the account's components ─────────────────────────────────────
    def components(self, force=False):
        """{all, types, library} — what this account may place. Offline → the
        last copy; logged out → nothing."""
        d = self._load()
        if not d:
            return {"all": False, "types": [], "library": []}
        with self._lock:
            if not force and self._components and time.time() - self._components_at < COMPONENTS_TTL_S:
                return self._components
        cache = data_path("account_components.json")
        try:
            code, j = _http("GET", "/s/device/api/components", token=d["token"], timeout=6)
        except OSError:
            code, j = None, None
        if code == 401:
            self.invalidate(d["token"])
            return {"all": False, "types": [], "library": []}
        if code == 200 and isinstance(j, dict):
            comp = {"all": bool(j.get("all")), "types": list(j.get("types") or []),
                    "library": list(j.get("library") or [])}
            try:
                with open(cache, "w") as f:
                    json.dump(comp, f)
            except OSError:
                pass
        else:
            try:
                with open(cache) as f:
                    comp = json.load(f)
                comp["offline"] = True
            except (OSError, ValueError):
                comp = {"all": False, "types": [], "library": [], "offline": True}
        with self._lock:
            self._components, self._components_at = comp, time.time()
        return comp

    def allowed_types(self):
        """None = every type (an admin's account); else the set of component
        types this account was given. Logged out → an empty set."""
        if not self.logged_in():
            return set()
        c = self.components()
        if c.get("all"):
            return None
        return set(c.get("types") or []) | {p.get("type") for p in c.get("library") or [] if p.get("type")}

    # ── the project list (the admins' view of this account) ──────────
    def report_projects_soon(self):
        """Send the project list in a background thread when it is due. Never blocks.
        Also makes sure the file sync (sync.py) is running."""
        from gui.account.sync import syncer
        syncer().start()
        with self._lock:
            if self._reporting or time.time() - self._reported_at < PROJECTS_EVERY_S:
                return
            self._reporting = True
        threading.Thread(target=self._report, name="account-projects", daemon=True).start()

    def _report(self):
        try:
            self.report_projects()
        except Exception:               # noqa: BLE001 — failures are silent; the next refresh tries again
            pass
        finally:
            with self._lock:
                self._reporting = False

    def report_projects(self):
        """POST this unit's projects to the account server: [{name, title, core,
        updated, git_remote, thumb}]. An unchanged list goes at most hourly."""
        d = self._load()
        if not d:
            return
        with self._lock:
            self._reported_at = time.time()
        projects = local_projects(self._thumbs)
        h = hashlib.sha256(json.dumps(projects, sort_keys=True).encode()).hexdigest()
        if h == self._reported_hash and time.time() - self._reported_sent < PROJECTS_SAME_S:
            return
        code, _ = _http("POST", "/s/device/api/projects", {"projects": projects}, token=d["token"], timeout=20)
        if code == 200:
            self._reported_hash, self._reported_sent = h, time.time()


def _registry_path():
    try:
        from gui.orchestrator.orchestrator import REG_PATH
        return REG_PATH
    except Exception:                   # noqa: BLE001 — standalone tests
        return os.environ.get("ORCH_REG_PATH", data_path("registry.json"))


def _core_of(folder):
    try:
        with open(os.path.join(folder, "launch.yaml"), errors="ignore") as f:
            text = "\n".join(line.split("#", 1)[0] for line in f.read(65536).splitlines())   # not the comments
    except OSError:
        return ""
    m = re.search(r"\bcore_[0-9a-z]+", text)
    return m.group(0) if m else ""


def _git_remote(folder):
    """origin's URL from .git/config, without any user:token@ in it."""
    try:
        with open(os.path.join(folder, ".git", "config"), errors="ignore") as f:
            text = f.read(65536)
    except OSError:
        return ""
    m = re.search(r'\[remote "origin"\][^\[]*?\burl\s*=\s*(\S+)', text)
    return re.sub(r"//[^/@]*@", "//", m.group(1)) if m else ""


def _thumb(folder, cache):
    """The project's .workspace/thumb.png as base64 ≤ THUMB_MAX: as it is when
    small enough, else a smaller JPEG (PIL), else none. Cached by mtime."""
    path = os.path.join(folder, ".workspace", "thumb.png")
    try:
        if os.path.islink(os.path.dirname(path)):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > 8 * 1024 * 1024:
            return None
        key = (st.st_mtime, st.st_size)
        if path in cache and cache[path][0] == key:
            return cache[path][1]
        raw = f.read()
    out = None
    if len(raw) <= THUMB_MAX:
        out = raw
    else:
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            for width, quality in ((480, 75), (360, 70), (240, 60)):
                small = im.copy()
                small.thumbnail((width, width))
                buf = io.BytesIO()
                small.save(buf, "JPEG", quality=quality)
                if buf.tell() <= THUMB_MAX:
                    out = buf.getvalue()
                    break
        except Exception:               # noqa: BLE001 — no PIL, or not an image: no picture
            out = None
    b64 = base64.b64encode(out).decode() if out else None
    cache[path] = (key, b64)
    return b64


def local_projects(thumb_cache=None):
    """This unit's projects (the orchestrator's registry)."""
    try:
        with open(_registry_path(), encoding="utf-8") as f:
            cards = json.load(f).get("workspaces") or []
    except (OSError, ValueError, AttributeError):
        return []
    cache = {} if thumb_cache is None else thumb_cache
    out = []
    for c in cards if isinstance(cards, list) else []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        row = {"name": str(c["name"]), "title": str(c.get("label") or "")}
        folder = os.path.dirname(c.get("path_to_file") or "")
        if folder and not c.get("node_url") and os.path.isdir(folder):
            times = [os.path.getmtime(p) for p in (c["path_to_file"], os.path.join(folder, "launch.yaml"))
                     if os.path.isfile(p)]
            row.update(core=_core_of(folder), updated=max(times) if times else None,
                       git_remote=_git_remote(folder))
            t = _thumb(folder, cache)
            if t:
                row["thumb"] = t
        out.append(row)
    return out


account = Account()
