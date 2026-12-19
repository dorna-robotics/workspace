"""The main page — the projects page at ``/`` — and its API.

    GET  /                                    the page (web/index.html)
    GET  /home/<file>                         its script + styles
    GET  /home/api/version                    {version} — this Workspace (the top bar's Updates panel)
    GET  /home/api/projects                   the cards: registry + thumb, chassis, git
    GET  /home/api/projects/<n>/thumb         <project>/.workspace/thumb.png (404 if none)
    POST /home/api/projects/<n>/thumb         {image: "data:image/png;base64,…"}
    POST /home/api/projects/<n>/rename        {name}
    POST /home/api/projects/<n>/copy          {name?}
    POST /home/api/projects/<n>/delete        {confirm: <the project's name>}
    POST /home/api/new                        {chassis: core_500|core_1000, name?}
    POST /home/api/import/git                 {url, name?, new_repo?}  (a dorna-robotics
                                              repository stays the project's GitHub
                                              repository unless new_repo is true)
    POST /home/api/import/zip                 multipart "file" (+ name?)
    POST /home/api/import/path                {path, name?}
         (each import: save_to_github, default true; false = nothing goes to GitHub
          until a person presses Save to GitHub)
    GET  /home/api/found                      {projects: [{name, path, where, ok, why}], cut}
                                              project folders on this system not on the page

Writes use the orchestrator's ``X-Orch-Token`` rule (AuthedHandler).
Offline (no account login) the page only runs existing projects: new,
import, copy, rename and delete answer 401 {error: "login required"}.
The logic is projects.py; run controls stay on the orchestrator API.
"""
from __future__ import annotations

import asyncio
import json
import os

import tornado.ioloop
import tornado.web

from gui.orchestrator.handlers import AuthedHandler
from gui.orchestrator.server import NoCacheStaticFileHandler
from gui.orchestrator import projects as P

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


class HomePageHandler(tornado.web.RequestHandler):
    def get(self):
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.set_header("Cache-Control", "no-store")
        with open(os.path.join(WEB_DIR, "index.html"), encoding="utf-8") as f:
            self.write(f.read())


class VersionHandler(tornado.web.RequestHandler):
    """The installed Workspace version (workspace.version) — read by the
    top bar's Updates panel (vendor/nav.js) on every page."""
    def initialize(self, version: str = ""):
        self.version = version

    def get(self):
        self.set_header("Cache-Control", "no-store")
        self.write({"version": self.version})


def logged_in() -> bool:
    """The unit's account login (builder C's gui.account). Without that
    module the unit is in the offline mode."""
    try:
        from gui.account import account
    except ImportError:
        return False
    try:
        return bool(account.logged_in())
    except Exception:
        return False


class _Base(AuthedHandler):
    def initialize(self, orch):
        self.orch = orch
        P.set_loop(asyncio.get_event_loop())

    def body(self) -> dict:
        try:
            b = json.loads(self.request.body.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            raise P.ProjectError("The request body is not JSON.")
        if not isinstance(b, dict):
            raise P.ProjectError("The request body is not a JSON object.")
        return b

    def refuse(self, status: int, msg: str) -> None:
        self.set_status(status)
        self.write({"error": msg})

    def gate(self) -> bool:
        """Project management needs a login; False once refused."""
        if not self.ensure_auth():
            return False
        if not logged_in():
            self.refuse(401, "login required")
            return False
        return True

    async def run(self, fn, *args, gated: bool = True):
        """``fn(orch, *args)`` off the IOLoop; a refusal → 400 {error}.
        ``args`` may be a callable returning them (the body, parsed here)."""
        if not (self.gate() if gated else self.ensure_auth()):
            return
        try:
            if len(args) == 1 and callable(args[0]):
                args = args[0]()
            out = await asyncio.get_running_loop().run_in_executor(None, fn, self.orch, *args)
            self.write(out)
            if fn in (P.new_project, P.import_git, P.import_zip, P.import_path, P.copy_project) \
                    and getattr(self, "save_to_github", True):   # an import with the box unticked: nothing goes to GitHub
                from gui.orchestrator import github           # the new project gets its repository
                github.kick(self.orch)
        except (P.ProjectError, ValueError, RuntimeError, FileNotFoundError, OSError) as e:
            self.set_status(400)
            self.write({"error": str(e)})


class ProjectsListHandler(_Base):
    async def get(self):
        self.set_header("Cache-Control", "no-store")
        self.write(P.listing(self.orch))


_CARD = {}           # the card-sized JPEG of each thumb: name → (the PNG's length + hash, bytes)


def _card_jpeg(name, png):
    """The thumb as a JPEG for the card (~30 KB, not the 130–300 KB PNG);
    the PNG itself when PIL isn't there or can't read it."""
    key = (len(png), hash(png))
    hit = _CARD.get(name)
    if hit and hit[0] == key:
        return hit[1]
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(png))
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=82, optimize=True, progressive=True)
        data = out.getvalue()
    except Exception:                  # noqa: BLE001 — no PIL, or an odd PNG: send it as it is
        data = png
    _CARD[name] = (key, data)
    return data


class ProjectThumbHandler(_Base):
    async def get(self, name):
        try:
            data = P.read_thumb(self.orch, name)
        except P.ProjectError:
            data = None
        if not data or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise tornado.web.HTTPError(404)
        data = await tornado.ioloop.IOLoop.current().run_in_executor(None, _card_jpeg, name, data)
        self.set_header("Content-Type", "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png")
        # The cards ask for ?v=<the file's mtime>: a new picture is a new
        # URL, so a versioned one never needs asking again.
        self.set_header("Cache-Control", "private, max-age=31536000, immutable"
                        if self.get_argument("v", "") else "no-cache")
        self.write(data)

    async def post(self, name):
        # The viewer saves the picture of the scene — not a paid feature.
        def args():
            b = self.body()
            return (name, str(b.get("image") or b.get("data_url") or ""))
        await self.run(P.save_thumb, args, gated=False)


class ProjectActionHandler(_Base):
    async def post(self, name, action):
        fn, key = {"rename": (P.rename_project, "name"), "copy": (P.copy_project, "name"),
                   "delete": (P.delete_project, "confirm")}[action]
        await self.run(fn, lambda: (name, str(self.body().get(key) or "")))


class NewProjectHandler(_Base):
    async def post(self):
        self.save_to_github = True
        def args():
            b = self.body()
            self.save_to_github = _flag(b.get("save_to_github", True))     # "Save it to GitHub" in the dialog
            return (str(b.get("chassis") or ""), str(b.get("name") or ""), self.save_to_github)
        await self.run(P.new_project, args)


# Folder on this system ▸ Browse: the folders a project can be imported from —
# the home folder and USB drives, each folder marked when it is a project.
_BROWSE_ROOTS = ("/home", "/media", "/mnt")


def _browse(path: str) -> dict:
    user = P._invoker()[0]
    home = os.path.realpath(os.path.expanduser(f"~{user}" if user else "~"))
    path = os.path.realpath(os.path.expanduser(path.strip())) if path and path.strip() else P.projects_dir()
    if os.path.isfile(path):
        path = os.path.dirname(path)
    if not any(path == r or path.startswith(r + "/") for r in _BROWSE_ROOTS) or not os.path.isdir(path):
        path = home if os.path.isdir(home) else "/home"
    dirs = []
    try:
        for e in sorted(os.scandir(path), key=lambda e: e.name.lower()):
            if e.name.startswith(".") or e.name in P.COPY_SKIP or not e.is_dir(follow_symlinks=False):
                continue
            proj = os.path.isfile(os.path.join(e.path, "main.py")) and os.path.isfile(os.path.join(e.path, "launch.yaml"))
            dirs.append({"name": e.name, "path": e.path, "project": proj})
    except OSError:
        pass
    parent = os.path.dirname(path)
    up = parent if parent != path and any(parent == r or parent.startswith(r + "/") for r in _BROWSE_ROOTS) else None
    here = os.path.isfile(os.path.join(path, "main.py")) and os.path.isfile(os.path.join(path, "launch.yaml"))
    return {"path": path, "parent": up, "project": here, "dirs": dirs}


class BrowseHandler(_Base):
    async def get(self):
        if not self.gate():
            return
        self.set_header("Cache-Control", "no-store")
        out = await asyncio.get_running_loop().run_in_executor(None, _browse, self.get_argument("path", ""))
        self.write(out)


class FoundHandler(_Base):
    """Import ▸ On this system: the project folders not on the page yet
    (projects.system_projects)."""
    async def get(self):
        if not self.gate():
            return
        self.set_header("Cache-Control", "no-store")
        out = await asyncio.get_running_loop().run_in_executor(None, P.system_projects, self.orch)
        self.write(out)


def _flag(v) -> bool:
    """A request's yes/no: JSON true/false, or a form field's "1"/"0"/"true"/"false"."""
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(v)


class ImportHandler(_Base):
    """``save_to_github`` (default true): "Also save it to GitHub". False: the
    project is marked (projects.hold_github) and nothing goes to GitHub until a
    person presses Save to GitHub."""
    async def post(self, kind):
        self.save_to_github = True
        if kind == "zip":
            def args():
                files = self.request.files.get("file") or []
                if not files:
                    raise P.ProjectError("No zip file uploaded.")
                f = files[0]
                self.save_to_github = _flag(self.get_body_argument("save_to_github", "1"))
                return (f["filename"], f["body"], self.get_body_argument("name", ""), self.save_to_github)
            await self.run(P.import_zip, args)
            return
        fn, key = {"git": (P.import_git, "url"), "path": (P.import_path, "path")}[kind]

        def jargs():
            b = self.body()
            self.save_to_github = _flag(b.get("save_to_github", True))
            out = (str(b.get(key) or ""), str(b.get("name") or ""), self.save_to_github)
            return out + (_flag(b.get("new_repo", False)),) if kind == "git" else out
        await self.run(fn, jargs)


def home_routes(orch, version: str = ""):
    """The main page's routes, for gui/server.py make_app()."""
    o = dict(orch=orch)
    return [
        (r"/", HomePageHandler),
        (r"/home/api/version", VersionHandler, dict(version=version)),
        (r"/home/api/projects", ProjectsListHandler, o),
        (r"/home/api/projects/([^/]+)/thumb", ProjectThumbHandler, o),
        (r"/home/api/projects/([^/]+)/(rename|copy|delete)", ProjectActionHandler, o),
        (r"/home/api/new", NewProjectHandler, o),
        (r"/home/api/import/(git|zip|path)", ImportHandler, o),
        (r"/home/api/browse", BrowseHandler, o),
        (r"/home/api/found", FoundHandler, o),
        (r"/home/(.*)", NoCacheStaticFileHandler, {"path": WEB_DIR}),
    ]
