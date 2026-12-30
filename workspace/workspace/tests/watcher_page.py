"""The Watch section's outlines reach a page with their photo: the real
server, a page on its /ws, a fake camera of 15 photos a second whose
"hand" moves. A few seconds, no robot, no vision server.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.watcher_page
"""
import json, os, sys, tempfile, threading, time, types
import yaml
from tornado.ioloop import IOLoop
from tornado.websocket import websocket_connect
from workspace.workspace import Workspace
from workspace.runtime_server import RuntimeServer
from workspace.bt.watcher import Watcher, Watchers

PORT, FPS, PHOTOS = 8991, 15, 45
f = os.path.join(tempfile.mkdtemp(), "s.yaml")
yaml.safe_dump({"core": {"type": "core", "simulation": True}}, open(f, "w"))
open(os.path.join(os.path.dirname(f), "launch.yaml"), "w").write("scene: [s.yaml]\n")
ws = Workspace(config_path=[f], port=PORT, project_dir=os.path.dirname(f))
server = RuntimeServer(ws.rt, lambda **k: None, ws, host="127.0.0.1")
threading.Thread(target=server.run, daemon=True).start()

found_at, got_at, gone = {}, {}, threading.Event()      # the photo's number -> when
class Camera:
    simulation, confirm, own, outlines, size, preset = False, 10 ** 6, None, [], [4000, 3000], {}
    camera = types.SimpleNamespace(name="cam", vision=types.SimpleNamespace(live=None))
    n = 0
    def find_area(self): return "whole"
    def look(self, after):
        time.sleep(1 / FPS); self.n += 1
        found_at[self.n] = time.time()
        return [{"corners": [[self.n, 0], [self.n + 1, 0], [self.n, 1]]}], b"", time.time()
class Hand(Watcher):
    recipe = name = title = "hand"

async def page():
    for _ in range(50):
        try: c = await websocket_connect(f"ws://127.0.0.1:{PORT}/ws"); break
        except OSError: time.sleep(0.1)
    ctx = types.SimpleNamespace(runtime=ws.rt, recipes={"hand": Camera()})
    watch = Watchers(ctx, [Hand])
    while len(found_at) < PHOTOS:
        m = json.loads(await c.read_message())
        for w in (m["payload"].get("set") or {}).get("watchers", []) if m["type"] == "op_state" else []:
            if w["found"]: got_at.setdefault(w["found"][0][0][0], time.time())
    watch.close()
import asyncio
asyncio.run(asyncio.wait_for(page(), 30))

seen = sorted(n for n in got_at if n < PHOTOS)
late = sorted(1000 * (got_at[n] - found_at[n]) for n in seen)
print(f"{len(seen)} of {PHOTOS - 1} photos' outlines reached the page; ms after they were found: "
      f"middle {late[len(late) // 2]:.0f}, worst {late[-1]:.0f}", flush=True)
good = len(seen) == PHOTOS - 1 and late[int(len(late) * 0.9)] < 30
print("ALL PASS" if good else "FAILED", flush=True); os._exit(not good)
