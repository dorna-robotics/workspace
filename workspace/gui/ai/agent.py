"""Dorna AI, the backend: chat sessions and the Claude tool loop over the
Dorna account server's relay, metered per system (the usage bar in
Settings, AI). It is not the chat window any more (that runs on Claude Code,
claude_cli.py); it stays for runtime AI inside projects and Workspace:

    from gui.ai import agent
    text = await agent.ask("Is the rack in the picture full?", project="falcon_50ml_test")

ask() runs one turn with every tool and the knowledge (guides and skills)
in its system prompt; a hardware action waits for an approval nobody can
give and is declined, unless ``approve`` says yes to it.

Modeled on the AI builder's agent (dorna_ai_builder/builder/agent.py): a
manual tool loop over the streaming Messages API, NDJSON events to the
chat panel (text / think / tool / tool_pending / tool_done / ui / error /
done), sessions saved under ~/.workspace/ai/sessions/, cancel, and the
history repaired after a turn that was cut short.

The model is reached through the Dorna account server's relay
(<DORNA_ACCOUNT_SERVER>/s/device/api/ai), authenticated with this unit's
device token: the server holds the key and meters the account's usage. No
API key is ever on the robot.
"""
import asyncio
import json
import os
import shutil
import time
import traceback
import uuid

try:
    import anthropic
except ImportError:          # the Workspace runs without it; the assistant says what's missing
    anthropic = None

from gui.account import account
from gui.account.client import server_url
from gui.data_home import data_path

from . import images, settings, uploads
from .images import Shot
from .prompts import system_blocks
from .show import Excerpt
from .tools import TOOLS, ToolError, approval, approval_kind, approval_outcome, run_tool, tool_label

MODEL = os.environ.get("WORKSPACE_AI_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("WORKSPACE_AI_EFFORT", "medium")
MAX_ROUNDS = 400          # a backstop only; the real limit is REQUEST_USD_CAP
# One request (a message and all the steps it takes) pauses once its
# estimated cost passes this; the person says "continue" to go on. Dollars
# are never shown to customers, only the pause message.
REQUEST_USD_CAP = float(os.environ.get("WORKSPACE_AI_REQUEST_USD_CAP", "40"))
# $ per million tokens: input, output, cache read (cache writes 2x input at
# the 1 h TTL). Same table as the server's builder/ai_prices.py.
_PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20), "claude-opus-5": (5.0, 25.0, 0.50),
           "claude-sonnet-5-5": (2.0, 10.0, 0.20), "claude-sonnet-5": (2.0, 10.0, 0.20),
           "claude-fable-5-1": (10.0, 50.0, 0.25)}
PAUSE_MSG = ("\n\n(This request was taking a bit more usage than is normal. If it is a large "
             "request that may be expected, but we have paused it to preserve your credit. "
             "If you would like to continue, just say so.)")


def _round_usd(model, u) -> float:
    best = max((m for m in _PRICES if str(model).startswith(m)), key=len, default="claude-opus-5-5")
    p_in, p_out, p_read = _PRICES[best]
    g = lambda k: int(getattr(u, k, 0) or 0)
    return (g("input_tokens") * p_in + g("output_tokens") * p_out
            + g("cache_read_input_tokens") * p_read
            + g("cache_creation_input_tokens") * p_in * 2.0) / 1e6
MAX_RESULT_CHARS = 30_000
APPROVAL_TIMEOUT_S = 15 * 60      # an unanswered approval card is a decline
UPDATES_MODELS = ("claude-opus-5-5", "claude-fable-5-1")   # between-tool notes come as "updates" thinking

_CLIENT = None          # (token, server, client)


class NotLoggedIn(Exception):
    pass


class AIUnavailable(Exception):
    """This system's Python has no ``anthropic`` package (pyproject lists it)."""


NO_SDK = ("The assistant needs the anthropic Python package on this system: "
          "sudo pip3 install anthropic --break-system-packages, then restart the Workspace.")


def client():
    """The SDK client for the current login (rebuilt when the token changes)."""
    global _CLIENT
    if anthropic is None:
        raise AIUnavailable(NO_SDK)
    token, server = account.token(), server_url()
    if not token:
        raise NotLoggedIn()
    if _CLIENT is None or _CLIENT[0] != token or _CLIENT[1] != server:
        # auth_token alone: only the device bearer token goes out, even if ANTHROPIC_API_KEY is set
        c = anthropic.AsyncAnthropic(
            auth_token=token, base_url=server + "/s/device/api/ai",
            max_retries=2, timeout=anthropic.Timeout(600.0, connect=20.0))
        _CLIENT = (token, server, c)
    return _CLIENT[2]


def _updates_display():
    return any(MODEL.startswith(m) for m in UPDATES_MODELS)


OUT_OF_CREDITS = "Out of AI credits. Contact the Dorna team (sales@dorna.ai) to add more."


def _sessions_dir():
    d = data_path("ai", "sessions", "x")
    return os.path.dirname(d)


# ── sessions ─────────────────────────────────────────────────────────

class Session:
    def __init__(self, sid=None, owner=None):
        self.id = sid or uuid.uuid4().hex[:12]
        self.owner = owner           # the account email that had this conversation
        self.project = None          # the project the user had open last
        self.title = None            # the user's name for it (else its first message)
        self.messages = []
        self.transcript = []
        self.cancel = False
        self.lock = asyncio.Lock()
        self.live = []
        self._wake = None
        self.approvals = {}          # tool_use id → Future(bool): the user's Approve / Decline
        self.cli_session = None      # its Claude Code session (claude_cli.py), resumed each turn
        self.cli_turn = None         # (emit, reply) while a Claude Code turn runs: mcp.py's tool calls

    @property
    def path(self):
        return os.path.join(_sessions_dir(), f"{self.id}.json")

    def save(self):
        # image / PDF data stays in the upload store, not in the session file
        data = {"id": self.id, "owner": self.owner, "project": self.project, "title": self.title,
                "messages": uploads.strip_binary(self.messages),
                "transcript": self.transcript, "cli_session": self.cli_session, "saved": time.time()}
        tmp = self.path + ".tmp"
        # transcripts hold project content and the account email: owner-only
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, default=str)
        os.replace(tmp, self.path)

    @classmethod
    def load(cls, sid):
        s = cls(sid)
        with open(s.path) as f:
            data = json.load(f)
        s.owner = data.get("owner")
        s.project = data.get("project")
        s.title = data.get("title")
        s.messages = data.get("messages") or []
        s.transcript = data.get("transcript") or []
        s.cli_session = data.get("cli_session")
        return s

    def display_title(self):
        """Its name: the user's, else its first message (None while empty)."""
        if self.title:
            return self.title
        first = next((t.get("text") for t in self.transcript if t.get("role") == "user" and t.get("text")), None)
        return " ".join(str(first).split())[:80] if first else None

    def public(self):
        return {"id": self.id, "project": self.project, "title": self.display_title(),
                "transcript": self.transcript, "busy": self.lock.locked(), "live_seq": len(self.live)}

    def publish(self, ev):
        self.live.append(ev)
        if self._wake:
            self._wake.set()

    async def wait_live(self, timeout):
        if self._wake is None or self._wake.is_set():
            self._wake = asyncio.Event()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except asyncio.TimeoutError:
            pass


_SESSIONS = {}


def _valid_sid(sid):
    return bool(sid) and len(sid) <= 32 and all(c in "0123456789abcdef" for c in sid)


def get_session(sid=None, owner=None, create=True):
    """That conversation, when it belongs to ``owner``; else a new one (one
    account never sees another's chat on a shared robot)."""
    s = _SESSIONS.get(sid) if _valid_sid(sid) else None
    if s is None and _valid_sid(sid) and os.path.isfile(os.path.join(_sessions_dir(), f"{sid}.json")):
        try:
            s = Session.load(sid)
        except (OSError, ValueError):
            s = None
    if s is not None and owner is not None and s.owner not in (None, owner):
        s = None
    if s is None:
        if not create:
            return None
        s = Session(owner=owner)
        s.save()
    _SESSIONS[s.id] = s
    return s


def recent_sessions(owner, limit=30):
    """This person's last ``limit`` chats, newest first — the ones with at least
    one message: {id, title, project, saved, robot}. The account server's list
    (every system on the account; gui/account/sync.py) merged with this system's
    own, which covers chats not on the server yet and an offline robot; ``robot``
    names the robot another system's chat came from."""
    from gui.account import sync
    rows, deleted = sync.server_chats() if owner else (None, [])
    sync.prune(deleted)
    out = {r["id"]: r for r in _local_sessions(owner)}
    me = sync.unit_id()
    for r in rows or []:
        if r.get("id") in out or not _valid_sid(str(r.get("id") or "")) or not r.get("turns"):
            continue
        out[r["id"]] = {"id": r["id"], "title": r.get("title") or "(untitled)", "project": r.get("project"),
                        "saved": r.get("m"), "robot": None if r.get("unit") == me else r.get("unit_name")}
    return sorted(out.values(), key=lambda r: r.get("saved") or 0, reverse=True)[:limit]


def _local_sessions(owner):
    from gui.account import sync
    d = _sessions_dir()
    try:
        names = [n for n in os.listdir(d) if n.endswith(".json") and _valid_sid(n[:-5])]
    except OSError:
        return []
    names.sort(key=lambda n: os.path.getmtime(os.path.join(d, n)), reverse=True)
    out = []
    for n in names:
        try:
            with open(os.path.join(d, n)) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if data.get("owner") not in (None, owner):
            continue
        first = next((t.get("text") for t in data.get("transcript") or []
                      if t.get("role") == "user" and t.get("text")), None)
        if not first:
            continue
        title = data.get("title") or " ".join(str(first).split())[:80]
        sid = data.get("id") or n[:-5]
        out.append({"id": sid, "title": title, "project": data.get("project"), "saved": data.get("saved"),
                    "robot": sync.foreign_name(sid)})
    return out


def open_session(sid, owner):
    """That chat, downloaded from the account server first when this system
    doesn't have it (blocking: call it off the event loop)."""
    from gui.account import sync
    if _valid_sid(sid) and sid not in _SESSIONS and not os.path.isfile(os.path.join(_sessions_dir(), f"{sid}.json")):
        sync.download(sid)
    return get_session(sid, owner=owner)


def fork(s, owner):
    """Another system's chat, carried on here: a copy this system owns (its
    messages, attached files and pictures) — the original stays as it was."""
    from gui.account import sync
    c = Session(owner=owner)
    c.project, c.title = s.project, s.title
    c.messages = json.loads(json.dumps(s.messages, default=str))
    c.transcript = json.loads(json.dumps(s.transcript, default=str))
    for kind in ("uploads", "shots"):
        src = os.path.dirname(data_path("ai", kind, s.id, "x"))
        if os.path.isdir(src):
            shutil.copytree(src, os.path.dirname(data_path("ai", kind, c.id, "x")), dirs_exist_ok=True)
    c.save()
    _SESSIONS[c.id] = c
    return c


def robot_of(s):
    """The robot another system's chat came from (None: this system's own)."""
    from gui.account import sync
    return sync.foreign_name(s.id)


def is_foreign(s):
    return bool(robot_of(s))


def rename_session(sid, owner, title):
    s = get_session(sid, owner=owner, create=False)
    if s is None or s.id != sid:
        return False
    if is_foreign(s):
        raise ValueError("this chat is another system's — rename it there, or carry it on here first")
    s.title = " ".join(str(title or "").split())[:80] or None
    s.save()
    return True


def delete_session(sid, owner):
    """Forget that conversation, on every system: its file, its uploads and pictures
    here, and its record on the account server (copies already saved into a
    project stay there). False while a reply is running."""
    s = get_session(sid, owner=owner, create=False)
    if s is None or s.id != sid:
        return None
    if s.lock.locked():
        return False
    _SESSIONS.pop(sid, None)
    try:
        os.remove(s.path)
    except OSError:
        pass
    for kind in ("uploads", "shots"):
        shutil.rmtree(os.path.dirname(data_path("ai", kind, sid, "x")), ignore_errors=True)
    from gui.account import sync
    sync.remove_local(sid)
    sync.delete(sid)
    return True


# ── the loop ─────────────────────────────────────────────────────────

def _request_kwargs(session):
    kw = dict(
        model=MODEL,
        max_tokens=32000,
        system=system_blocks(),
        tools=TOOLS,
        messages=session.messages,
        thinking={"type": "adaptive", "display": "updates" if _updates_display() else "summarized"},
        output_config={"effort": EFFORT},
        cache_control={"type": "ephemeral"},
        betas=["context-management-2025-06-27"],
        context_management={"edits": [{"type": "clear_tool_uses_20250919"}]},
    )
    if _updates_display():
        kw["betas"].append("thinking-display-updates-2026-08-18")
    return kw


def _truncate(text):
    text = text if isinstance(text, str) else json.dumps(text, default=str)
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + f"\n… [cut: {len(text) - MAX_RESULT_CHARS} more chars — narrow the request]"
    return text


def tool_content(session, result):
    """A tool's content → (the tool_result content for the model, the chat
    events and transcript blocks for the user). A text stays a text; a list
    becomes text and image blocks — each images.Shot is also kept in the
    session's shot store and shown in the chat, each show.Excerpt only shown."""
    if not isinstance(result, list):
        return _truncate(result), []
    content, shown = [], []
    for part in result:
        if isinstance(part, Shot):
            sh = images.save(session.id, part.jpeg)
            content.append(images.block(part.jpeg))
            shown.append({"kind": "image", "shot": sh, "caption": part.caption})
        elif isinstance(part, Excerpt):
            shown.append({"kind": "excerpt", **part.public()})
        elif part:
            content.append({"type": "text", "text": _truncate(part)})
    return content or "(no content)", shown


def resolve_approval(session, tool_id, ok):
    """The user's answer on an approval card; False when nothing waits on it."""
    fut = session.approvals.get(tool_id)
    if fut is None or fut.done():
        return False
    fut.set_result(bool(ok))
    return True


def _now():
    """A moment in the chat record: epoch seconds to the millisecond."""
    return round(time.time(), 3)


def decline_all(session):
    for fut in list(session.approvals.values()):
        if not fut.done():
            fut.set_result(False)


async def _ask_approval(session, emit, reply, block_id, label, text, title=None, kind=None):
    """Show the approval card and wait for Approve / Decline (or Stop, or
    the timeout: a decline). The card is in the transcript, so a reloaded
    page shows it again and can still answer it. ``title``: what happens if
    approved, in plain words; ``text``: the details under it."""
    card = {"kind": "approve", "id": block_id, "label": label, "text": text, "title": title,
            "what": kind, "project": session.project, "state": "pending", "asked_at": _now()}
    reply["blocks"].append(card)
    fut = asyncio.get_running_loop().create_future()
    session.approvals[block_id] = fut
    session.save()
    await emit({"t": "approve", "id": block_id, "label": label, "text": text, "title": title,
                "what": kind, "project": session.project})
    try:
        ok = await asyncio.wait_for(fut, APPROVAL_TIMEOUT_S)
        why = "approved" if ok else "declined"
    except asyncio.TimeoutError:
        ok, why = False, "timeout"
    finally:
        session.approvals.pop(block_id, None)
    card["state"] = "approved" if ok else "declined"
    card["answered_at"] = _now()
    if why == "timeout":
        card["why"] = why
    await emit({"t": "approval", "id": block_id, "ok": ok, "why": why})
    return ok, why


def user_content(session, user_text, context=None, attachments=None):
    """The user message's content: the attached files first (image and
    document blocks, or a note naming the saved file), then the text."""
    text = user_text
    if context:
        text += f"\n\n<page_context>{json.dumps(context, default=str)[:4000]}</page_context>"
    if not attachments:
        return text
    return uploads.content_blocks(session.id, attachments) + [{"type": "text", "text": text}]


async def run_turn(session, user_text, emit, context=None, attachments=None):
    """One user turn to completion, streaming events through ``emit``."""
    if isinstance(context, dict) and context.get("project"):
        session.project = str(context["project"])
    loop = asyncio.get_running_loop()
    content = await loop.run_in_executor(None, user_content, session, user_text, context, attachments)
    repair_history(session.messages)
    session.messages.append({"role": "user", "content": content})
    repair_history(session.messages)
    files = [uploads.public(r) for r in (uploads.get(session.id, i) for i in attachments or []) if r]
    asked = _now()                          # the robot's clock: every page shows the same time
    session.transcript.append({"role": "user", "text": user_text, "at": asked, **({"files": files} if files else {})})
    # timing: when each part of the answer happened (saved with the chat, so the
    # Dorna server's copy has it too) — the first word, each model call, the end.
    # The reply's own "at" is when it ended (the chat shows it).
    timing = {"sent": asked, "first_text": None, "done": None, "rounds": []}
    reply = {"role": "assistant", "blocks": [], "timing": timing}
    session.transcript.append(reply)
    session.cancel = False
    await emit({"t": "asked", "at": asked})

    def add_text(delta):
        if timing["first_text"] is None:
            timing["first_text"] = _now()
        if reply["blocks"] and reply["blocks"][-1]["kind"] == "text":
            reply["blocks"][-1]["text"] += delta
        else:
            reply["blocks"].append({"kind": "text", "text": delta})

    notes = _updates_display()
    json_retries = 0
    spent = 0.0                   # this request's estimated cost so far
    try:
        for _round in range(MAX_ROUNDS):
            if session.cancel:
                break
            if spent >= REQUEST_USD_CAP:
                add_text(PAUSE_MSG)
                await emit({"t": "text", "d": PAUSE_MSG})
                break
            images.prune(session.messages)
            rnd = {"start": _now(), "first_event": None, "end": None}
            timing["rounds"].append(rnd)
            try:
                async with client().beta.messages.stream(**_request_kwargs(session)) as stream:
                    async for event in stream:
                        if rnd["first_event"] is None:
                            rnd["first_event"] = _now()
                        if session.cancel:
                            break
                        if event.type == "text":
                            add_text(event.text)
                            await emit({"t": "text", "d": event.text})
                        elif event.type == "thinking":
                            if notes:
                                add_text(event.thinking)
                                await emit({"t": "text", "d": event.thinking})
                            else:
                                await emit({"t": "think", "d": event.thinking})
                        elif notes and event.type == "content_block_stop" \
                                and getattr(event, "content_block", None) is not None \
                                and event.content_block.type == "thinking" and event.content_block.thinking:
                            add_text("\n\n")
                            await emit({"t": "text", "d": "\n\n"})
                        elif event.type == "content_block_start" and event.content_block.type == "tool_use":
                            await emit({"t": "tool_pending", "id": event.content_block.id,
                                        "name": event.content_block.name})
                    if session.cancel:
                        break
                    response = await stream.get_final_message()
                rnd["end"] = _now()
                rnd["stop"] = response.stop_reason
                u = getattr(response, "usage", None)
                if u is not None:
                    spent += _round_usd(getattr(response, "model", None) or MODEL, u)
                    rnd["tokens"] = {k: getattr(u, k, None) for k in
                                     ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                      "cache_creation_input_tokens")}
                json_retries = 0
            except ValueError:
                rnd["end"], rnd["stop"] = _now(), "bad_json"
                json_retries += 1         # a tool input that didn't parse as JSON: ask again
                if json_retries > 2:
                    raise
                continue

            session.messages.append({"role": "assistant", "content": response.to_dict()["content"]})
            if response.stop_reason == "refusal":
                msg = "I can't help with that request."
                add_text(msg)
                await emit({"t": "text", "d": msg})
                break
            if response.stop_reason == "pause_turn":
                continue
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                break

            results = []
            for block in tool_uses:
                args = block.input
                label = tool_label(block.name, args)
                item = {"kind": "tool", "id": block.id, "name": block.name, "label": label, "ok": None,
                        "at": _now()}
                reply["blocks"].append(item)
                await emit({"t": "tool", "id": block.id, "name": block.name, "label": label})
                events, shown = [], []
                ask = None if session.cancel or response.stop_reason == "max_tokens" else approval(session, block.name, args)
                kind = approval_kind(block.name, args) if ask else None
                if ask and not settings.asks(session.owner, kind):
                    ask = None                    # the approvals setting lets this kind go ahead
                    item["auto"] = True
                if session.cancel:
                    text, ok = "cancelled by the user", False
                elif response.stop_reason == "max_tokens":
                    text, ok = "input was cut off (max_tokens) — send it again in smaller pieces", False
                elif ask and not (await _ask_approval(session, emit, reply, block.id, label, ask,
                                                      approval_outcome(block.name, args), kind))[0]:
                    text, ok = ("NOT RUN — the user declined this action (or did not answer). Don't retry it "
                                "unasked; say what you would do instead, or ask what they want."), False
                else:
                    item["run_at"] = _now()
                    try:
                        res, events = await loop.run_in_executor(None, run_tool, session, block.name, args)
                        text, shown = await loop.run_in_executor(None, tool_content, session, res)
                        ok = True
                    except ToolError as ex:
                        text, ok = str(ex), False
                    except Exception as ex:
                        traceback.print_exc()
                        text, ok = f"internal error: {type(ex).__name__}: {ex}", False
                item["ok"] = ok
                item["done_at"] = _now()
                if not ok:
                    item["error"] = text[:300]
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": text if not isinstance(text, str) else _truncate(text),
                                **({} if ok else {"is_error": True})})
                await emit({"t": "tool_done", "id": block.id, "ok": ok, "error": None if ok else text[:300]})
                for b in shown:
                    reply["blocks"].append(b)
                    await emit({"t": b["kind"], **{k: v for k, v in b.items() if k != "kind"}})
                for e in events:
                    await emit({"t": "ui", **e})
            session.messages.append({"role": "user", "content": results})
            session.save()
        else:
            add_text(PAUSE_MSG)
            await emit({"t": "text", "d": PAUSE_MSG})
        if session.cancel:
            _close_dangling_tool_uses(session)
            add_text("\n\n(stopped)")
            await emit({"t": "text", "d": "\n\n(stopped)"})
    except NotLoggedIn:
        await _fail(session, emit, reply, "This system's connection to Dorna was reset. It reconnects by itself; try again in a minute.")
    except AIUnavailable:
        await _fail(session, emit, reply, NO_SDK)
    except anthropic.AuthenticationError:
        # a 401 here can be the robot's sign-in OR the Dorna server's own AI key:
        # only the account server says which (status() forgets a revoked token itself)
        st = await asyncio.get_running_loop().run_in_executor(None, lambda: account.status(force=True))
        if st.get("logged_in"):
            await _fail(session, emit, reply, "Dorna AI isn't available right now — the problem is on Dorna's side, "
                                              "not this system. Try again later.")
        else:
            await _fail(session, emit, reply, "This system's connection to Dorna was reset. It reconnects by itself; try again in a minute.")
    except anthropic.PermissionDeniedError:
        await _fail(session, emit, reply, OUT_OF_CREDITS)
    except anthropic.RateLimitError:
        await _fail(session, emit, reply, "The assistant is busy right now — wait a moment and try again.")
    except anthropic.APIStatusError as ex:
        if ex.status_code in (502, 503, 504):
            await _fail(session, emit, reply, "Dorna AI isn't available right now — the problem is on Dorna's side, "
                                              "not this system. Try again later.")
        else:
            await _fail(session, emit, reply, f"Dorna AI couldn't answer (error {ex.status_code}). Try again in a moment.")
    except anthropic.APIConnectionError:
        await _fail(session, emit, reply, "Couldn't reach the Dorna server — check this system's internet connection.")
    except Exception as ex:
        traceback.print_exc()
        await _fail(session, emit, reply, f"Something went wrong: {type(ex).__name__}: {ex}")
    finally:
        reply["at"] = timing["done"] = _now()   # the answer ended (stopped / failed ones too)
        if timing["rounds"] and timing["rounds"][-1]["end"] is None:
            timing["rounds"][-1]["end"] = timing["done"]      # stopped, or failed mid-call
        session.save()
    await emit({"t": "done", "project": session.project, "at": reply["at"]})


def _close_dangling_tool_uses(session):
    if not session.messages or session.messages[-1]["role"] != "assistant":
        return
    content = session.messages[-1]["content"]
    ids = [b["id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_use"] if isinstance(content, list) else []
    if ids:
        session.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": i, "content": "cancelled by the user", "is_error": True} for i in ids]})


def _blocks(content):
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])


def repair_history(messages):
    """Make a stored history valid again after a cut-short turn: every
    tool_use answered right after it, inputs are objects, and back-to-back
    messages of one role merged (tool results first)."""
    changed = False
    out = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            if m["role"] == "user":
                merged = _blocks(out[-1]["content"]) + _blocks(m["content"])
                merged.sort(key=lambda b: 0 if isinstance(b, dict) and b.get("type") == "tool_result" else 1)
                out[-1] = {"role": "user", "content": merged}
            else:
                out[-1] = {"role": "assistant", "content": _blocks(out[-1]["content"]) + _blocks(m["content"])}
            changed = True
            continue
        out.append(dict(m))
    for i, m in enumerate(out):
        if m["role"] != "assistant" or isinstance(m["content"], str):
            continue
        ids = []
        for b in m["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                ids.append(b["id"])
                if not isinstance(b.get("input"), dict):
                    b["input"] = {}
                    changed = True
        if not ids:
            continue
        nxt = out[i + 1] if i + 1 < len(out) else None
        have = {b.get("tool_use_id") for b in _blocks(nxt["content"])} if nxt and nxt["role"] == "user" else set()
        missing = [{"type": "tool_result", "tool_use_id": t, "is_error": True,
                    "content": "not run — the turn was interrupted"} for t in ids if t not in have]
        if not missing:
            continue
        changed = True
        if nxt and nxt["role"] == "user":
            nxt["content"] = missing + _blocks(nxt["content"])
        else:
            out.insert(i + 1, {"role": "user", "content": missing})
    messages[:] = out
    return changed


async def _fail(session, emit, reply, message):
    _close_dangling_tool_uses(session)
    reply["blocks"].append({"kind": "error", "text": message, "at": _now()})
    await emit({"t": "error", "message": message})


async def ask(text, project=None, context=None, approve=None, on_event=None):
    """One Dorna AI turn with no chat window: the answer's text. ``approve``:
    a function (tool name, args) -> bool for the approval cards (default:
    decline them all); ``on_event``: every event, as the chat would get it.
    Raises AIUnavailable / NotLoggedIn like the chat's turn reports them."""
    s = get_session(None, owner="runtime")
    if project:
        s.project = str(project)
    ctx = dict(context or {})
    if project:
        ctx.setdefault("project", str(project))
    pending = {}

    async def emit(ev):
        if on_event:
            r = on_event(ev)
            if asyncio.iscoroutine(r):
                await r
        if ev.get("t") == "tool":
            pending[ev["id"]] = ev.get("name")
        elif ev.get("t") == "approve":
            ok = False
            if approve:
                try:
                    ok = bool(approve(pending.get(ev["id"]), ev))
                except Exception:          # noqa: BLE001 — a broken callback is a decline
                    ok = False
            asyncio.get_running_loop().call_soon(resolve_approval, s, ev["id"], ok)

    async with s.lock:
        await run_turn(s, text, emit, ctx or None)
    reply = s.transcript[-1] if s.transcript else {}
    err = next((b["text"] for b in reply.get("blocks", []) if b.get("kind") == "error"), None)
    if err:
        raise AIUnavailable(err)
    return "".join(b.get("text", "") for b in reply.get("blocks", []) if b.get("kind") == "text").strip()

