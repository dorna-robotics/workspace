"""A project from a GitHub link — the Add Workspace dialog's "GitHub link".

    parse(link)                       (owner, repo) of a github.com link
    import_project(orch, link, name, label)
                                      cloned into the projects folder and added;
                                      or {need_key, key, add_url} when GitHub
                                      wants this system's key first

How this system gets into a private repository — with no invitation to accept
and no GitHub account of its own:

* **The account's own Dorna repositories** (``dorna-builder/<account>_<project>``):
  the account server's one-hour token, as for every push. The clone *is* the
  project's Dorna repository; nothing else to set up.
* **Another system's Dorna repository** (a project moved from one system to
  another): a read-only token, given when a GitHub account linked to this system
  is on that repository. The project becomes this system's own: its first version
  goes to this system's repository, which the people linked here get.
* **A repository of the customer's own**: a **deploy key**. The robot makes an
  SSH key for that one repository (``~/.ssh/dorna_deploy/<owner>_<repo>``) and
  shows its public half; the repository's owner adds it under Settings →
  Deploy keys (tick "Allow write access" only if the robot should push there).
  It works at once, reaches that one repository only, and the owner removes it
  whenever they like. GitHub allows a deploy key on one repository only — hence
  one key per repository, and an ``~/.ssh/config`` host (``github-<owner>-<repo>``)
  naming it, so the clone's origin works for every later git command too (Get
  latest included) with no extra settings.
* **Public**: no key.

The clone keeps its link as ``origin``. Like every project, its first version
goes to the account's own Dorna repository by itself; Save to GitHub the rest.

Per-unit values: a clone that brings ``scene/bench.example.j2`` but no
``scene/bench.j2`` (git-ignored — this unit's addresses) gets one copied from
the example with simulation on, so the new unit never drives another unit's
hardware; its own addresses go in before it leaves simulation.
"""
from __future__ import annotations

import asyncio
import json
import os
import pwd
import re
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from gui.orchestrator.handlers import AuthedHandler
from gui.orchestrator.project_git import GitError, _git

DORNA_ORG = "dorna-builder"
CLONE_TIMEOUT_S = 600
# GitHub's published SSH host key (docs.github.com → GitHub's SSH key fingerprints)
GITHUB_HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"

_LINK = re.compile(r"^(?:https?://(?:www\.)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                   r"([A-Za-z0-9-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?(?:[#?].*)?$")



# The account's code in its repositories' names — the twin of the account server's
# builder/github_sync.py account_code (same salt, same answer; never change either).
_CODE_SALT = b"dorna-builder/repository-code/v1:"


def account_code(account: str) -> str:
    import base64, hashlib
    return base64.b32encode(hashlib.sha256(_CODE_SALT + str(account).encode()).digest()).decode().lower()[:8]

def parse(link: str) -> Tuple[str, str]:
    m = _LINK.match((link or "").strip())
    if not m or m.group(2) in (".", ".."):
        raise ValueError("Paste a GitHub repository link, like https://github.com/owner/repository.")
    return m.group(1), m.group(2)


# ── this system's key for one repository ────────────────────────────────
def _home(path: str):
    pw = pwd.getpwuid(os.stat(path).st_uid)
    return pw.pw_dir, pw.pw_uid, pw.pw_gid


def _host(owner: str, repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "-", f"github-{owner}-{repo}").lower()


def _as_owner(cmd: List[str], uid: int) -> List[str]:
    if os.geteuid() == 0 and uid != 0:
        return ["sudo", "-u", pwd.getpwuid(uid).pw_name, "-H", *cmd]
    return cmd


def _deploy_key(root: str, owner: str, repo: str, make: bool) -> Optional[str]:
    """The public half of this system's key for owner/repo (made, with its
    ~/.ssh/config host, when ``make``); None when there is none."""
    home, uid, gid = _home(root)
    ssh = os.path.join(home, ".ssh")
    kdir = os.path.join(ssh, "dorna_deploy")
    key = os.path.join(kdir, f"{owner}_{repo}")
    if not os.path.isfile(key + ".pub"):
        if not make:
            return None
        for d in (ssh, kdir):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chown(d, uid, gid)
        r = subprocess.run(_as_owner(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key,
                                      "-C", f"dorna-workspace {os.uname().nodename} {owner}/{repo}"], uid),
                           capture_output=True, text=True, timeout=30)
        if r.returncode:
            raise GitError(f"couldn't make this system's key: {r.stderr.strip()[-300:]}")
    host = _host(owner, repo)
    cfg = os.path.join(ssh, "config")
    text = open(cfg).read() if os.path.isfile(cfg) else ""
    if not re.search(rf"^Host {re.escape(host)}\s*$", text, re.M):
        with open(cfg, "a") as f:
            f.write(("\n" if text and not text.endswith("\n") else "") +
                    f"\n# Dorna Workspace — deploy key for github.com/{owner}/{repo}\n"
                    f"Host {host}\n  HostName github.com\n  HostKeyAlias github.com\n  User git\n"
                    f"  IdentityFile {key}\n  IdentitiesOnly yes\n")
        os.chown(cfg, uid, gid)
        os.chmod(cfg, 0o600)
    kh = os.path.join(ssh, "known_hosts")
    if "github.com ssh-ed25519" not in (open(kh).read() if os.path.isfile(kh) else ""):
        with open(kh, "a") as f:
            f.write(GITHUB_HOST_KEY + "\n")
        os.chown(kh, uid, gid)
    return open(key + ".pub").read().strip()


# ── the clone ──────────────────────────────────────────────────────────
def _clone(root: str, url: str, target: str, env: Optional[dict] = None) -> Tuple[int, str]:
    rc, _, err = _git(root, "clone", "-q", url, target, timeout=CLONE_TIMEOUT_S, check=False, secret_env=env)
    if rc:
        shutil.rmtree(target, ignore_errors=True)
    return rc, err


def _dorna_clone(root: str, project: str, target: str) -> None:
    """The account's own repository, by the account server's token; its main
    kept as the project's Dorna history (github.REF), no origin."""
    from gui.orchestrator import github as G
    auth = G._Auth(G._repo(project))
    rc, err = _clone(root, auth.remote, target, auth.env)
    if rc:
        raise GitError(f"couldn't download it: {auth.scrub(err).strip()[-300:]}")
    _git(target, "update-ref", G.REF, "refs/remotes/origin/main", check=False)
    _git(target, "remote", "remove", "origin", check=False)


def _moved_clone(root: str, name: str, repo: str, target: str) -> None:
    """Another system's repository, by a read-only token the account server gives
    when a GitHub account linked to this system is on it. Its history comes along;
    no origin is kept, so its first version goes to this system's own repository
    (which this system's linked people get), and the other system's stays as it is."""
    from gui.orchestrator import github as G
    try:
        auth = G._Auth(G._repo(name, repo=repo))
    except GitError as ex:
        raise ValueError(f"Couldn't download {repo}: {ex}")
    rc, err = _clone(root, auth.remote, target, auth.env)
    if rc:
        raise ValueError(f"Couldn't download {repo}: {auth.scrub(err).strip()[-300:]}")
    _git(target, "remote", "remove", "origin", check=False)


def _bench(target: str) -> List[str]:
    """scene/bench.j2 made from bench.example.j2, simulation on, wherever the
    clone has the example and not the file. The folders it was made in."""
    made = []
    for scene, _, files in os.walk(target):
        if ".git" in scene.split(os.sep) or "bench.example.j2" not in files or "bench.j2" in files:
            continue
        text = open(os.path.join(scene, "bench.example.j2")).read()
        text = re.sub(r"(\{%-?\s*set\s+\w*sim\w*\s*=\s*)false(\s*-?%\})", r"\1true\2", text)
        dst = os.path.join(scene, "bench.j2")
        with open(dst, "w") as f:
            f.write(text)
        st = os.stat(os.path.join(scene, "bench.example.j2"))
        os.chown(dst, st.st_uid, st.st_gid)
        made.append(os.path.relpath(scene, target))
    return made


def _mains(target: str) -> List[Tuple[str, str]]:
    """(suffix, main.py) for the project at the top, else each project one
    folder down (a bench repository holding several, like bna's _bna, _tph)."""
    if os.path.isfile(os.path.join(target, "main.py")):
        return [("", os.path.join(target, "main.py"))]
    out = []
    for sub in sorted(os.listdir(target)):
        m = os.path.join(target, sub, "main.py")
        if not sub.startswith(".") and os.path.isfile(m):
            out.append((sub if sub.startswith("_") else "_" + sub, m))
    return out


def import_project(orch, link: str, name: str = "", label: str = "", github: bool = True) -> Dict:
    from gui.account import account
    from gui.orchestrator import projects as P
    owner, repo = parse(link)
    acct = (account.status() or {}).get("account") or ""
    # Dorna's repositories are <code>_<project> (older ones <account>_<project>)
    prefixes = [p for p in ((account_code(acct) + "_") if acct else "",
                            re.sub(r"[^A-Za-z0-9._-]", "-", f"{acct}_") if acct else "") if p]
    prefix = next((p for p in prefixes if repo.startswith(p)), "")
    dorna = owner.lower() == DORNA_ORG and bool(prefix)
    # another system's Dorna repository (a project moved here): allowed when a GitHub
    # account linked to this system is on it; it becomes this system's own project
    moved = owner.lower() == DORNA_ORG and not dorna
    project = repo[len(prefix):] if dorna else re.sub(r"^[a-z2-7]{8}_", "", repo) if moved else repo
    if dorna:
        # the name IS the repository (<account>_<name>): every system that has
        # the project under that name shares its versions
        if name and name != project:
            raise ValueError(f"A project from your Dorna repositories keeps its name ({project}) — "
                             "that is how systems on the account share it. Leave the name empty.")
        name = P.check_name(project)
        if name in orch.workspaces:
            raise ValueError(f"{name} is already on this system, and it already uses this repository: "
                             "open it from the projects page (Pull brings in the latest versions).")
    else:
        name = P.check_name(name) if name else P.unique_name(orch, project)
    target = P._free_target(orch, name)
    root = P.projects_dir()

    if dorna:
        _dorna_clone(root, project, target)
        how = "your Dorna repository"
    elif moved:
        _moved_clone(root, name, f"{DORNA_ORG}/{repo}", target)
        how = "another system's Dorna repository"
    else:
        rc, err = _clone(root, f"https://github.com/{owner}/{repo}.git", target)
        how = "https"
        if rc:
            pub = _deploy_key(root, owner, repo, make=True)
            rc, err = _clone(root, f"{_host(owner, repo)}:{owner}/{repo}.git", target)
            how = "deploy key"
            if rc:
                return {"need_key": True, "key": pub, "repo": f"{owner}/{repo}",
                        "add_url": f"https://github.com/{owner}/{repo}/settings/keys/new",
                        "detail": err.strip()[-300:]}

    P.give_back(target)
    mains = _mains(target)
    if not mains:
        shutil.rmtree(target, ignore_errors=True)
        raise ValueError(f"{owner}/{repo} has no main.py at its top or one folder down — "
                         "it isn't a Workspace project.")
    for _, m in mains:                       # the right shape, said now — not at launch
        bad = P.format_problems(os.path.dirname(m))
        if bad:
            shutil.rmtree(target, ignore_errors=True)
            raise ValueError(f"{owner}/{repo} isn't a Workspace project: {'; '.join(bad)}. "
                             "A project folder holds main.py, launch.yaml and the files launch.yaml names.")
    bench = _bench(target)
    added = [P._register(orch, name + suffix, m, label=label, github=github) for suffix, m in mains]
    if github and (dorna or moved or not mains[0][0]):   # one project: its first version on GitHub
        from gui.orchestrator import github as G
        G.kick(orch)
    return {"status": "ok", "added": added, "how": how, "bench": bench, "repo": f"{owner}/{repo}"}


class ImportHandler(AuthedHandler):
    """POST {link, name?, label?} → import_project. Not behind the login: a
    public repository or a deploy key needs no Dorna account."""

    def initialize(self, orch):
        self.orch = orch

    async def post(self):
        if not self.ensure_auth():
            return
        try:
            b = json.loads(self.request.body.decode() or "{}")
            if not isinstance(b, dict):
                raise ValueError("The request body is not a JSON object.")
            out = await asyncio.get_running_loop().run_in_executor(
                None, import_project, self.orch, str(b.get("link") or ""),
                str(b.get("name") or "").strip(), str(b.get("label") or "").strip())
            self.write(out)
        except (GitError, ValueError, OSError) as e:      # ProjectError is a ValueError
            self.set_status(400)
            self.write({"error": str(e)})
