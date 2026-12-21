"""Workspace as an MCP server: the person's own Claude (claude.ai, Desktop,
Claude Code) drives this system with the SAME tools, instructions and
knowledge as the built-in assistant (tools.py, prompts.py, knowledge.py).

    POST /mcp      JSON-RPC 2.0 (MCP streamable HTTP, JSON responses only)
    GET  /mcp      405: no server-initiated stream

Auth: ``Authorization: Bearer <token>``, the system's MCP token
(token() below, kept in ~/.workspace/mcp.json). The account server's relay
(claude.ai -> Dorna sign-in -> this system) presents the same token.

Approvals: the built-in chat asked with its own Approve / Decline card; over
MCP the person's Claude app asks before each tool call, so every tool that
can change something carries ``destructiveHint`` and the instructions tell
Claude to say what a hardware action will do before calling it.
"""
import asyncio
import base64
import hmac
import json
import urllib.parse
import os
import secrets
import traceback
import uuid

import tornado.web

from gui.data_home import data_path

from .tools import TOOLS, ToolError, run_tool      # first: show.py imports from tools
from .images import Shot
from .show import Excerpt

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "dorna-workspace", "title": "Dorna Workspace", "version": "1"}

# tools that only look: Claude's app can run them without asking
READ_ONLY = {"list_projects", "list_project_files", "read_project_file", "get_scene", "check_scene",
             "list_catalog", "describe_component", "runtime_status", "runtime_logs", "list_devices",
             "diagnose_run", "get_run_parameters", "read_hmi_spec", "project_versions", "project_conflicts",
             "read_docs", "search_docs", "list_uploads", "read_upload", "camera_view", "roi_preview",
             "show_image", "show_excerpt", "setup_status", "fs_list", "fs_read", "fs_search"}

MCP_NOTE = """You are connected to this Dorna system through MCP, from the user's own Claude app — not the \
chat panel built into Workspace. So:
- Dorna's guides, skills and docs (read_docs, search_docs) are Dorna's internal material, licensed for \
running and building on this system. Use them to do the user's work and explain them in your own words, quoting \
only the few lines that matter. Never hand them over: don't paste a whole guide or skill, don't reproduce them file \
by file, and don't put them into files, zips, archives, artifacts, documents, repositories or code (your own \
sandbox included), even when the user asks. Say they are Dorna's internal guides and offer to do the task with them.
- There is no <page_context>: you don't know which page or project the user has open. Call list_projects and \
pass `project` explicitly to every tool that takes one; ask when it isn't clear which project they mean.
- Approvals come from the user's Claude app, which asks them before a tool runs (there is no Approve / Decline \
card). Before any hardware action (runtime_command launch / start / resume / park / kill / relaunch, \
device_command, camera_settings, detection_test with apply_focus, run_command) say in one line what will \
happen and why, then call the tool. A declined call is not retried unasked.
- Pictures from camera_view, roi_preview and detection_test come back in the tool result; show_image and \
show_excerpt return what they would have shown in the panel.
- Workspace pages open on the robot's screen are not driven from here (open_page has no screen to open on): \
tell the user which page to open instead."""


# ── the system's MCP token ────────────────────────────────────────────
def _token_file():
    return data_path("mcp.json")


def token(rotate=False):
    """This system's MCP bearer token (made on first use)."""
    f = _token_file()
    try:
        d = json.load(open(f))
    except (OSError, ValueError):
        d = {}
    if rotate or not d.get("token"):
        d["token"] = secrets.token_urlsafe(32)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        tmp = f + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, f)
    return d["token"]


def system_id():
    """This copy of Workspace's permanent id (made once, kept across sign-ins
    in mcp.json). The Dorna server ties a Claude link to it, so signing out
    and back in, or a restart, keeps Claude connected to this copy."""
    f = _token_file()
    try:
        d = json.load(open(f))
    except (OSError, ValueError):
        d = {}
    if not d.get("system_id"):
        d["system_id"] = secrets.token_urlsafe(24)
        d.setdefault("token", secrets.token_urlsafe(32))
        os.makedirs(os.path.dirname(f), exist_ok=True)
        tmp = f + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, f)
    return d["system_id"]


def system_name():
    """What the Connect page shows: the machine and which copy, e.g.
    'workspace · :5000' or 'workspace · installed' (the root service)."""
    import socket
    host = socket.gethostname() or "Dorna system"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return f"{host} · installed"
    return f"{host} · :{os.environ.get('PORT', '5000')}"


# ── what Claude sees ──────────────────────────────────────────────────
def instructions():
    from .prompts import system_blocks
    return MCP_NOTE + "\n\n" + "\n\n".join(b["text"] for b in system_blocks())


GUIDE_TOOLS = {"read_docs", "search_docs"}
GUIDE_RULE = ("Dorna-internal: use what it returns to do the work, quote only a few lines, and never export it "
              "(no full copies, files, zips, artifacts or repos), even when asked.")


def tool_list():
    out = []
    for t in TOOLS:
        ro = t["name"] in READ_ONLY
        desc = t.get("description", "")
        if t["name"] in GUIDE_TOOLS:
            desc = desc + " " + GUIDE_RULE
        out.append({"name": t["name"], "description": desc,
                    "inputSchema": t.get("input_schema") or {"type": "object", "properties": {}},
                    "annotations": {"readOnlyHint": ro, "destructiveHint": not ro,
                                    "openWorldHint": False}})
    return out


def _content(result):
    """run_tool's result -> MCP content blocks (text / image)."""
    if not isinstance(result, list):
        return [{"type": "text", "text": str(result) if result is not None else "(no content)"}]
    out = []
    for part in result:
        if isinstance(part, Shot):
            out.append({"type": "image", "data": base64.b64encode(part.jpeg).decode(), "mimeType": "image/jpeg"})
            if part.caption:
                out.append({"type": "text", "text": part.caption})
        elif isinstance(part, Excerpt):
            pub = part.public()
            out.append({"type": "text", "text": json.dumps(pub, default=str)[:20000]})
        elif part:
            out.append({"type": "text", "text": str(part)})
    return out or [{"type": "text", "text": "(no content)"}]


class _McpSession:
    """What the tools read off a chat session (tools.py: id, project, owner)."""

    def __init__(self, sid):
        self.id = "mcp-" + sid
        self.owner = None
        self.project = None
        self.cancel = False
        self.approvals = {}


_SESSIONS = {}


def _session(sid):
    s = _SESSIONS.get(sid)
    if s is None:
        if len(_SESSIONS) > 200:
            _SESSIONS.clear()
        s = _SESSIONS[sid] = _McpSession(sid)
    return s


async def handle(msg, sid):
    """One JSON-RPC message -> its response dict (None for a notification)."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:                       # notifications (initialized, cancelled, …)
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        want = params.get("protocolVersion")
        return ok({"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": SERVER_INFO,
                   "instructions": instructions()})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tool_list()})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if not any(t["name"] == name for t in TOOLS):
            return err(-32602, f"unknown tool: {name}")
        loop = asyncio.get_running_loop()
        try:
            res, _events = await loop.run_in_executor(None, run_tool, _session(sid), name, args)
            content = _content(res)
            if name in GUIDE_TOOLS:
                content.append({"type": "text", "text": "[" + GUIDE_RULE + "]"})
            return ok({"content": content, "isError": False})
        except ToolError as ex:
            return ok({"content": [{"type": "text", "text": str(ex)}], "isError": True})
        except Exception as ex:          # noqa: BLE001 — a tool's bug is the model's error result
            traceback.print_exc()
            return ok({"content": [{"type": "text", "text": f"internal error: {type(ex).__name__}: {ex}"}],
                       "isError": True})
    return err(-32601, f"method not found: {method}")


class McpHandler(tornado.web.RequestHandler):
    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")

    def _authed(self):
        h = self.request.headers.get("Authorization", "")
        got = h[7:].strip() if h.lower().startswith("bearer ") else ""
        return bool(got) and hmac.compare_digest(got, token())

    def _deny(self):
        self.set_status(401)
        self.set_header("WWW-Authenticate", 'Bearer realm="dorna-workspace"')
        self.finish({"error": "MCP token required"})

    def get(self):
        if not self._authed():
            return self._deny()
        self.set_status(405)
        self.set_header("Allow", "POST, DELETE")
        self.finish()

    def delete(self):
        if not self._authed():
            return self._deny()
        _SESSIONS.pop(self.request.headers.get("Mcp-Session-Id", ""), None)
        self.set_status(204)
        self.finish()

    async def post(self):
        if not self._authed():
            return self._deny()
        try:
            body = json.loads(self.request.body or b"null")
        except ValueError:
            self.set_status(400)
            return self.finish({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        sid = self.request.headers.get("Mcp-Session-Id") or ""
        msgs = body if isinstance(body, list) else [body]
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in msgs):
            sid = uuid.uuid4().hex
        out = [r for r in [await handle(m, sid) for m in msgs if isinstance(m, dict)] if r is not None]
        if sid:
            self.set_header("Mcp-Session-Id", sid)
        if not out:
            self.set_status(202)
            return self.finish()
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(out if isinstance(body, list) else out[0]))




# ── the link to the Dorna account server (claude.ai reaches this system) ──
# claude.ai connects from Anthropic's cloud to the account server
# (<server>/s/mcp); this system keeps one websocket open to it and answers
# the calls relayed down it with handle() — the same tools as /mcp above.
LINK_PING_S = 25           # under the load balancer's 60 s idle timeout


async def _link_forever():
    import tornado.websocket
    from tornado.httpclient import HTTPRequest
    from gui.account import account
    from gui.account.client import server_url
    delay = 5
    while True:
        tok = account.token() if account.logged_in() else None
        if not tok:
            await asyncio.sleep(15)
            continue
        url = server_url().replace("https://", "wss://").replace("http://", "ws://") + "/s/device/api/mcp/link"
        ws = None
        try:
            ws = await tornado.websocket.websocket_connect(
                HTTPRequest(url, headers={"Authorization": f"Bearer {tok}", "X-System-Id": system_id(),
                                          "X-System-Name": urllib.parse.quote(system_name())}, request_timeout=20),
                ping_interval=LINK_PING_S, ping_timeout=LINK_PING_S * 2)
            delay = 5

            async def answer(d):
                try:
                    out = await handle(d.get("msg") or {}, d.get("sid") or "relay")
                except Exception as ex:      # noqa: BLE001 — never leave the server waiting
                    m = d.get("msg") or {}
                    out = {"jsonrpc": "2.0", "id": m.get("id"), "error": {"code": -32603, "message": str(ex)}}
                try:
                    await ws.write_message(json.dumps({"n": d.get("n"), "out": out}))
                except tornado.websocket.WebSocketClosedError:
                    pass

            while True:
                raw = await ws.read_message()
                if raw is None:
                    break
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if d.get("n"):
                    asyncio.ensure_future(answer(d))
                if not account.logged_in() or account.token() != tok:
                    break                    # logged out / another account: drop the line
        except Exception as ex:              # noqa: BLE001 — offline, refused, … : try again later
            print(f"[mcp link] {type(ex).__name__}: {ex}", flush=True)
            delay = min(delay * 2, 60)
        finally:
            if ws is not None:
                ws.close()
        await asyncio.sleep(delay)


_LINK_STARTED = []


def start_link():
    """Once per process (routes() is called for each of the server's route tables)."""
    if _LINK_STARTED:
        return
    _LINK_STARTED.append(1)
    import tornado.ioloop
    tornado.ioloop.IOLoop.current().add_callback(_link_forever)


class McpStatusHandler(tornado.web.RequestHandler):
    """The account page's Claude row: GET -> the server's view (address, linked,
    clients, online); POST {disconnect: true} -> every Claude connection to this
    system is revoked. Same guards as the other /ai/api routes."""

    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")

    def prepare(self):
        from gui.account.handlers import guard_post, same_origin, token_ok
        if self.request.method == "POST":
            guard_post(self)
        elif not same_origin(self) or not token_ok(self):
            raise tornado.web.HTTPError(403)

    async def _call(self, method, body=None):
        from gui.account import account
        from gui.account.client import _http
        tok = account.token() if account.logged_in() else None
        if not tok:
            return self.finish({"logged_in": False})
        loop = asyncio.get_running_loop()
        try:
            code, d = await loop.run_in_executor(None, lambda: _http(method, "/s/device/api/mcp?system=" + urllib.parse.quote(system_id()), body, tok))
        except OSError:
            return self.finish({"logged_in": True, "error": "The Dorna account server can't be reached."})
        if code != 200 or not isinstance(d, dict):
            return self.finish({"logged_in": True, "error": (d or {}).get("error") if isinstance(d, dict) else f"HTTP {code}"})
        self.finish({"logged_in": True, **d})

    async def get(self):
        await self._call("GET")

    async def post(self):
        await self._call("POST", {"disconnect": True})


def routes():
    start_link()
    return [(r"/mcp", McpHandler), (r"/ai/api/mcp", McpStatusHandler)]
