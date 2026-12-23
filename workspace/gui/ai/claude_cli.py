"""The in-app assistant runs on Claude Code, the ``claude`` program on this
system, signed in with the customer's own Claude account or their own
Anthropic API key (Settings, AI). The chat window looks and works as it
always did; each turn is one ``claude -p`` run that resumes the chat's
Claude Code session, and its only tools are Workspace's own, served by this
server's MCP endpoint (mcp.py) for that chat: the same tool rows, pictures
and Approve / Decline cards the built-in assistant had.

    status()            -> {installed, version, signed_in, method, email, plan, ...}
    install()           the official installer (claude.ai/install.sh), in the background
    login_start()       `claude auth login` -> the sign-in address to open
    login_code(code)    the code claude.ai shows after signing in
    login_poll()        signed in by itself (the browser was on this system)?
    logout()            signs out and forgets the API key
    set_key(key)        use an API key instead of an account
    run_turn(...)       one chat turn (agent.run_turn's events)

Claude Code keeps its sign-in in its own folder (~/.workspace/claude), not
the person's ~/.claude: Workspace's Claude is the system's, apart from any
Claude Code a developer runs on the same computer.
"""
import asyncio
import glob
import json
import os
import shutil
import subprocess
import threading
import time
import traceback

from gui.data_home import data_path

INSTALL_CMD = "curl -fsSL https://claude.ai/install.sh | bash"
MODEL = os.environ.get("DORNA_CLAUDE_MODEL", "claude-opus-5-6")
FALLBACK_MODEL = os.environ.get("DORNA_CLAUDE_FALLBACK_MODEL", "claude-opus-5-5")   # an account without 5.6
EFFORT = os.environ.get("DORNA_CLAUDE_EFFORT", "medium")
# What the chat window offers: (id, label, the model to fall back to when the account lacks it).
MODELS = [("claude-opus-5-6", "Opus 5.6", "claude-opus-5-5"),
          ("claude-opus-5-5", "Opus 5.5", None),
          ("claude-sonnet-5-6", "Sonnet 5.6", "claude-sonnet-5-5"),
          ("claude-fable-5-2", "Fable 5.2", "claude-opus-5-6")]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def turn_options(raw):
    """The chat window's choices (model, effort, ultracode), checked; anything
    unknown falls back to the defaults."""
    raw = raw if isinstance(raw, dict) else {}
    ids = [m[0] for m in MODELS]
    model = raw.get("model") if raw.get("model") in ids else MODEL
    effort = raw.get("effort") if raw.get("effort") in EFFORTS else EFFORT
    fb = next((m[2] for m in MODELS if m[0] == model), FALLBACK_MODEL if model == MODEL else None)
    return {"model": model, "effort": effort, "fallback": fb, "ultracode": bool(raw.get("ultracode"))}
STATUS_TTL_S = 20
LOGIN_TTL_S = 15 * 60          # an unfinished sign-in is dropped after this
MCP_TOOL_TIMEOUT_MS = 30 * 60 * 1000   # an approval card can wait 15 min

NOT_SIGNED_IN = "Claude isn't signed in on this system. Sign in under Settings, AI."
NOT_INSTALLED = "Claude Code isn't installed on this system yet. Install it under Settings, AI."


# ── where things are ──────────────────────────────────────────────────
def config_dir():
    return os.path.dirname(data_path("claude", "x"))


def _work_dir():
    """Where `claude` runs: an empty folder, so no CLAUDE.md or project
    settings of anyone's are read into the chat."""
    return os.path.dirname(data_path("claude", "work", "x"))


def _state_file():
    return data_path("claude.json")


def _state():
    try:
        with open(_state_file()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(d):
    f = _state_file()
    tmp = f + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(d, fh)
    os.replace(tmp, f)
    try:
        from gui.data_home import _invoker
        pw = _invoker()[1]
        if pw and os.geteuid() == 0:
            os.chown(f, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def binary():
    """The claude program: $DORNA_CLAUDE_BIN, then PATH, then where the
    installer puts it, then a VS Code extension's copy. None when missing."""
    cands = [os.environ.get("DORNA_CLAUDE_BIN"), shutil.which("claude"),
             os.path.expanduser("~/.local/bin/claude")]
    try:
        from gui.data_home import _invoker
        pw = _invoker()[1]
        if pw:
            cands.append(os.path.join(pw.pw_dir, ".local", "bin", "claude"))
    except Exception:
        pass
    cands += sorted(glob.glob(os.path.expanduser(
        "~/.vscode-server/extensions/anthropic.claude-code-*/resources/native-binary/claude")), reverse=True)
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def _env(key=None, workflows=False):
    """The environment `claude` runs with: this system's Claude folder, and
    the API key when one is set; never a key or token inherited from
    whoever started the server."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ANTHROPIC_") and k not in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE")
           and not k.startswith("CLAUDE_CODE_")}
    env["CLAUDE_CONFIG_DIR"] = config_dir()
    try:
        from gui.data_home import _invoker
        pw = _invoker()[1]
        if pw and os.geteuid() == 0:
            env.update(HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name)
    except Exception:
        pass
    env["MCP_TOOL_TIMEOUT"] = str(MCP_TOOL_TIMEOUT_MS)
    env["ENABLE_TOOL_SEARCH"] = "false"     # Workspace's tools up front: the chat has no ToolSearch
    env["BROWSER"] = "/bin/true"            # the sign-in address is shown in Settings instead
    if workflows:
        env["CLAUDE_CODE_WORKFLOWS"] = "1"
    k = _state().get("key") if key is None else key
    if k:
        env["ANTHROPIC_API_KEY"] = k
    return env


def _as_user():
    """Popen kwargs: a root-run server (the installed service) runs claude as
    the system's own user, so its sign-in files stay theirs and the :5000
    copy, run as that user, shares them."""
    try:
        from gui.data_home import _invoker
        pw = _invoker()[1]
        if pw and os.geteuid() == 0:
            return {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": []}
    except Exception:
        pass
    return {}


def _run(args, timeout=20, key=None):
    b = binary()
    if not b:
        raise FileNotFoundError("claude")
    return subprocess.run([b, *args], env=_env(key), cwd=_work_dir(), capture_output=True,
                          text=True, timeout=timeout, stdin=subprocess.DEVNULL, **_as_user())


# ── status ────────────────────────────────────────────────────────────
_CACHE = {"at": 0.0, "st": None}
_LOCK = threading.Lock()
_INSTALL = {"running": False, "error": None}


def status(force=False):
    now = time.time()
    if not force and _CACHE["st"] and now - _CACHE["at"] < STATUS_TTL_S:
        st = dict(_CACHE["st"])
    else:
        st = _read_status()
        with _LOCK:
            _CACHE.update(at=now, st=dict(st))
    st["installing"] = _INSTALL["running"]
    if _INSTALL["error"]:
        st["install_error"] = _INSTALL["error"]
    lg = _LOGIN.get("proc")
    if lg is not None and lg.poll() is None and _LOGIN.get("url"):
        st["login"] = {"url": _LOGIN["url"]}
    return st


def _read_status():
    b = binary()
    if not b:
        return {"installed": False, "signed_in": False}
    st = {"installed": True, "signed_in": False, "method": None}
    try:
        v = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=10, env=_env(),
                           stdin=subprocess.DEVNULL, **_as_user())
        st["version"] = (v.stdout or "").split(" ")[0].strip() or None
        r = _run(["auth", "status"], timeout=15)
        d = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError) as ex:
        st["error"] = f"Couldn't ask Claude Code: {type(ex).__name__}"
        return st
    st["signed_in"] = bool(d.get("loggedIn"))
    m = d.get("authMethod")
    st["method"] = "key" if m == "api_key" else ("account" if st["signed_in"] else None)
    if st["method"] == "account":
        for k_out, k_in in (("email", "email"), ("org", "orgName"), ("plan", "subscriptionType")):
            if d.get(k_in):
                st[k_out] = d[k_in]
    if st["method"] == "key":
        k = _state().get("key") or ""
        st["key_hint"] = ("…" + k[-4:]) if len(k) > 8 else None
    return st


def _forget():
    with _LOCK:
        _CACHE.update(at=0.0, st=None)


# ── install ───────────────────────────────────────────────────────────
def install():
    """Anthropic's installer, in the background (status() says when it's done)."""
    if _INSTALL["running"]:
        return {"ok": True, "installing": True}
    _INSTALL.update(running=True, error=None)

    def go():
        try:
            r = subprocess.run(["bash", "-c", INSTALL_CMD], capture_output=True, text=True, timeout=600,
                               stdin=subprocess.DEVNULL, env=_env(), **_as_user())
            if r.returncode != 0 or not binary():
                tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-1:] or ["no output"]
                _INSTALL["error"] = "The install didn't finish: " + tail[0][:200]
        except Exception as ex:          # noqa: BLE001
            _INSTALL["error"] = f"The install didn't finish: {type(ex).__name__}: {ex}"
        finally:
            _INSTALL["running"] = False
            _forget()

    threading.Thread(target=go, daemon=True).start()
    return {"ok": True, "installing": True}


# ── sign in / out ─────────────────────────────────────────────────────
_LOGIN = {}          # proc, url, out (list of lines), at


def _login_reader(proc, out):
    for line in proc.stdout:
        out.append(line.rstrip("\n"))
        if not _LOGIN.get("url"):
            for w in line.split():
                if w.startswith("https://"):
                    _LOGIN["url"] = w
                    break


def login_cancel():
    p = _LOGIN.get("proc")
    if p is not None and p.poll() is None:
        p.kill()
    _LOGIN.clear()


def login_start(console=False):
    """`claude auth login`: returns the address to sign in at. After signing
    in, claude.ai shows a code to paste here (login_code); a browser on this
    system's own screen finishes by itself (login_poll)."""
    b = binary()
    if not b:
        return {"ok": False, "error": NOT_INSTALLED}
    login_cancel()
    out = []
    # an account sign-in replaces the API key: the key would win over it
    proc = subprocess.Popen([b, "auth", "login", "--console" if console else "--claudeai"], env=_env(key=""),
                            cwd=_work_dir(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1, **_as_user())
    _LOGIN.update(proc=proc, out=out, at=time.time(), url=None)
    threading.Thread(target=_login_reader, args=(proc, out), daemon=True).start()
    t_end = time.time() + 20
    while time.time() < t_end and not _LOGIN.get("url") and proc.poll() is None:
        time.sleep(0.1)
    if not _LOGIN.get("url"):
        msg = " ".join(out[-3:]).strip()
        login_cancel()
        return {"ok": False, "error": "Claude Code didn't give a sign-in address" + (f": {msg[:200]}" if msg else ".")}
    return {"ok": True, "url": _LOGIN["url"]}


def _finished(proc):
    ok = proc.returncode == 0
    out = _LOGIN.get("out") or []
    _LOGIN.clear()
    _forget()
    if ok:
        st = _state()
        st.pop("key", None)
        _save_state(st)
        s = status(force=True)
        if s.get("signed_in"):
            return {"ok": True, "status": s}
    tail = next((l for l in reversed(out) if l.strip() and "Paste code" not in l), "")
    return {"ok": False, "error": "Sign-in didn't finish" + (f": {tail.strip()[:200]}" if tail else ". Try again.")}


def login_code(code):
    proc = _LOGIN.get("proc")
    code = (code or "").strip()
    if proc is None or proc.poll() is not None and proc.returncode != 0:
        _LOGIN.clear()
        return {"ok": False, "error": "That sign-in has ended. Start again."}
    if not code or len(code) > 2000 or any(c.isspace() for c in code):
        return {"ok": False, "error": "Paste the whole code claude.ai shows."}
    if proc.poll() is None:
        try:
            proc.stdin.write(code + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=45)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Claude didn't accept the code in time. Check it and try again."}
    return _finished(proc)


def login_poll():
    proc = _LOGIN.get("proc")
    if proc is None:
        return {"ok": True, "status": status(force=True)}
    if proc.poll() is None:
        if time.time() - _LOGIN.get("at", 0) > LOGIN_TTL_S:
            login_cancel()
            return {"ok": False, "error": "That sign-in expired. Start again."}
        return {"ok": True, "pending": True}
    return _finished(proc)


def logout():
    login_cancel()
    try:
        _run(["auth", "logout"], timeout=20, key="")
    except (OSError, subprocess.SubprocessError):
        pass
    st = _state()
    st.pop("key", None)
    _save_state(st)
    _forget()
    return {"ok": True, "status": status(force=True)}


def set_key(key):
    key = (key or "").strip()
    if not key.startswith("sk-ant-") or len(key) < 30 or len(key) > 300 or any(c.isspace() for c in key):
        return {"ok": False, "error": "That doesn't look like an Anthropic API key (it starts with sk-ant-)."}
    login_cancel()
    try:                                  # one way at a time: the key replaces an account sign-in
        _run(["auth", "logout"], timeout=20, key="")
    except (OSError, subprocess.SubprocessError):
        pass
    st = _state()
    st["key"] = key
    _save_state(st)
    _forget()
    return {"ok": True, "status": status(force=True)}


# ── a chat turn ───────────────────────────────────────────────────────
def _port():
    from .tools import ORCH
    return getattr(ORCH, "_orch_port", None) or int(os.environ.get("PORT", "5000"))


def _mcp_config(session):
    from .mcp import token
    return json.dumps({"mcpServers": {"dorna": {
        "type": "http", "url": f"http://127.0.0.1:{_port()}/mcp",
        "headers": {"Authorization": f"Bearer {token()}", "X-Workspace-Chat": session.id}}}})


def _system_prompt():
    from .prompts import system_blocks
    return "\n\n".join(b["text"] for b in system_blocks())


def _friendly(text):
    t = (text or "").lower()
    if "invalid api key" in t or "/login" in t or "not logged in" in t or "authentication" in t \
            or "oauth" in t or "401" in t:
        _forget()
        return NOT_SIGNED_IN + " (Claude said: " + (text or "").strip()[:160] + ")"
    if "credit balance" in t or "usage limit" in t or "rate limit" in t or "429" in t:
        return "Claude's usage limit for this account is reached for now. " + (text or "").strip()[:200]
    return (text or "Claude couldn't answer.").strip()[:600]


EARLIER_CHARS = 20_000


def _with_earlier(transcript, content):
    """A chat Claude Code hasn't seen (from before, or another system's
    copy): what was said so far goes in front of the new message."""
    lines = []
    for t in transcript:
        if t.get("role") == "user" and t.get("text"):
            lines.append("User: " + str(t["text"]))
        elif t.get("role") == "assistant":
            txt = "".join(b.get("text", "") for b in t.get("blocks") or [] if b.get("kind") == "text").strip()
            if txt:
                lines.append("Assistant: " + txt)
    text = "\n\n".join(lines)[-EARLIER_CHARS:]
    if not text:
        return content
    pre = f"<earlier_conversation>\n{text}\n</earlier_conversation>\n\n"
    if isinstance(content, list):
        return [{"type": "text", "text": pre.rstrip()}] + content
    return pre + content


class _NotReady(Exception):
    pass


async def run_turn(session, user_text, emit, context=None, attachments=None, options=None):
    """One user turn to completion through `claude -p`, with agent.run_turn's
    events (asked, text, think, tool..., done)."""
    from . import agent
    loop = asyncio.get_running_loop()
    if isinstance(context, dict) and context.get("project"):
        session.project = str(context["project"])
    content = await loop.run_in_executor(None, agent.user_content, session, user_text, context, attachments)
    if not getattr(session, "cli_session", None) and session.transcript:
        content = _with_earlier(session.transcript, content)
    files = [agent.uploads.public(r) for r in (agent.uploads.get(session.id, i) for i in attachments or []) if r]
    asked = agent._now()
    session.transcript.append({"role": "user", "text": user_text, "at": asked, **({"files": files} if files else {})})
    timing = {"sent": asked, "first_text": None, "done": None, "rounds": []}
    reply = {"role": "assistant", "blocks": [], "timing": timing}
    session.transcript.append(reply)
    session.cancel = False
    await emit({"t": "asked", "at": asked})

    def add_text(delta):
        if timing["first_text"] is None:
            timing["first_text"] = agent._now()
        if reply["blocks"] and reply["blocks"][-1]["kind"] == "text":
            reply["blocks"][-1]["text"] += delta
        else:
            reply["blocks"].append({"kind": "text", "text": delta})

    async def say(text):
        add_text(text)
        await emit({"t": "text", "d": text})

    proc = None
    session.cli_turn = (emit, reply)
    try:
        b = binary()
        st = await loop.run_in_executor(None, status)
        if not b or not st.get("signed_in"):
            raise _NotReady(NOT_INSTALLED if not b else NOT_SIGNED_IN)
        opt = turn_options(options)
        ultra = opt["ultracode"]
        args = [b, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--strict-mcp-config", "--mcp-config", _mcp_config(session),
                # Ultracode: the Task and Workflow tools, so the assistant can run many agents at once.
                "--allowedTools", "mcp__dorna,Task,Workflow" if ultra else "mcp__dorna",
                "--tools", "Task,Workflow" if ultra else "", "--disable-slash-commands",
                "--model", opt["model"], "--effort", opt["effort"],
                "--system-prompt", _system_prompt()]
        if opt["fallback"] and opt["fallback"] != opt["model"]:
            args += ["--fallback-model", opt["fallback"]]
        cli_sid = getattr(session, "cli_session", None)
        if cli_sid:
            args += ["--resume", cli_sid]
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        if ultra:                          # Claude Code's own keyword turns on its multi-agent mode
            blocks = [{"type": "text", "text": "ultracode"}] + list(blocks)
        msg = {"type": "user", "message": {"role": "user", "content": blocks}}
        rnd = {"start": agent._now(), "first_event": None, "end": None}
        timing["rounds"].append(rnd)
        proc = await asyncio.create_subprocess_exec(
            *args, env=_env(workflows=ultra), cwd=_work_dir(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024, **_as_user())
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        await proc.stdin.drain()
        proc.stdin.close()

        async def watch_cancel():
            while proc.returncode is None:
                if session.cancel:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                    return
                await asyncio.sleep(0.3)
        watcher = asyncio.ensure_future(watch_cancel())

        result, block_kind, said = None, None, False
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if rnd["first_event"] is None:
                rnd["first_event"] = agent._now()
            typ = ev.get("type")
            if typ == "system" and ev.get("subtype") == "init" and ev.get("session_id"):
                if ev["session_id"] != getattr(session, "cli_session", None):
                    session.cli_session = ev["session_id"]
                    session.save()
            elif typ == "stream_event":
                e = ev.get("event") or {}
                et = e.get("type")
                if et == "content_block_start":
                    block_kind = (e.get("content_block") or {}).get("type")
                    if block_kind == "text" and said and reply["blocks"] and reply["blocks"][-1]["kind"] == "text":
                        await say("\n\n")      # a new paragraph after a tool or a thought
                elif et == "content_block_delta":
                    d = e.get("delta") or {}
                    if d.get("type") == "text_delta" and d.get("text"):
                        said = True
                        await say(d["text"])
                    elif d.get("type") == "thinking_delta" and d.get("thinking"):
                        await emit({"t": "think", "d": d["thinking"]})
            elif typ == "result":
                result = ev
        await watcher
        err = (await proc.stderr.read()).decode(errors="replace")
        await proc.wait()
        rnd["end"] = agent._now()
        if session.cancel:
            agent.decline_all(session)
            await say("\n\n(stopped)")
        elif result is None:
            await agent._fail(session, emit, reply, _friendly(err.strip().splitlines()[-1] if err.strip() else
                                                              f"Claude Code stopped (exit {proc.returncode})."))
        elif result.get("is_error"):
            rnd["stop"] = result.get("subtype")
            await agent._fail(session, emit, reply, _friendly(result.get("result") or result.get("subtype")))
        else:
            rnd["stop"] = result.get("stop_reason") or "end_turn"
            if not said and result.get("result"):
                await say(result["result"])
    except _NotReady as ex:
        await agent._fail(session, emit, reply, str(ex))
    except Exception as ex:          # noqa: BLE001
        traceback.print_exc()
        await agent._fail(session, emit, reply, f"Something went wrong: {type(ex).__name__}: {ex}")
    finally:
        session.cli_turn = None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        reply["at"] = timing["done"] = agent._now()
        if timing["rounds"] and timing["rounds"][-1]["end"] is None:
            timing["rounds"][-1]["end"] = timing["done"]
        session.save()
    await emit({"t": "done", "project": session.project, "at": reply["at"]})
