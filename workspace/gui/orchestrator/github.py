"""A project's versions on GitHub: one private repository per project in
Dorna's organization, ``<account>_<project>`` — shared by every system on the
account that has a project of that name.

The account server holds the GitHub App; for each push or fetch this system
asks it (``POST /s/device/api/github/token``, the account's bearer token) for
a short-lived token that reaches that one repository only. The token goes to
git as an ``http.extraHeader`` through the process environment
(``GIT_CONFIG_COUNT``) — never on a command line, never in ``.git/config`` —
and is scrubbed from every message.

A project's first version goes to GitHub by itself (first_version(): only
while GitHub has nothing for it). After that nothing reaches GitHub on its own:
a person saves (Save to GitHub — a version and its push, in one step) when they
choose, and the card shows a project with changes not saved to GitHub
(summary()). A project's files on the robot are always saved as they are;
GitHub holds the versions people chose to keep.

    first_version(dir, name)     a project GitHub has nothing for: its first version
                                 saved and pushed (kick(): every local project, in
                                 the background — at start, login, make, import)
    summary(dir)                 {unsaved, changes, ahead, linked} — local only, no network
    state(dir, name, fetch)      {git, changes, ahead, behind, url, versions, ...}
    draft(dir)                   what changed, in words — the Save to GitHub text
    save(dir, message, email, name)  everything as one commit; a project with no
                                 history starts one (on top of the repository's
                                 versions when the old builder website made it)
    push(dir, name)              the saved versions (HEAD) to the repository's main
    pull(dir, name, email)       its main fetched and merged — or, when both sides
                                 changed the same lines, nothing changed and the
                                 files named (conflicts() + pull(resolved=…): the
                                 assistant combines them)
    ignore(dir, name, patterns)  patterns added to .gitignore and those files taken
                                 out of the versions — they stay on this system only
    mark_ai(dir)                 the assistant changed files here: the next version
                                 names Dorna AI as co-author
    access(name) / grant(name, user, can_edit) / revoke(name, user)
                                 people's own GitHub accounts on the repository

A project added from a link to a repository already in Dorna's organization
(github.com/dorna-robotics/<repo>) keeps that repository: link() notes it in
the project's own .git/config (``workspace.githubRepo``, and the branch it
came on as ``workspace.githubBranch``), and every fetch, pull and push goes
there instead of to ``<account>_<project>``. The token is asked for that
repository by name (``repo``); Dorna's agent reaches every repository in the
organization. Its name is never changed by a project rename. Ticking "Create
a new repository for it" on the import leaves it unlinked, like any other.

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
import re
import shutil
import threading
from typing import Dict, List, Optional

from gui.orchestrator.handlers import AuthedHandler, _run_state, _status_pool
from gui.orchestrator.project_git import GitError, _commit, _git

REF = "refs/remotes/dorna/main"
ORG = "dorna-robotics"
LINK_KEY, BRANCH_KEY = "workspace.githubRepo", "workspace.githubBranch"
_ORG_URL_RE = re.compile(r"^(?:https://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
                         + ORG + r"/([\w.-]+?)(?:\.git)?/?$", re.I)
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

_LOCKS: Dict[str, threading.Lock] = {}
_URLS: Dict[str, str] = {}          # project → its repository's page (shown before a check)


def _lock(d: str) -> threading.Lock:
    return _LOCKS.setdefault(os.path.realpath(d), threading.Lock())


# ── a repository already in Dorna's organization ────────────────────────
def org_repo(url: str) -> Optional[str]:
    """"dorna-robotics/<repo>" when ``url`` links a repository in Dorna's
    organization on GitHub, else None."""
    m = _ORG_URL_RE.match((url or "").strip())
    return f"{ORG}/{m.group(1)}" if m else None


def link(d: str, repo: str) -> None:
    """The project in ``d`` keeps ``repo`` (dorna-robotics/<repo>) as its GitHub
    repository, on the branch it was cloned on."""
    _git(d, "config", LINK_KEY, repo)
    rc, branch, _ = _git(d, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    _git(d, "config", BRANCH_KEY, branch.strip() if rc == 0 and branch.strip() else "main")


def linked(d: str) -> str:
    """The organization repository the project keeps ("" when it has its own)."""
    if not d or not os.path.isdir(os.path.join(d, ".git")):
        return ""
    rc, out, _ = _git(d, "config", "--get", LINK_KEY, check=False)
    return out.strip() if rc == 0 else ""


def _linked_branch(d: str) -> str:
    rc, out, _ = _git(d, "config", "--get", BRANCH_KEY, check=False)
    return (out.strip() if rc == 0 else "") or "main"


# ── the account server's token ──────────────────────────────────────────
def _repo(name: str, d: str = "", repo: str = "") -> dict:
    """{url, remote, token, expires_at, branch} for this project's repository:
    its own ``<account>_<project>``, or the organization repository it keeps
    (linked, or ``repo`` for one not downloaded yet)."""
    repo = repo or linked(d)
    from gui.account import account
    from gui.account.client import _http
    tok = account.token()
    if not tok:
        account.register_soon()
        raise GitError("This system isn't connected to Dorna yet — it connects by itself once it's online.")
    try:
        code, j = _http("POST", "/s/device/api/github/token",
                        {"project": name, **({"repo": repo} if repo else {})}, token=tok,
                        timeout=TOKEN_TIMEOUT_S)
    except OSError:
        raise GitError("The Dorna account server can't be reached — check this system's network.")
    if code == 401:
        account.invalidate()
        account.register_soon()
        raise GitError("This system's connection to Dorna was reset — it reconnects by itself; try again in a minute.")
    if code != 200 or not isinstance(j, dict) or not j.get("token"):
        raise GitError((j or {}).get("error") if isinstance(j, dict) else f"the account server answered {code}")
    if repo:                                 # the repository it keeps, whatever the server named
        j = {**j, "url": f"https://github.com/{repo}", "remote": f"https://github.com/{repo}.git",
             "branch": _linked_branch(d) if d else "main"}
    _URLS[name] = j.get("url") or ""
    return j


def clone_auth(repo: str) -> "_Auth":
    """The token for downloading ``repo`` (dorna-robotics/<repo>, private): what
    git needs to clone it — the token stays in the environment, never in the
    clone's config."""
    return _Auth(_repo(repo.split("/", 1)[-1], repo=repo))


def rename_repo(old: str, new: str) -> str:
    """The project's GitHub repository follows its rename. Returns "" when done (or there's
    nothing on GitHub to rename), else why GitHub keeps the old name — the rename itself
    still goes ahead. Raises GitError only when GitHub already has a project called `new`."""
    from gui.account import account
    from gui.account.client import _http
    tok = account.token()
    if not tok:
        return ""
    try:
        code, j = _http("POST", "/s/device/api/github/rename", {"from": old, "to": new}, token=tok,
                        timeout=TOKEN_TIMEOUT_S)
    except OSError:
        return "the Dorna account server can't be reached"
    except Exception as ex:                 # noqa: BLE001 — never in the way of the rename
        return str(ex)[:200] or "GitHub didn't answer"
    if code == 409:
        raise GitError((j or {}).get("error") or f"GitHub already has a project named {new}.")
    if code == 200:
        _URLS.pop(old, None)
        return ""
    if code == 404:                         # an older account server: no rename there
        return "the account server can't rename GitHub projects yet"
    return ((j or {}).get("error") if isinstance(j, dict) else "") or f"the account server answered {code}"


class _Auth:
    """The token as git's extra header, and the scrubber for what git says."""

    def __init__(self, repo: dict):
        self.remote = repo["remote"]
        self.branch = repo.get("branch") or "main"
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
    rc, _, err = auth.git(d, "fetch", "--no-tags", "-q", auth.remote, f"+refs/heads/{auth.branch}:{REF}", check=False)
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
        raise GitError(f"This project is inside a bigger git repository ({top}). Make a copy of it "
                       "to give it a version history of its own.")
    return True


# What the Workspace derives for itself in a project (its thumbnail, the
# scene's backups): never a change of the project. A project saved before
# .workspace/ was ignored still has them in its versions; the next save
# takes them out.
DERIVED = ".workspace/"


def _changes(d: str) -> List[str]:
    _, st, _ = _git(d, "status", "--porcelain", "--untracked-files=all")
    paths = [l[3:].strip().strip('"') for l in st.splitlines() if l.strip()]
    return [p for p in paths if not p.split(" -> ")[-1].startswith(DERIVED)]


def _exclude_derived(d: str) -> None:
    """``.workspace/`` out of git's view in this copy (.git/info/exclude):
    an older project's .gitignore doesn't list it."""
    ex = os.path.join(d, ".git", "info", "exclude")
    try:
        have = open(ex).read() if os.path.exists(ex) else ""
        if DERIVED not in have.split():
            os.makedirs(os.path.dirname(ex), exist_ok=True)
            with open(ex, "a") as f:
                f.write(("" if have.endswith("\n") or not have else "\n") + DERIVED + "\n")
    except OSError:
        pass


def _branch(d: str) -> str:
    rc, b, _ = _git(d, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    if rc:
        raise GitError("The project isn't on a branch (detached HEAD) — check a branch out first.")
    return b.strip()


DORNA_AUTHOR = ("Dorna Robotics", "support@dorna.ai")


def _who(email: str) -> List[str]:
    """The version's author: this system (its name, else its ID — the system is the
    account) — or, on a Dorna system, Dorna Robotics. A person's email given by an
    older caller is used only when the system isn't known yet."""
    from gui.account import account
    if (account.status() or {}).get("is_admin"):
        name, email = DORNA_AUTHOR
    else:
        sy = account.system()
        if sy.get("id"):
            name, email = sy["label"], f"{sy['id']}@systems.dorna.ai"
        else:
            email = email if email and "@" in email else "workspace@dorna.ai"
            name = email.split("@")[0]
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]


def _log(d: str, n: int = 50) -> List[dict]:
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


def summary(d: str) -> dict:
    """Is everything in this project on GitHub — from the project's own git only
    (no network): {unsaved: bool, changes: n files, ahead: n versions not pushed,
    linked: has it been on GitHub}. As of the last save or check."""
    with _lock(d):
        try:
            own = _own(d)
        except GitError:
            return {"unsaved": False, "changes": 0, "ahead": 0, "linked": False, "error": "inside another repository"}
        held = _held(d)                # waits for a person's Save to GitHub (no first version by itself)
        if not own:
            return {"unsaved": True, "changes": 0, "ahead": 0, "linked": False, "held": held}
        remote = _rev(d, REF)
        changes = len(_changes(d))
        ahead = _counts(d, remote)[0] if remote else (1 if _rev(d, "HEAD") else 0)
        return {"unsaved": bool(changes or ahead or not remote), "changes": changes, "ahead": ahead,
                "linked": bool(remote), "held": held}


def state(d: str, name: str, fetch: bool = True) -> dict:
    """The project against its GitHub repository (fetched first when ``fetch``;
    when that fails, ``github_error`` says why and the rest is the last known)."""
    with _lock(d):
        own = _own(d)
        out = {"git": own, "url": _URLS.get(name, ""), "checked": False, "changes": [],
               "versions": [], "ahead": 0, "behind": 0, "on_github": False, "origin": "",
               "held": _held(d)}
        remote = None
        if fetch:                      # GitHub out of reach: the project's own state still shows
            try:
                repo = _repo(name, d)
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


def _held(d: str) -> bool:
    """Imported with "Also save it to GitHub" unticked: no version goes to GitHub by
    itself (the hold is listed outside the project: projects.hold_github)."""
    from gui.orchestrator.projects import github_held
    return github_held(d)


def _release(d: str) -> None:
    """A person saved it: from now on it is a project like any other."""
    from gui.orchestrator.projects import release_github
    release_github(d)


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


def _start(d: str, name: str) -> None:
    """A new history. When the project's repository already holds versions the
    old builder website made, this one continues them: main points at GitHub's
    main and the index holds its files, so the first save is the robot's copy
    as the next version on top (a fast-forward; the working files untouched).
    A repository another system made is left alone — the save stays here, and
    the push says GitHub has other changes (Ask Dorna AI: pull + combine)."""
    _git(d, "init", "-q", "-b", "main")
    if not name:
        return
    try:
        repo = _repo(name, d)
        if repo.get("made_by") != "website":
            return
        remote = _fetch(d, _Auth(repo))
    except GitError:
        return                              # offline: a history of its own; the push says the rest
    if remote:
        _git(d, "update-ref", "refs/heads/main", remote)
        _git(d, "read-tree", remote)


def save(d: str, message: str, email: str = "", by_ai: bool = False, name: str = "") -> dict:
    """The project as it is, as one commit with ``message``. A project with no
    history yet starts one (_start; and a .gitignore, if it has none). When the
    assistant changed files since the last version (mark_ai), or saves it
    itself (by_ai), Dorna AI is the commit's co-author."""
    message = (message or "").strip()
    if not message:
        raise ValueError("A version needs a message.")
    with _lock(d):
        started = not _own(d)
        if started:
            _start(d, name)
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
            h = _rev(d, "HEAD")
            if started and h:                # the robot's copy is the website's last version as it is
                return {"rev": h, "short": h[:7], "coauthor": None}
            raise ValueError("Nothing changed since the last version.")
        rd = os.path.realpath(d)
        ai = by_ai or rd in _AI_PENDING or os.path.exists(_ai_marker(d))
        if ai:
            message += f"\n\nCo-authored-by: {_ai_coauthor()}"
        _release(d)                          # a person's save: the import's hold ends (never versioned)
        _git(d, "rm", "-r", "-q", "--cached", "--ignore-unmatch", DERIVED.rstrip("/"))
        _exclude_derived(d)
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


# ── Restore: an earlier version's files, as a new version ───────────────
def restore(d: str, rev: str, email: str = "", name: str = "") -> dict:
    """The project's files back to how they were in the version ``rev`` (one in its
    history), saved as a NEW version on top — the history keeps everything, the version
    restored from included. Changes not saved yet are saved as a version first, so
    nothing is lost. Untracked-and-ignored files (records, bench.j2) aren't touched."""
    rev = str(rev or "").strip()
    if not rev or not all(c in "0123456789abcdef" for c in rev.lower()):
        raise ValueError("Which version? (its id)")
    before = None
    with _lock(d):
        if not _own(d) or not _rev(d, "HEAD"):
            raise ValueError("This project has no saved versions yet.")
        full = _rev(d, rev)
        if not full or _git(d, "merge-base", "--is-ancestor", full, "HEAD", check=False)[0]:
            raise ValueError("That version isn't in this project's history.")
        unsaved = bool(_changes(d))
        title = _git(d, "log", "-1", "--format=%s", full)[1].strip()
        when = _git(d, "log", "-1", "--format=%cd", "--date=format:%b %d, %Y", full)[1].strip()
    if unsaved:                       # nothing lost: what's here now is a version first
        before = save(d, f"Before restoring \"{title}\" ({full[:7]})", email, False, name)["short"]
    with _lock(d):
        _branch(d)
        if _git(d, "rev-parse", f"{full}^{{tree}}")[1].strip() == _git(d, "rev-parse", "HEAD^{tree}")[1].strip():
            raise ValueError("The project is already exactly like that version.")
        _git(d, "read-tree", "-u", "--reset", full)        # index and files as they were; later files go
        _git(d, *_who(email), "commit", "-q", "-m",
             f"Restore \"{title}\" ({full[:7]}, {when})\n\nThe project's files as they were in {full[:7]}.")
        h = _rev(d, "HEAD") or ""
        return {"rev": h, "short": h[:7], "restored": full[:7], "saved_first": before}


# ── Push / Pull ─────────────────────────────────────────────────────────
def push(d: str, name: str) -> dict:
    """The saved versions (HEAD) to the repository's main."""
    with _lock(d):
        if not _own(d) or not _rev(d, "HEAD"):
            raise ValueError("Save a version first — there is nothing to push yet.")
        _branch(d)
        repo = _repo(name, d)
        auth = _Auth(repo)
        rc, out, err = auth.git(d, "push", "--porcelain", auth.remote, f"HEAD:refs/heads/{auth.branch}", check=False)
        if rc:
            text = auth.scrub(err or out)
            if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
                raise GitError("GitHub has changes this system doesn't have (saved from another system or by a "
                               "person) — the version is saved here; Ask Dorna AI to combine both, or Pull, "
                               "then save to GitHub again.")
            raise GitError(f"push failed: {text.strip()[-300:]}")
        h = _rev(d, "HEAD")
        _git(d, "update-ref", REF, h)
        _release(d)                          # on GitHub now: an import's hold has ended
        return {"url": repo.get("url"), "rev": h, "short": h[:7]}


# ── The first version: by itself, once ──────────────────────────────────
def first_version(d: str, name: str, email: str = "") -> str:
    """A project GitHub has nothing for gets its first version there: saved (a
    project with no history) and pushed. A repository that already has versions is
    joined (_continue_website): the old website's alone get this system's copy on
    top; anyone else's leave the differences for a person's Save or Pull. A project with versions of its own only has them pushed.
    A project imported with "Also save it to GitHub" unticked (projects.hold_github)
    is left alone until a person's Save to GitHub."""
    if _held(d):
        return "left for a person's Save to GitHub (imported without saving to GitHub)"
    with _lock(d):
        own = _own(d)
        if own and _rev(d, REF):
            _, subj, _ = _git(d, "log", "--format=%s", f"{REF}..HEAD", check=False)
            if not subj.strip() or set(subj.split("\n")) - set(AUTO_TITLES):
                return "on GitHub"               # anything a person saved is pushed by a person
            unpushed = True                      # the first version, its push cut short
        else:
            unpushed = False
    if unpushed:
        return f"pushed {push(d, name)['short']}"
    with _lock(d):
        auth = _Auth(_repo(name, d))
        rc, out, err = auth.git(d, "ls-remote", auth.remote, f"refs/heads/{auth.branch}", check=False)
        if rc:
            raise GitError(f"couldn't read the project's GitHub repository: {auth.scrub(err).strip()[-300:]}")
        there = bool(out.strip())
        if own and there:
            _fetch(d, auth)
            return "already on GitHub (fetched)"
        if own and not _rev(d, "HEAD"):
            return "no version yet"
    if there:
        return _continue_website(d, name, email)
    if not own:
        save(d, AUTO_TITLES[0], email, name=name)
    return f"pushed {push(d, name)['short']}"


WEBSITE_AUTHOR = "builder@dorna.ai"          # the old builder website's versions
AUTO_TITLES = ("First version", "This robot's copy")   # the only versions saved by themselves


def _continue_website(d: str, name: str, email: str) -> str:
    """A repository that already has versions: the project joins its history,
    as a project added from a GitHub link does — main is GitHub's main and the
    index its files; the robot's own files are untouched. When the history is
    only the old builder website's, the robot's copy goes on top as the next
    version and is pushed (a fast-forward, history kept). When a person or
    another system pushed there, where the robot's files differ is left as
    changes not saved, for a person's Save to GitHub or Pull."""
    with _lock(d):
        if _own(d):
            return "on GitHub"
        _git(d, "init", "-q", "-b", "main")
        try:
            top = _fetch(d, _Auth(_repo(name, d)))
        except GitError:
            shutil.rmtree(os.path.join(d, ".git"), ignore_errors=True)   # made just now
            raise
        if not top:
            shutil.rmtree(os.path.join(d, ".git"), ignore_errors=True)
            return "GitHub's repository is empty now — next pass"
        _git(d, "update-ref", "refs/heads/main", top)
        _git(d, "read-tree", top)
        with open(os.path.join(d, ".git", "info", "exclude"), "a") as f:
            f.write(IGNORE)                      # run data, keys, bench.j2: never in a version, whatever its .gitignore says
        authors = set(_git(d, "log", "--format=%ae", top)[1].split())
        if authors - {WEBSITE_AUTHOR}:
            n = len(_changes(d))
            return ("linked to GitHub's versions" + (f"; {n} changed here, left for Save to GitHub or Pull" if n else ""))
        gi = os.path.join(d, ".gitignore")
        if not os.path.exists(gi):
            with open(gi, "w") as f:
                f.write(IGNORE)
    try:
        save(d, AUTO_TITLES[1], email, name=name)
    except ValueError:
        pass                                     # the robot's copy is the website's version as it is
    return f"continued the website's history, pushed {push(d, name)['short']}"


_first = {"orch": None, "thread": None, "again": False, "done": set()}
_first_lock = threading.Lock()
FIRST_DELAY_S = 20


def kick(orch=None, delay: float = FIRST_DELAY_S) -> None:
    """A background pass soon: each local project GitHub has nothing for gets
    its first version (first_version). A pass running now runs once more after."""
    with _first_lock:
        if orch is not None:
            _first["orch"] = orch
        if _first["orch"] is None:
            return
        t = _first["thread"]
        if t and t.is_alive():
            _first["again"] = True
            return
        _first["thread"] = threading.Thread(target=_first_loop, args=(delay,), name="github-first", daemon=True)
        _first["thread"].start()


def _first_loop(delay: float) -> None:
    import time
    time.sleep(delay)
    while True:
        try:
            _first_pass(_first["orch"])
        except Exception as e:                   # noqa: BLE001 — never takes the server down
            print(f"[github] first versions: {e}")
        with _first_lock:
            if not _first["again"]:
                _first["thread"] = None
                return
            _first["again"] = False


def _first_pass(orch) -> None:
    from gui.account import account
    from gui.orchestrator import projects as P
    if not account.logged_in():
        return
    st = account.status() or {}
    acct, email = st.get("account") or "", st.get("email") or ""
    for name, ws in sorted(list(orch.workspaces.items())):
        key = (acct, name)
        if key in _first["done"] or ws.is_remote() or ws.sandbox_of:
            continue
        try:
            said = first_version(P.project_dir(ws), name, email)
        except GitError as e:
            msg = str(e)
            if any(w in msg for w in ("isn't connected", "was reset", "can't be reached")):
                print(f"[github] first versions paused: {msg}")
                return                           # the next kick tries again
            said = f"skipped: {msg}"
        except (ValueError, OSError) as e:
            said = f"skipped: {e}"
        _first["done"].add(key)
        print(f"[github] {name}: {said}")


def _merge_tree(d: str, a: str, b: str):
    """git's three-way merge of two commits, the files untouched: (tree, conflicted files)."""
    rc, out, err = _git(d, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                        "--allow-unrelated-histories", a, b, check=False)
    lines = [l for l in out.splitlines() if l.strip()]
    if rc not in (0, 1) or not lines:
        raise GitError(f"git merge-tree: {err.strip()[:300]}")
    return lines[0], (lines[1:] if rc == 1 else [])


# ── the Version panel (project_git) for a project linked through Dorna's GitHub ──
def dorna_linked(d: str) -> bool:
    """The project is its own repository with no ``origin`` of its own: its
    remote is Dorna's GitHub, reached with the robot's short-lived key."""
    try:
        if not _own(d):
            return False
    except GitError:
        return False
    return _git(d, "remote", "get-url", "origin", check=False)[0] != 0


def panel_version(d: str, name: str, fetch: bool = True) -> dict:
    """project_git.version's answer, against Dorna's GitHub: fetched with the
    robot's key; Get latest is the safe pull (pull), never a reset."""
    from gui.orchestrator import project_git
    ok, err = None, ""
    if fetch:
        try:
            with _lock(d):
                _fetch(d, _Auth(_repo(name, d)))
            ok = True
        except GitError as e:
            ok, err = False, str(e)
    info = project_git.version(d, fetch=False, ref="dorna/main" if _rev(d, REF) else None)
    info.update(url=_URLS.get(name) or "Dorna's GitHub", reachable=ok, fetch_error=err, dorna=True,
                versions=_log(d) if _rev(d, "HEAD") else [])
    return info


DORNA_PLAN = ["Pull the changes from GitHub (this system's unsaved edits are kept; "
              "nothing changes if both sides edited the same lines)"]


def panel_update(d: str, name: str, email: str) -> dict:
    from gui.orchestrator import project_git
    before = project_git.version(d, fetch=False, ref="dorna/main" if _rev(d, REF) else None)
    r = pull(d, name, email)
    if r.get("conflicts"):
        why = ("this system has unsaved edits to" if r.get("unsaved") else "both sides changed the same lines in")
        raise GitError(f"Nothing changed: {why} {', '.join(r['conflicts'])}. "
                       "Use the GitHub button on the project's card (Ask Dorna AI) to combine them.")
    after = panel_version(d, name, fetch=False)
    return {"ran": DORNA_PLAN, "from": before["head"], "to": after["head"], "stash": None, "backup": None,
            "version": after}


def pull_guard(orch, name: str) -> None:
    """Pull and Restore change the project's files: never while a run is in progress (the
    buttons and the assistant ask here first). Launched but idle is fine —
    the next launch uses the new files."""
    if orch is not None and name in orch.workspaces and _run_state(orch, name)["run_active"]:
        raise ValueError(f"A run is in progress on {name} — try again after it finishes (this changes the "
                         "project's files).")


CONFLICT_TEXT_MAX = 40_000


def conflicts(d: str, name: str) -> dict:
    """What a Pull would meet, nothing changed: {behind, ahead, unsaved: [paths],
    conflicts: [{path, text}]} — each conflicted file as git's merge leaves it,
    both sides between <<<<<<< (this system) / ======= / >>>>>>> (GitHub) markers.
    The assistant reads this, writes the combined file, and pulls with
    ``resolved`` (pull)."""
    with _lock(d):
        if not _own(d) or not _rev(d, "HEAD"):
            raise ValueError("Save a version first.")
        remote = _fetch(d, _Auth(_repo(name, d)))
        head = _rev(d, "HEAD")
        ahead, behind = _counts(d, remote)
        out = {"behind": behind, "ahead": ahead, "unsaved": _changes(d), "conflicts": []}
        if not behind or _git(d, "merge-base", "--is-ancestor", head, remote, check=False)[0] == 0:
            return out
        tree, paths = _merge_tree(d, "HEAD", REF)   # the markers name the sides: HEAD (this system), GitHub's main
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
        auth = _Auth(_repo(name, d))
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


# ── Ignore: files that stay on this system only ──────────────────────────
def ignore(d: str, name: str, patterns: List[str], email: str = "", by_ai: bool = False) -> dict:
    """``patterns`` (gitignore lines, e.g. "flow/" or "data/*.csv") added to the
    project's .gitignore, the files they match taken out of the versions (they
    stay on disk, on this system only), saved as a version and pushed. A path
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
                        + "# kept on this system only\n" + "\n".join(new) + "\n")
        _, tracked, _ = _git(d, "ls-files", "-ci", "--exclude-standard", "-z")
        gone = [p for p in tracked.split("\0") if p]
        for i in range(0, len(gone), 200):
            _git(d, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *gone[i:i + 200])
    r = save(d, "Keep on this system only: " + ", ".join(pats), email, by_ai=by_ai, name=name)
    out = {"ignored": pats, "untracked": gone, "saved": r["short"]}
    if _rev(d, REF):
        out["pushed"] = push(d, name)["short"]
    return out


# ── the routes: /orchestrator/api/workspace/<n>/github ───────────────────────────
class GitHubHandler(AuthedHandler):
    """``GET  …/github?fetch=1``  the project against its repository (state())
    ``POST …/github``  ``{cmd: draft|save|push|pull, message?}`` (save: the version and its push),
                       ``{cmd: restore, rev}`` (an earlier version's files as a new version, pushed)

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
            raise ValueError("This project is on another system — open its page there.")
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
            elif cmd == "save":                 # Save to GitHub: the version, then its push
                out = await self._off(save, d, str(b.get("message") or ""), await self._email(), False, name)
                try:
                    out["github"] = await self._off(push, d, name)
                except (GitError, ValueError) as e:
                    out["push_error"] = str(e)
            elif cmd == "push":
                out = await self._off(push, d, name)
            elif cmd == "pull":
                await asyncio.get_running_loop().run_in_executor(_status_pool, pull_guard, self.orch, name)
                out = await self._off(pull, d, name, await self._email())
            elif cmd == "restore":              # an earlier version's files, as a new version, then its push
                await asyncio.get_running_loop().run_in_executor(_status_pool, pull_guard, self.orch, name)
                out = await self._off(restore, d, str(b.get("rev") or ""), await self._email(), name)
                try:
                    out["github"] = await self._off(push, d, name)
                except (GitError, ValueError) as e:
                    out["push_error"] = str(e)
                st = await asyncio.get_running_loop().run_in_executor(_status_pool, _run_state, self.orch, name)
                out["launched"] = bool(st.get("launched"))
            else:
                raise ValueError("cmd: draft, save, push, pull or restore")
            self.write(out)
        except (GitError, ValueError, OSError) as e:
            self.set_status(400)
            self.write({"error": str(e)})


class GitHubSummaryHandler(AuthedHandler):
    """``GET /orchestrator/api/github_summary`` → {project: summary()} for the
    cards' GitHub buttons (a dot: changes not saved to GitHub). Local git only;
    {} while logged out (GitHub needs the login)."""

    def initialize(self, orch):
        self.orch = orch

    def _all(self):
        from gui.orchestrator import projects as P
        out = {}
        for name, ws in list(self.orch.workspaces.items()):
            if ws.is_remote() or ws.sandbox_of:
                continue
            try:
                out[name] = summary(P.project_dir(ws))
            except (GitError, ValueError, OSError):
                pass
        if any(not s["linked"] and n not in {k[1] for k in _first["done"]} for n, s in out.items()):
            kick(self.orch, delay=0)         # a project added since: its first version
        return out

    async def get(self):
        from gui.account import account
        if not self.ensure_auth():
            return
        self.write(await asyncio.get_running_loop().run_in_executor(None, self._all)
                   if account.logged_in() else {})


def github_routes(orch):
    """The GitHub panel's routes, for gui/server.py make_app() — and, logged in,
    the first pass (kick)."""
    from gui.account import account
    from gui.orchestrator.github_import import ImportHandler
    _first["orch"] = orch
    if account.logged_in():
        kick(orch, delay=60)
    return [(r"/orchestrator/api/workspace/([^/]+)/github", GitHubHandler, dict(orch=orch)),
            (r"/orchestrator/api/github_summary", GitHubSummaryHandler, dict(orch=orch)),
            (r"/orchestrator/api/import_github", ImportHandler, dict(orch=orch))]
