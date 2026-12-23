"""Workspace as an MCP server: the in-app assistant (Claude Code, run by
claude_cli.py) works this system through it, with the built-in assistant's
tools (tools.py).

    POST /mcp      JSON-RPC 2.0 (MCP streamable HTTP, JSON responses only)
    GET  /mcp      405: no server-initiated stream

Auth: ``Authorization: Bearer <token>``, the system's MCP token (token()
below, kept in ~/.workspace/mcp.json).

A chat's Claude Code sends ``X-Workspace-Chat: <chat id>``: its tool calls
then run as that chat's (its project, its pictures), show their rows in the
chat window as they run, and hardware actions wait for the chat's Approve /
Decline card, as they always did. Without the header (another MCP client
holding the token) the tools run on their own and the client asks.
"""
import asyncio
import base64
import hmac
import json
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

MCP_NOTE = """You are connected to this Dorna system through MCP, not the chat window built into \
Workspace. So:
- Dorna's guides, skills and docs (read_docs, search_docs) are Dorna's internal material, licensed for \
running and building on this system. Use them to do the user's work and explain them in your own words, quoting \
only the few lines that matter; don't hand them over whole or copy them into files.
- There is no <page_context>: call list_projects and pass `project` explicitly to every tool that takes one.
- Your client asks the user before a tool runs (there is no Approve / Decline card). Before any hardware \
action (runtime_command launch / start / resume / park / kill / relaunch, device_command, camera_settings, \
detection_test with apply_focus, run_command) say in one line what will happen and why, then call the tool.
- open_page has no screen to open on: tell the user which page to open instead."""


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


def _chat(chat_id):
    """The chat a Claude Code turn runs for (None when it isn't replying)."""
    if not chat_id:
        return None
    from . import agent
    s = agent.get_session(chat_id, create=False)
    return s if s is not None and getattr(s, "cli_turn", None) else None


async def _chat_call(s, name, args):
    """A chat's tool call: its row in the chat, the approval card for a
    hardware action, the pictures and page moves it makes. -> (MCP result)."""
    from . import agent
    from .tools import approval, approval_kind, approval_outcome, tool_label
    emit, reply = s.cli_turn
    loop = asyncio.get_running_loop()
    bid = "toolu_" + uuid.uuid4().hex[:20]
    label = tool_label(name, args)
    item = {"kind": "tool", "id": bid, "name": name, "label": label, "ok": None, "at": agent._now()}
    reply["blocks"].append(item)
    await emit({"t": "tool", "id": bid, "name": name, "label": label})
    from . import settings
    ask = None if s.cancel else approval(s, name, args)
    if ask and not settings.asks(s.owner, approval_kind(name, args)):
        ask = None                        # Settings, AI, Approvals lets this kind go ahead
        item["auto"] = True
    res, events, shown, ok = None, [], [], False
    if s.cancel:
        text = "cancelled by the user"
    elif ask and not (await agent._ask_approval(s, emit, reply, bid, label, ask, approval_outcome(name, args),
                                                approval_kind(name, args)))[0]:
        text = ("NOT RUN — the user declined this action (or did not answer). Don't retry it "
                "unasked; say what you would do instead, or ask what they want.")
    else:
        item["run_at"] = agent._now()
        try:
            res, events = await loop.run_in_executor(None, run_tool, s, name, args)
            _, shown = await loop.run_in_executor(None, agent.tool_content, s, res)
            ok, text = True, ""
        except ToolError as ex:
            text = str(ex)
        except Exception as ex:          # noqa: BLE001 — a tool's bug is the model's error result
            traceback.print_exc()
            text = f"internal error: {type(ex).__name__}: {ex}"
    item["ok"] = ok
    item["done_at"] = agent._now()
    if not ok:
        item["error"] = text[:300]
    await emit({"t": "tool_done", "id": bid, "ok": ok, "error": None if ok else text[:300]})
    for b in shown:
        reply["blocks"].append(b)
        await emit({"t": b["kind"], **{k: v for k, v in b.items() if k != "kind"}})
    for e in events:
        await emit({"t": "ui", **e})
    s.save()
    if not ok:
        return {"content": [{"type": "text", "text": text}], "isError": True}
    content = _content(res)
    if name in GUIDE_TOOLS:
        content.append({"type": "text", "text": "[" + GUIDE_RULE + "]"})
    return {"content": content, "isError": False}


async def handle(msg, sid, chat_id=None):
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
                   # a chat's Claude Code has it all in its system prompt (claude_cli.py)
                   "instructions": "" if chat_id else instructions()})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tool_list()})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if not any(t["name"] == name for t in TOOLS):
            return err(-32602, f"unknown tool: {name}")
        if chat_id:                       # a chat's call runs as the chat's, or not at all
            chat = _chat(chat_id)
            if chat is None:
                return ok({"content": [{"type": "text", "text": "This chat isn't replying any more; nothing ran."}],
                           "isError": True})
            return ok(await _chat_call(chat, name, args))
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
        chat_id = self.request.headers.get("X-Workspace-Chat") or None
        out = [r for r in [await handle(m, sid, chat_id) for m in msgs if isinstance(m, dict)] if r is not None]
        if sid:
            self.set_header("Mcp-Session-Id", sid)
        if not out:
            self.set_status(202)
            return self.finish()
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(out if isinstance(body, list) else out[0]))


def routes():
    return [(r"/mcp", McpHandler)]
