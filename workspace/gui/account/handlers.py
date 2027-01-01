"""The system's local account routes (/account/api/*) and the gate for what
needs the Dorna server. The system is the account: no sign-in.

    GET  /account/api/status        {logged_in, system: {id, name}, is_admin?, usage?, server, reachable?,
                                    machine: {address, uptime_s, disk_free, disk_total}}
                                    (logged_in: the system has its token from the server)
    GET  /account/api/components    {all, types, library}
    POST /account/api/github        GitHub links: start / poll / unlink

``login_required`` wraps a handler method: 401 until the system has reached
the Dorna server once (what needs it: GitHub, new components, Dorna AI).
"""
import functools
import hmac
import inspect
import json
import os
from urllib.parse import urlsplit

import tornado.ioloop
import tornado.web

from gui.orchestrator.system import machine

from .client import account


def _deny(handler):
    handler.set_status(401)
    handler.set_header("Content-Type", "application/json")
    handler.write({"error": "this system hasn't reached the Dorna server yet"})


def login_required(method):
    if inspect.iscoroutinefunction(method):
        @functools.wraps(method)
        async def wrapper(self, *a, **kw):
            if not account.logged_in():
                return _deny(self)
            return await method(self, *a, **kw)
    else:
        @functools.wraps(method)
        def wrapper(self, *a, **kw):
            if not account.logged_in():
                return _deny(self)
            return method(self, *a, **kw)
    return wrapper


def _orch_token():
    try:
        from gui.orchestrator.orchestrator import ORCH_TOKEN
    except Exception:                       # noqa: BLE001 — standalone tests
        ORCH_TOKEN = os.environ.get("ORCH_TOKEN", "").strip()
    return ORCH_TOKEN


def token_ok(handler):
    """True when ORCH_TOKEN is unset, or the caller sent a matching X-Orch-Token
    (the same rule as the orchestrator's write routes)."""
    want = _orch_token()
    if not want:
        return True
    got = handler.request.headers.get("X-Orch-Token", "")
    return hmac.compare_digest(got.encode(), want.encode())


def same_origin(handler):
    """A cross-site page must not reach these routes: an Origin header, when
    present, must name this host."""
    origin = handler.request.headers.get("Origin")
    if not origin:
        return True
    try:
        o = urlsplit(origin)
    except ValueError:
        return False
    return bool(o.netloc) and o.netloc.lower() == (handler.request.host or "").lower()


def guard_post(handler, need_token=True):
    """Every POST under /account/api and /ai/api: JSON only (a text/plain POST
    needs no CORS preflight), same origin, and the orchestrator token when on.
    Raises HTTPError; returns None when the request may go on."""
    ctype = (handler.request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise tornado.web.HTTPError(415, "Content-Type must be application/json")
    if not same_origin(handler):
        raise tornado.web.HTTPError(403, "cross-origin request refused")
    if need_token and not token_ok(handler):
        raise tornado.web.HTTPError(403, "orchestrator token required")


async def _off_loop(fn, *a):
    return await tornado.ioloop.IOLoop.current().run_in_executor(None, fn, *a)


class _JsonHandler(tornado.web.RequestHandler):
    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")

    def prepare(self):
        if self.request.method == "POST":
            guard_post(self)
        elif not same_origin(self):
            raise tornado.web.HTTPError(403, "cross-origin request refused")

    def write_error(self, status_code, **kwargs):
        reason = self._reason
        exc = kwargs.get("exc_info")
        if exc and isinstance(exc[1], tornado.web.HTTPError) and exc[1].log_message:
            reason = exc[1].log_message
        self.set_header("Content-Type", "application/json")
        self.finish({"error": reason})

    def body(self):
        try:
            d = json.loads(self.request.body or b"{}") or {}
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}


class StatusHandler(_JsonHandler):
    async def get(self):
        force = self.get_argument("refresh", "") in ("1", "true")
        st = await _off_loop(account.status, force)
        self.write({**st, "machine": machine()})


class GitHubLinkHandler(_JsonHandler):
    """POST {cmd: start | poll | unlink, link?, login?} → the account's GitHub
    accounts, from Settings → Account."""
    @login_required
    async def post(self):
        b = self.body()
        self.write(await _off_loop(account.github_link, str(b.get("cmd") or ""), b.get("link"), b.get("login")))


class SystemHandler(_JsonHandler):
    """POST {name} → the system renamed, from Settings → System (blank: it shows its ID)."""
    async def post(self):
        self.write({"ok": True, "system": await _off_loop(account.rename, self.body().get("name"))})


class ComponentsHandler(_JsonHandler):
    @login_required
    async def get(self):
        self.write(await _off_loop(account.components, self.get_argument("refresh", "") in ("1", "true")))


def routes():
    if account.logged_in():             # the system has its token: the file sync runs from now
        from .sync import syncer
        syncer().start()
    account.register_soon()             # no sign-in: the system checks itself in (background, when online)
    return [
        (r"/account/api/status", StatusHandler),
        (r"/account/api/system", SystemHandler),
        (r"/account/api/github", GitHubLinkHandler),
        (r"/account/api/components", ComponentsHandler),
    ]
