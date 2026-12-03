"""A project's versions on GitHub: one private repository per project in
Dorna's organization, ``<account>_<project>`` — shared by every robot on the
account that has a project of that name.

The account server holds the GitHub App; for each push or fetch this robot
asks it (``POST /s/device/api/github/token``, the account's bearer token) for
a short-lived token that reaches that one repository only. The token goes to
git as an ``http.extraHeader`` through the process environment
(``GIT_CONFIG_COUNT``) — never on a command line, never in ``.git/config`` —
and is scrubbed from every message.

    state(dir, name, fetch)      {git, changes, ahead, behind, url, versions, ...}
    draft(dir)                   what changed, in words — the Save version text
    save(dir, message, email)    everything as one commit (git init + .gitignore
                                 for a project with no history yet)
    push(dir, name)              the saved versions (HEAD) to the repository's main
    pull(dir, name, email)       its main fetched and merged — or, when both sides
                                 changed the same lines, nothing changed and the
                                 files named
    ensure_repo(dir, name, email) the repository made and given the project's
                                 versions, once, with no click (kick(): every local
                                 project, in the background, while logged in)
    autosave(dir, name, email)   unsaved changes saved and pushed once the project
                                 has been quiet for AUTOSAVE_QUIET_S (the background
                                 loop runs it for every project on GitHub)
    ignore(dir, name, patterns)  patterns added to .gitignore and those files taken
                                 out of the versions — they stay on this robot only
    mark_ai(dir)                 the assistant changed files here: the next version
                                 names Dorna AI as co-author
    access(name) / grant(name, user, can_edit) / revoke(name, user)
                                 people's own GitHub accounts on the repository

The project's own remotes (origin — where it was imported from) are never
touched: the repository is reached by URL and fetched into
``refs/remotes/dorna/main``. Everything here blocks — the handlers run it in
an executor.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
from typing import Dict, List, Optional

from gui.orchestrator.handlers import AuthedHandler, _run_state, _status_pool
from gui.orchestrator.project_git import GitError, _commit, _git

REF = "refs/remotes/dorna/main"
NET_TIMEOUT_S = 120
TOKEN_TIMEOUT_S = 30

# a new history's .gitignore: what a run writes, what belongs to one unit
# (scene/bench.j2 — its addresses and offsets; core/ — its kinematics cache;
# keys), and what the Workspace derives — never versioned
IGNORE = """# what a run writes, what belongs to this unit only, what the Workspace derives
__pycache__/
*.pyc
*.log
.ipynb_checkpoints/
log/
core/
rec/
results/
records/
replays/
captures/
counts/
uploads/
scene/bench.j2
*.key
.ai/*
!.ai/requirements.json
!.ai/isolate.json
.workspace/
"""

DEFAULT_AI_COAUTHOR = "Dorna AI <support@dorna.ai>"   # the account server's ai_coauthor replaces it
AUTOSAVE_EVERY_S = 60
AUTOSAVE_QUIET_S = 180           # no file changed for this long: the edit is finished

_LOCKS: Dict[str, threading.Lock] = {}
_URLS: Dict[str, str] = {}          # project → its repository's page (shown before a check)


def _lock(d: str) -> threading.Lock:
    return _LOCKS.setdefault(os.path.realpath(d), threading.Lock())


# ── the account server's token ──────────────────────────────────────────
def _repo(name: str) -> dict:
    """{url, remote, token, expires_at} for this project's repository."""
    from gui.account import account
    from gui.account.client import _http
    tok = account.token()
    if not tok:
        raise GitError("Log in to use GitHub.")
    try:
        code, j = _http("POST", "/s/device/api/github/token", {"project": name}, token=tok,
                        timeout=TOKEN_TIMEOUT_S)
    except OSError:
        raise GitError("The Dorna account server can't be reached — check this robot's network.")
    if code == 401:
        account.invalidate()
        raise GitError("This robot isn't logged in any more — log in again.")
    if code != 200 or not isinstance(j, dict) or not j.get("token"):
        raise GitError((j or {}).get("error") if isinstance(j, dict) else f"the account server answered {code}")
    _URLS[name] = j.get("url") or ""
    return j


class _Auth:
    """The token as git's extra header, and the scrubber for what git says."""

    def __init__(self, repo: dict):
        self.remote = repo["remote"]
        self._tok = repo["token"]
        self._basic = base64.b64encode(f"x-access-token:{self._tok}".encode()).decode()
        self.env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {self._basic}"}

    def scrub(self, text: str) -> str:
        return str(text).replace(self._basic, "…").replace(self._tok, "…")

    def git(self, d: str, *args: str, check: bool = True):
        try:
            return _git(d, *args, timeout=NET_TIMEOUT_S, check=check, secret_env=self.env)
        except GitError as e:
            raise GitError(self.scrub(e))


def _fetch(d: str, auth: _Auth) -> Optional[str]:
    """The repository's main into REF; None while it has nothing yet."""
    rc, _, err = auth.git(d, "fetch", "--no-tags", "-q", auth.remote, f"+refs/heads/main:{REF}", check=False)
    if rc:
        err = auth.scrub(err)
        if "couldn't find remote ref" in err.lower():
            _git(d, "update-ref", "-d", REF, check=False)
            return None
        raise GitError(f"couldn't read the project's GitHub repository: {err.strip()[-300:]}")
    return _rev(d, REF)


# ── the project's own git ───────────────────────────────────────────────
def _rev(d: str, ref: str) -> Optional[str]:
    rc, out, _ = _git(d, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    return out.strip() if rc == 0 and out.strip() else None


def _own(d: str) -> Optional[bool]:
    """True: the folder is its own git repository; False: none yet; a bigger
    repository holding it raises (its history isn't the project's alone)."""
    rc, top, _ = _git(d, "rev-parse", "--show-toplevel", check=False)
    if rc:
        return False
    if os.path.realpath(top) != os.path.realpath(d):
        raise GitError(f"This project is inside a bigger git repository ({top}) — make a copy of it "
                       "to give it a version history of its own.")
    return True


def _changes(d: str) -> List[str]:
    _, st, _ = _git(d, "status", "--porcelain", "--untracked-files=all")
    return [l[3:].strip().strip('"') for l in st.splitlines() if l.strip()]


def _branch(d: str) -> str:
    rc, b, _ = _git(d, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    if rc:
        raise GitError("The project isn't on a branch (detached HEAD) — check a branch out first.")
    return b.strip()


DORNA_AUTHOR = ("Dorna Robotics", "support@dorna.ai")


def _who(email: str) -> List[str]:
    """The version's author: the logged-in person's own Dorna account — or, when that
    is a Dorna team account (support on a customer's robot), Dorna Robotics, so no
    staff member's own name or address lands in a customer's history."""
    from gui.account import account
    if (account.status() or {}).get("is_admin"):
        name, email = DORNA_AUTHOR
    else:
        email = email or "workspace@dorna.ai"
        name = email.split("@")[0]
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]


def _log(d: str, n: int = 5) -> List[dict]:
    rc, raw, _ = _git(d, "log", f"-n{n}", "--format=%H%x1f%h%x1f%an%x1f%ct%x1f%s%x1e", "HEAD", check=False)
    out = []
    for rec in raw.split("\x1e") if rc == 0 else []:
        f = rec.strip("\n").split("\x1f")
        if len(f) >= 5:
            out.append({"rev": f[0], "short": f[1], "author": f[2], "at": int(f[3]), "title": f[4]})
    return out


def _counts(d: str, remote: Optional[str]):
    if not remote or not _rev(d, "HEAD"):
        return 0, (int(_git(d, "rev-list", "--count", remote)[1] or 0) if remote else 0)
    _, c, _ = _git(d, "rev-list", "--left-right", "--count", f"HEAD...{remote}")
    ahead, behind = (int(x) for x in c.split())
    return ahead, behind


def state(d: str, name: str, fetch: bool = True) -> dict:
    """The project against its GitHub repository (fetched first when ``fetch``;
    when that fails, ``github_error`` says why and the rest is the last known)."""
    with _lock(d):
        own = _own(d)
        out = {"git": own, "url": _URLS.get(name, ""), "checked": False, "changes": [],
               "versions": [], "ahead": 0, "behind": 0, "on_github": False, "origin": "",
               "autosave": _SAVED.get(name)}
        remote = None
        if fetch:                      # GitHub out of reach: the project's own state still shows
            try:
                repo = _repo(name)
                out["url"] = repo.get("url") or out["url"]
                if own:
                    remote = _fetch(d, _Auth(repo))
                out["checked"] = True
            except GitError as e:
                out["github_error"] = str(e)
        if not own:
            return out
        remote = remote or _rev(d, REF)
        out["ahead"], out["behind"] = _counts(d, remote)
        out["on_github"] = bool(remote)
        out["changes"] = _changes(d)
        out["versions"] = _log(d)
        out["head"] = _commit(d, "HEAD") if _rev(d, "HEAD") else None
        rc, origin, _ = _git(d, "remote", "get-url", "origin", check=False)
        out["origin"] = origin.strip() if rc == 0 else ""
        return out


# ── Save version ────────────────────────────────────────────────────────
def _kind(p: str) -> str:
    return ("the bench" if p.startswith("scene/") else
            "the workflow" if p.startswith(("flow/", "actions", "phases")) or p == "actions.py" else
            "the run screens" if p.startswith("hmi/") else "the stations" if p == "recipes.j2" else
            "its parts" if p.startswith(("components/", "CAD/")) else
            "its sample lists" if p.startswith("data/") else "its settings" if p == "launch.yaml" else
            "its manual" if p.startswith(("manual/", "docs/")) else "other files")


def draft(d: str) -> str:
    """What changed since the last version, by what the files are — the Save
    version dialog's starting text, for the person to edit (no AI)."""
    with _lock(d):
        if not _own(d):
            return "First version"
        paths = _changes(d)
    if not paths:
        return ""
    kinds: Dict[str, List[str]] = {}
    for p in paths:
        p = p.split(" -> ")[-1]
        shown = p.split("/")[1].replace("_", " ") if p.startswith("components/") and p.count("/") >= 2 else p
        if shown not in kinds.setdefault(_kind(p), []):
            kinds[_kind(p)].append(shown)
    lines = [f"Changed {k}: " + ", ".join(ps[:4]) + (f" and {len(ps) - 4} more" if len(ps) > 4 else "")
             for k, ps in kinds.items()]
    return "Update " + ", ".join(list(kinds)[:3]) + "\n\n" + "\n".join(f"- {l}" for l in lines)


def _ai_marker(d: str) -> str:
    return os.path.join(d, ".git", "dorna-ai-edited")


_AI_PENDING = set()                 # projects the assistant changed before they had a history


def mark_ai(d: str) -> None:
    """The assistant changed files in this project: the next version names
    Dorna AI as co-author. The mark lives in .git (never versioned)."""
    d = os.path.realpath(d)
    if os.path.isdir(os.path.join(d, ".git")):
        try:
            open(_ai_marker(d), "a").close()
            return
        except OSError:
            pass
    _AI_PENDING.add(d)


def _ai_coauthor() -> str:
    from gui.account import account
    return (account.status() or {}).get("ai_coauthor") or DEFAULT_AI_COAUTHOR


def save(d: str, message: str, email: str = "", by_ai: bool = False) -> dict:
    """The project as it is, as one commit with ``message``. A project with no
    history yet starts one (and a .gitignore, if it has none). When the
    assistant changed files since the last version (mark_ai), or saves it
    itself (by_ai), Dorna AI is the commit's co-author."""
    message = (message or "").strip()
    if not message:
        raise ValueError("A version needs a message.")
    with _lock(d):
        if not _own(d):
            _git(d, "init", "-q", "-b", "main")
            gi = os.path.join(d, ".gitignore")
            if not os.path.exists(gi):
                with open(gi, "w") as f:
                    f.write(IGNORE)
                try:
                    st = os.stat(d)
                    os.chown(gi, st.st_uid, st.st_gid)
                except OSError:
                    pass
        elif _rev(d, "HEAD"):
            _branch(d)
        if not _changes(d):
            raise ValueError("Nothing changed since the last version.")
        rd = os.path.realpath(d)
        ai = by_ai or rd in _AI_PENDING or os.path.exists(_ai_marker(d))
        if ai:
            message += f"\n\nCo-authored-by: {_ai_coauthor()}"
        _git(d, "add", "-A")
        _git(d, *_who(email), "commit", "-q", "-m", message)
        if ai:
            _AI_PENDING.discard(rd)
            try:
                os.remove(_ai_marker(d))
            except OSError:
                pass
        h = _rev(d, "HEAD") or ""
        return {"rev": h, "short": h[:7], "coauthor": "Dorna AI" if ai else None}


# ── Push / Pull ─────────────────────────────────────────────────────────
def push(d: str, name: str) -> dict:
    """The saved versions (HEAD) to the repository's main."""
    with _lock(d):
        if not _own(d) or not _rev(d, "HEAD"):
            raise ValueError("Save a version first — there is nothing to push yet.")
        _branch(d)
        repo = _repo(name)
        auth = _Auth(repo)
        rc, out, err = auth.git(d, "push", "--porcelain", auth.remote, "HEAD:refs/heads/main", check=False)
        if rc:
            text = auth.scrub(err or out)
            if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
                raise GitError("GitHub has changes this robot doesn't have (pushed from somewhere else) — "
                               "Pull them in first, then push.")
            raise GitError(f"push failed: {text.strip()[-300:]}")
        h = _rev(d, "HEAD")
        _git(d, "update-ref", REF, h)
        return {"url": repo.get("url"), "rev": h, "short": h[:7]}


def _merge_tree(d: str, a: str, b: str):
    """git's three-way merge of two commits, the files untouched: (tree, conflicted files)."""
    rc, out, err = _git(d, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                        "--allow-unrelated-histories", a, b, check=False)
    lines = [l for l in out.splitlines() if l.strip()]
    if rc not in (0, 1) or not lines:
        raise GitError(f"git merge-tree: {err.strip()[:300]}")
    return lines[0], (lines[1:] if rc == 1 else [])


def pull_guard(orch, name: str) -> None:
    """Pull changes the project's files: never while a run is in progress (the
    button and the assistant both ask here first). Launched but idle is fine —
    the next launch uses the new files."""
    if orch is not None and name in orch.workspaces and _run_state(orch, name)["run_active"]:
        raise ValueError(f"A run is in progress on {name} — pull after it finishes (pulling changes the "
                         "project's files).")


CONFLICT_TEXT_MAX = 40_000


def conflicts(d: str, name: str) -> dict:
    """What a Pull would meet, nothing changed: {behind, ahead, unsaved: [paths],
    conflicts: [{path, text}]} — each conflicted file as git's merge leaves it,
    both sides between <<<<<<< (this robot) / ======= / >>>>>>> (GitHub) markers.
    The assistant reads this, writes the combined file, and pulls with
    ``resolved`` (pull)."""
    with _lock(d):
        if not _own(d) or not _rev(d, "HEAD"):
            raise ValueError("Save a version first.")
        remote = _fetch(d, _Auth(_repo(name)))
        head = _rev(d, "HEAD")
        ahead, behind = _counts(d, remote)
        out = {"behind": behind, "ahead": ahead, "unsaved": _changes(d), "conflicts": []}
        if not behind or _git(d, "merge-base", "--is-ancestor", head, remote, check=False)[0] == 0:
            return out
        tree, paths = _merge_tree(d, "HEAD", REF)   # the markers name the sides: HEAD (this robot), GitHub's main
        for path in paths:
            rc, text, _ = _git(d, "show", f"{tree}:{path}", check=False)
            if rc:
                text = "(deleted on one side, changed on the other — resolve with the whole file, or null to delete it)"
            out["conflicts"].append({"path": path, "text": text[:CONFLICT_TEXT_MAX]
                                     + ("\n… (cut)" if len(text) > CONFLICT_TEXT_MAX else "")})
        return out


def _resolved_commit(d: str, head: str, remote: str, tree: str, conflicted: List[str],
                     resolved: Dict[str, Optional[str]], email: str, by_ai: bool) -> str:
    """The merge commit of head and remote: git's merged tree with each conflicted
    file replaced by its resolved content (None: deleted). Built in a private
    index — the working files and the real index are untouched until the
    fast-forward after."""
    missing = sorted(set(conflicted) - set(resolved))
    extra = sorted(set(resolved) - set(conflicted))
    if missing or extra:
        raise ValueError((f"resolve every conflicted file: {', '.join(missing)}" if missing else "")
                         + ("; " if missing and extra else "")
                         + (f"not in conflict: {', '.join(extra)}" if extra else ""))
    _, gitdir, _ = _git(d, "rev-parse", "--absolute-git-dir")
    gitdir = gitdir.strip()
    idx, blob = os.path.join(gitdir, "dorna-merge.index"), os.path.join(gitdir, "dorna-merge.blob")
    env = {"GIT_INDEX_FILE": idx}
    try:
        _git(d, "read-tree", tree, secret_env=env)
        for path, text in resolved.items():
            if text is None:
                _git(d, "update-index", "--force-remove", "--", path, secret_env=env)
                continue
            with open(blob, "w") as f:
                f.write(text if text.endswith("\n") or not text else text + "\n")
            _, h, _ = _git(d, "hash-object", "-w", blob)
            _, ls, _ = _git(d, "ls-tree", head, "--", path)
            mode = ls.split()[0] if ls.strip() else "100644"
            _git(d, "update-index", "--add", "--cacheinfo", f"{mode},{h.strip()},{path}", secret_env=env)
        _, new_tree, _ = _git(d, "write-tree", secret_env=env)
    finally:
        for f in (idx, blob):
            try:
                os.remove(f)
            except OSError:
                pass
    msg = "Merged the changes made on GitHub (the overlapping edits combined)"
    if by_ai:
        msg += f"\n\nCo-authored-by: {_ai_coauthor()}"
    _, c, _ = _git(d, *_who(email), "commit-tree", new_tree.strip(), "-p", head, "-p", remote, "-m", msg)
    return c.strip()


def pull(d: str, name: str, email: str = "", resolved: Optional[Dict[str, Optional[str]]] = None,
         by_ai: bool = False) -> dict:
    """What's on GitHub brought in: a fast-forward, or both sides merged as a new
    version. Nothing changes — and the files are named — when GitHub and this
    project changed the same lines (unless ``resolved`` gives each such file's
    combined content: conflicts()), or GitHub changed a file with unsaved edits
    here. A scene/bench.example.j2 arriving without this unit's bench.j2 gets one
    (simulation on — github_import._bench). Returns {pulled, merged, conflicts,
    unsaved, bench}."""
    with _lock(d):
        if not _own(d):
            raise ValueError("Save a version first — then Pull brings GitHub's changes in.")
        auth = _Auth(_repo(name))
        remote = _fetch(d, auth)
        head = _rev(d, "HEAD")
        if head:
            _branch(d)
        if not remote or (head and _git(d, "merge-base", "--is-ancestor", remote, head, check=False)[0] == 0):
            return {"pulled": 0, "merged": False, "conflicts": []}
        _, behind = _counts(d, remote)
        if not head:                       # a history just started, nothing in it yet
            raise ValueError("Save a version first — then Pull brings GitHub's changes in.")
        ff = _git(d, "merge-base", "--is-ancestor", head, remote, check=False)[0] == 0
        tree, commit = (remote if ff else None), None
        if not ff:
            tree, clashing = _merge_tree(d, head, remote)
            if clashing and not resolved:
                return {"pulled": 0, "merged": False, "conflicts": clashing, "behind": behind}
            if clashing:
                commit = _resolved_commit(d, head, remote, tree, clashing, resolved, email, by_ai)
                _, tree, _ = _git(d, "rev-parse", f"{commit}^{{tree}}")
                tree = tree.strip()
        # unsaved edits here to a file the pull changes: git would refuse anyway — say which
        _, moved, _ = _git(d, "diff", "--name-only", head, tree)
        clash = sorted(set(_changes(d)) & set(moved.splitlines()))
        if clash:
            return {"pulled": 0, "merged": False, "conflicts": clash, "unsaved": True, "behind": behind}
        if commit:
            rc, out, err = _git(d, "merge", "--ff-only", "-q", commit, check=False)
        else:
            rc, out, err = _git(d, *_who(email), "merge", "--no-edit", "--allow-unrelated-histories",
                                "-m", "Merged the changes made on GitHub", REF, check=False)
        if rc:
            _git(d, "merge", "--abort", check=False)
            raise GitError(f"the merge didn't go: {(err or out).strip()[-300:]}")
        from gui.orchestrator.github_import import _bench
        return {"pulled": behind, "merged": not ff, "conflicts": [], "bench": _bench(d)}


# ── Every project gets its repository, with no click ────────────────────
def ensure_repo(d: str, name: str, email: str = "") -> str:
    """The project's repository made (the account server makes it on the first
    token) and given the project's versions. Never overwrites: a repository that
    already holds a main (another robot's history of the same project, or pushes
    from elsewhere) is only
    fetched, and push / pull stay the person's. Unsaved edits are never
    committed; a project with no history yet gets one, its first version."""
    with _lock(d):
        own = _own(d)
        if own and _rev(d, REF):
            return "on GitHub"
        repo = _repo(name)
        auth = _Auth(repo)
        rc, out, err = auth.git(d, "ls-remote", auth.remote, "refs/heads/main", check=False)
        if rc:
            raise GitError(f"couldn't read the project's GitHub repository: {auth.scrub(err).strip()[-300:]}")
        there = bool(out.strip())
        if own:
            if there:
                _fetch(d, auth)
                return "already on GitHub (fetched; push and pull are yours)"
            if not _rev(d, "HEAD"):
                return "no version saved yet"
    if there:
        return "already on GitHub from elsewhere (left as it is)"
    if not own:
        save(d, "First version", email)
    r = push(d, name)
    return f"pushed {r['short']}"


_auto = {"orch": None, "thread": None, "again": False, "done": set()}
_auto_lock = threading.Lock()
AUTO_DELAY_S = 20


def kick(orch=None, delay: float = AUTO_DELAY_S) -> None:
    """A background pass soon: each local project not yet on GitHub gets its
    repository (ensure_repo). Called at start, at login, and when a project is
    made, imported or copied; a pass running now runs once more after."""
    with _auto_lock:
        if orch is not None:
            _auto["orch"] = orch
        if _auto["orch"] is None:
            return
        t = _auto["thread"]
        if t and t.is_alive():
            _auto["again"] = True
            return
        _auto["thread"] = threading.Thread(target=_auto_loop, args=(delay,), name="github-auto", daemon=True)
        _auto["thread"].start()


def _auto_loop(delay: float) -> None:
    import time
    time.sleep(delay)
    while True:
        try:
            _auto_pass(_auto["orch"])
        except Exception as e:                   # noqa: BLE001 — never takes the server down
            print(f"[github] automatic repositories: {e}")
        with _auto_lock:
            if not _auto["again"]:
                _auto["thread"] = None
                return
            _auto["again"] = False


def _auto_pass(orch) -> None:
    from gui.account import account
    from gui.orchestrator import projects as P
    if not account.logged_in():
        return
    st = account.status() or {}
    acct, email = st.get("account") or "", st.get("email") or ""
    for name, ws in sorted(list(orch.workspaces.items())):
        key = (acct, name)
        if key in _auto["done"] or ws.is_remote():
            continue
        try:
            said = ensure_repo(P.project_dir(ws), name, email)
        except GitError as e:
            msg = str(e)
            if any(w in msg for w in ("Log in", "logged in", "can't be reached", "isn't connected")):
                print(f"[github] automatic repositories paused: {msg}")
                return                           # the next kick tries again
            said = f"skipped: {msg}"
        except (ValueError, OSError) as e:
            said = f"skipped: {e}"
        _auto["done"].add(key)
        print(f"[github] {name}: {said}")


# ── Auto-save: every change reaches GitHub, with no click ───────────────
_SAVED: Dict[str, dict] = {}        # project → {at, said, error} of its last auto-save


_HELD: Dict[str, str] = {}        # project dir → HEAD when GitHub refused it as behind


def autosave(d: str, name: str, email: str = "") -> Optional[str]:
    """For a project already on GitHub: unsaved changes saved as a version once
    no file changed for AUTOSAVE_QUIET_S, and what this robot has that GitHub
    hasn't pushed. GitHub ahead (another robot, a person on github.com): never
    pulled here — a project's files change only when a person presses Pull (a
    running system is never changed under it). The versions stay saved on this
    robot, the reason is kept (state(), the assistant), and the push is not
    tried again until this robot saves something new or someone pulls. None:
    nothing to do yet."""
    import time
    with _lock(d):
        if not _own(d) or not _rev(d, REF):
            return None                     # not on GitHub yet: ensure_repo's job
        paths = _changes(d)
        newest = 0.0
        for p in paths:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(d, p.split(" -> ")[-1])))
            except OSError:
                newest = time.time()        # deleted just now, or renamed: count it as fresh
        ahead, _ = _counts(d, REF)
        held = _HELD.get(os.path.realpath(d))
        if held and not paths and held == _rev(d, "HEAD"):
            return None                     # GitHub is newer; waiting for a person to pull
    if paths and time.time() - newest < AUTOSAVE_QUIET_S:
        return None
    said = []
    if paths:
        title = (draft(d).splitlines() or ["Update"])[0]
        r = save(d, f"Auto-save: {title}", email)
        said.append(f"saved {r['short']}" + (" (with Dorna AI)" if r.get("coauthor") else ""))
    elif not ahead:
        return None
    try:
        r = push(d, name)
    except GitError as e:
        if "Pull them in first" not in str(e):
            raise
        _HELD[os.path.realpath(d)] = _rev(d, "HEAD")
        raise GitError(("Saved on this robot" if said else "Not pushed") + ": GitHub has newer changes (another robot "
                       "or a person). Nothing was changed here — press Pull on the project's GitHub button when it "
                       "suits (not during a run), or ask Dorna AI to combine both; then auto-save pushes again.")
    _HELD.pop(os.path.realpath(d), None)
    said.append(f"pushed {r['short']}")
    return ", ".join(said)


def _autosave_loop() -> None:
    import time
    while True:
        time.sleep(AUTOSAVE_EVERY_S)
        try:
            _autosave_pass(_auto["orch"])
        except Exception as e:                   # noqa: BLE001 — never takes the server down
            print(f"[github] auto-save: {e}")


def _autosave_pass(orch) -> None:
    import time
    from gui.account import account
    from gui.orchestrator import projects as P
    if orch is None or not account.logged_in():
        return
    email = (account.status() or {}).get("email") or ""
    for name, ws in sorted(list(orch.workspaces.items())):
        if ws.is_remote():
            continue
        try:
            said = autosave(P.project_dir(ws), name, email)
        except (GitError, ValueError, OSError) as e:
            _SAVED[name] = {"at": time.time(), "said": None, "error": str(e)}
            if any(w in str(e) for w in ("Log in", "logged in", "can't be reached", "isn't connected")):
                return
            continue
        if said:
            _SAVED[name] = {"at": time.time(), "said": said, "error": None}
            print(f"[github] {name}: {said}")


_autosave_thread = {"t": None}


def start_autosave() -> None:
    t = _autosave_thread["t"]
    if t is None or not t.is_alive():
        _autosave_thread["t"] = threading.Thread(target=_autosave_loop, name="github-autosave", daemon=True)
        _autosave_thread["t"].start()


# ── Ignore: files that stay on this robot only ──────────────────────────
def ignore(d: str, name: str, patterns: List[str], email: str = "", by_ai: bool = False) -> dict:
    """``patterns`` (gitignore lines, e.g. "flow/" or "data/*.csv") added to the
    project's .gitignore, the files they match taken out of the versions (they
    stay on disk, on this robot only), saved as a version and pushed. A path
    already in the history stays in that history — only later versions leave
    it out."""
    pats = [str(p).strip() for p in patterns or [] if str(p).strip()]
    if not pats or any("\n" in p or p.startswith("!") for p in pats):
        raise ValueError("patterns: gitignore lines such as flow/ or data/*.csv (no ! lines)")
    with _lock(d):
        if not _own(d):
            raise ValueError("The project has no version history yet — save a version first.")
        gi = os.path.join(d, ".gitignore")
        have = open(gi).read() if os.path.exists(gi) else ""
        new = [p for p in pats if p not in have.splitlines()]
        if new:
            with open(gi, "a") as f:
                f.write(("" if not have or have.endswith("\n") else "\n")
                        + "# kept on this robot only\n" + "\n".join(new) + "\n")
        _, tracked, _ = _git(d, "ls-files", "-ci", "--exclude-standard", "-z")
        gone = [p for p in tracked.split("\0") if p]
        for i in range(0, len(gone), 200):
            _git(d, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *gone[i:i + 200])
    r = save(d, "Keep on this robot only: " + ", ".join(pats), email, by_ai=by_ai)
    out = {"ignored": pats, "untracked": gone, "saved": r["short"]}
    if _rev(d, REF):
        out["pushed"] = push(d, name)["short"]
    return out


# ── People's own GitHub accounts on the repository ──────────────────────
def _access_call(method: str, body: dict) -> dict:
    from gui.account import account
    from gui.account.client import _http
    tok = account.token()
    if not tok:
        raise GitError("Log in to use GitHub.")
    try:
        code, j = _http(method, "/s/device/api/github/access", body, token=tok, timeout=TOKEN_TIMEOUT_S)
    except OSError:
        raise GitError("The Dorna account server can't be reached — check this robot's network.")
    if code != 200 or not isinstance(j, dict):
        raise GitError((j or {}).get("error") if isinstance(j, dict) else f"the account server answered {code}")
    return j


def access(name: str) -> dict:
    """{url, people: [{user, can_edit, invited}]} — who has the repository on github.com."""
    return _access_call("POST", {"project": name, "cmd": "list"})


def grant(name: str, user: str, can_edit: bool = False) -> dict:
    """Invite a GitHub user to the project's repository (they accept the email GitHub sends)."""
    return _access_call("POST", {"project": name, "cmd": "add", "user": user, "can_edit": bool(can_edit)})


def revoke(name: str, user: str) -> dict:
    return _access_call("POST", {"project": name, "cmd": "remove", "user": user})


# ── the routes: /orchestrator/api/workspace/<n>/github ───────────────────────────
class GitHubHandler(AuthedHandler):
    """``GET  …/github?fetch=1``  the project against its repository (state())
    ``POST …/github``  ``{cmd: draft|save|push|pull, message?, push?}``,
                       ``{cmd: access}``, ``{cmd: grant, user, can_edit?}``, ``{cmd: revoke, user}``

    Logged in only (401 {error: "login required"}); a project on another
    node is refused — its folder is there."""

    def initialize(self, orch):
        self.orch = orch

    def _dir(self, name):
        from gui.orchestrator import projects as P
        ws = self.orch.workspaces.get(name)
        if ws is None:
            raise ValueError(f"No project {name}.")
        if ws.is_remote():
            raise ValueError("This project is on another robot — open its page there.")
        return P.project_dir(ws)

    def _gate(self):
        from gui.account import account
        if not self.ensure_auth():
            return False
        if not account.logged_in():
            self.set_status(401)
            self.write({"error": "login required"})
            return False
        return True

    async def _off(self, fn, *a):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *a)

    async def _email(self):
        from gui.account import account
        return (await self._off(account.status)).get("email") or ""

    async def get(self, name):
        if not self._gate():
            return
        try:
            d = self._dir(name)
            out = await self._off(state, d, name, self.get_argument("fetch", "1") != "0")
            out.update(await asyncio.get_running_loop().run_in_executor(_status_pool, _run_state, self.orch, name))
            self.write(out)
        except (GitError, ValueError, OSError) as e:
            self.set_status(400)
            self.write({"error": str(e)})

    async def post(self, name):
        if not self._gate():
            return
        try:
            b = json.loads(self.request.body.decode() or "{}")
            if not isinstance(b, dict):
                raise ValueError("The request body is not a JSON object.")
            d, cmd = self._dir(name), b.get("cmd")
            if cmd == "draft":
                out = {"message": await self._off(draft, d)}
            elif cmd == "save":
                out = await self._off(save, d, str(b.get("message") or ""), await self._email())
                if b.get("push"):
                    try:
                        out["github"] = await self._off(push, d, name)
                    except (GitError, ValueError) as e:
                        out["push_error"] = str(e)
            elif cmd == "push":
                out = await self._off(push, d, name)
            elif cmd == "pull":
                await asyncio.get_running_loop().run_in_executor(_status_pool, pull_guard, self.orch, name)
                out = await self._off(pull, d, name, await self._email())
            elif cmd == "access":
                out = await self._off(access, name)
            elif cmd == "grant":
                out = await self._off(grant, name, str(b.get("user") or ""), bool(b.get("can_edit")))
            elif cmd == "revoke":
                out = await self._off(revoke, name, str(b.get("user") or ""))
            else:
                raise ValueError("cmd: draft, save, push, pull, access, grant or revoke")
            self.write(out)
        except (GitError, ValueError, OSError) as e:
            self.set_status(400)
            self.write({"error": str(e)})


def github_routes(orch):
    """The GitHub panel's routes, for gui/server.py make_app() — and, logged in,
    the first automatic pass (kick)."""
    from gui.account import account
    _auto["orch"] = orch
    if account.logged_in():
        kick(orch, delay=60)
    start_autosave()
    from gui.orchestrator.github_import import ImportHandler
    return [(r"/orchestrator/api/workspace/([^/]+)/github", GitHubHandler, dict(orch=orch)),
            (r"/orchestrator/api/import_github", ImportHandler, dict(orch=orch))]
