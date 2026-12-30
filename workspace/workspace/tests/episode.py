"""The run's record (workspace/episode.py) and how long runs are kept
(launch.yaml log_keep). In simulation, about 30 s, no camera needed.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.episode

A small protocol on a copy of examples/capping, run by the real launcher
and engine, with a continuous camera whose vision server is faked — and
slow: a photo takes 0.15 s, a video 3 s.
Proves:
  - camera_cfg.acquisition: missing = trigger; a typo, or continuous
    without a rate, is refused; simulation never records
  - one numbered line per action start and end, with args, branch, facts,
    joints; an error, a retry and a tool swap have their own number
  - a photo before and after every action, named by number and camera; a
    stop: the video and the full photo; each line names an existing file
  - the scene copy builds the same scene
  - the run does not wait for any of it
  - without a run folder nothing is written
  - log_keep: photos, alarm photos, text, a full disk, the open run
"""
import glob, json, os, shutil, sys, tempfile, threading, time, types
LOG = tempfile.mkdtemp(prefix="episode_log_")
os.environ["WORKSPACE_LOG_DIR"] = LOG
import yaml
from workspace.workspace import Workspace
from workspace.scene import load_scene
from workspace import simclock
from workspace.bt import Action, predicate
from workspace.bt.launcher import load_recipes, run_protocol
from workspace.components.inspection.vision_station import VisionStation
from workspace.project_dirs import LOG_KEEP, log_keep
from gui.orchestrator.workspace_info import prune_runs

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
P = os.path.join(tempfile.mkdtemp(prefix="episode_"), "p")
shutil.copytree(os.path.join(ROOT, "examples", "capping"), P,
                ignore=shutil.ignore_patterns("log", "records", "replays", "core", "__pycache__"))
FAILS = []
def ok(label, c, x=""):
    print(("PASS " if c else "FAIL ") + label, "" if c else x, flush=True)
    if not c: FAILS.append(label)
def raises(fn, *words):
    try: fn()
    except ValueError as ex: return all(w in str(ex) for w in words)
    return False

# ── the scene's keys ──────────────────────────────────────────────────
station = lambda **cfg: VisionStation(server=None, serial_number="1", camera_cfg=cfg, simulation=True, label="cam")
s = station(type="d405", stream={"fps": 30})
ok("no acquisition: trigger", s.acquisition == "trigger" and not s.continuous and set(s.camera_cfg) == {"type", "stream"}, vars(s))
s = station(type="oak", acquisition="continuous", stream={"fps": 10})
ok("continuous: 2 s, half size; never in simulation", (s.history_s, s.photo_scale, s.fps) == (2, 0.5, 10) and not s.continuous, vars(s))
ok("continuous: the camera itself is not told", set(s.camera_cfg) == {"type", "stream"}, s.camera_cfg)
ok("a typo is refused", raises(lambda: station(acquisition="stream"), "stream", "trigger"))
ok("continuous without a rate is refused", raises(lambda: station(acquisition="continuous", stream=None), "fps"))
s = station(acquisition="continuous", stream={"fps": 10}, live=True)
ok("live: the scene's word, kept from the camera; none by default", s.live and set(s.camera_cfg) == {"stream"} and not station().live, s.camera_cfg)
ok("live on a trigger camera is refused, and so is a typo", raises(lambda: station(live=True), "continuous") and
   raises(lambda: station(acquisition="continuous", stream={"fps": 10}, live="yes"), "yes"))
ok("a wrong scale is refused", raises(lambda: station(photo_scale=0.3), "0.25"))

# ── a run ─────────────────────────────────────────────────────────────
class SlowCamera:
    continuous, history_s, serial_number, asked = True, 2.0, "19443010", []
    def photo(self, before=None, after=None, quality=90):
        time.sleep(0.15)
        self.asked.append(("before" if before else "after", before or after, time.time()))
        return b"jpeg", {"t": (before or after) + (-0.05 if before else 0.05), "size": [4000, 3000], "scale": 0.5, "iso": 400}
    def clip(self, t0, t1):
        time.sleep(3.0)
        return b"mp4", b"full", {"photo": {"t": t1, "iso": 400}, "frames": [{"t": t0 + k / 10} for k in range(21)],
                                 "size": [4000, 3000], "scale": 0.5}
    def about(self): return {"type": "oak", "K": [[1, 0, 0]], "D": [0]}

ws = Workspace(config_path=[os.path.join(P, f) for f in yaml.safe_load(open(P + "/launch.yaml"))["scene"]], port=8987, project_dir=P)
ws.add_component("inspection_oak_w_1", {"type": "inspection_oak_w"})
core, rt = ws.components["core"], ws.rt
simclock.set_speed(16)
RCP = load_recipes(ws, core, P + "/recipes.j2")
cam = ws.components["inspection_oak_w_1"]
real_vision = cam.vision

started, moved, parked = predicate("started"), predicate("moved"), predicate("parked")
tries, waits = {}, []
class Start(Action):
    resource = "robot"
    def pre(self): return ~started()
    def eff(self): return {"started": +started()}
    def execute(self): RCP["robot"].park(joint=[0, 45, -90, 0, -45, 0, 100]); return "started"
class Move(Action):
    params, duration, resource, tool = ["tube"], 1, "robot", "gripper"
    def pre(self, t): return started() & ~moved(t)
    def eff(self, t): return {"moved": +moved(t)}
    def execute(self, t):
        tries[t] = tries.get(t, 0) + 1
        if t == 1 and tries[t] == 1: return False
        if t == 1 and tries[t] == 2: raise RuntimeError("the scale is off")
        rt.sleep(0.2)
        t0 = time.time()
        if t == 0: rt.event("Tube tilted", "Slot 3", camera="inspection_oak_w_1", slot=3); rt.event("No picture of this"); rt.event("A typo", camera="oak")
        waits.append(time.time() - t0)
        return "moved"
class Park(Action):
    resource, tool = "robot", None
    def pre(self):
        e = ~parked()
        for t in self._ctx_items(): e = e & moved(t)
        return e
    def eff(self): return {"parked": +parked()}
    def execute(self): RCP["robot"].park(joint=[0, 90, 0, 0, 0, 0, 100]); return "parked"
def setup(**k):
    return {"initial_facts": frozenset(), "objects": {"tube": [0, 1]}, "goal": lambda s: ("parked",) in s}
A = types.SimpleNamespace(__name__="episode", setup=setup, ROUTE=[Start, Move, Park])

def run(stop=False):
    rt.reset(); ws.reset_scene(); core.tail_consume(); tries.clear()
    rt.mark_running(); folder, out, t0 = rt.run_log_dir, {}, time.time()
    def go():
        out["s"] = run_protocol(ws, core, A, recipes=RCP, project_name="episode", tick_hz=50)
        out["t"] = time.time() - t0
    th = threading.Thread(target=go, daemon=True); th.start()
    while th.is_alive() and time.time() - t0 < 60:
        if rt.paused:
            if stop and "hit" not in out:
                out["hit"] = True
                core._robot_alarm({"time": time.time(), "msg": {"cmd": "alarm", "alarm": 1, "err1": 9.5}, "expected": False})
                core._robot_alarm({"time": time.time(), "msg": {"cmd": "alarm", "alarm": 1}, "expected": True})
            rt.resume()
        time.sleep(0.01)
    rt.mark_idle()
    return folder, out

run(); _, off = run()                       # the first run fills the caches
cam.vision = SlowCamera()
folder, on = run(stop=True)
n_photos = lambda: len(glob.glob(folder + "/photos/*"))
time.sleep(1); t0 = time.time()
while time.time() - t0 < 30 and "run_ended" not in (open(folder + "/episode.jsonl").read() if os.path.exists(folder + "/episode.jsonl") else ""): time.sleep(0.1)
lines = lambda: [json.loads(l) for l in open(folder + "/episode.jsonl")]
starts = [l for l in lines() if l["what"] == "action_started"]
while time.time() - t0 < 40 and n_photos() < 2 * len(starts) + 4: time.sleep(0.1)
time.sleep(0.3)
L = lines(); of = lambda w: [l for l in L if l["what"] == w]
print("   " + " ".join(l["action"] for l in starts))
ok("the run finished", on.get("s") and on["s"].name == "SUCCESS", on)
ok("the run did not wait for the camera", on["t"] < off["t"] + 1.0, (on["t"], off["t"]))
print(f"   without a camera {off['t']:.2f} s, with a slow one {on['t']:.2f} s")
ok("every action has its own number", [l["action_no"] for l in starts] == list(range(1, len(starts) + 1)), starts)
ends = {l["action_no"]: l for l in of("action_ended")}
moves = [l for l in starts if l["action"].startswith("move(")]
ok("args, tool and joints", moves[0]["args"] == {"tube": 0} and len(moves[0]["joints"]) == 8 and "tool" in moves[0], moves[0])
res = [ends[l["action_no"]]["result"] for l in moves]
ok("failed, error and retry are told apart", sorted(res) == ["error", "failed", "ok", "ok"] and
   any("the scale is off" in e.get("error", "") for e in ends.values()), res)
ok("the branch", all(e["branch"] == "moved" for l in moves if (e := ends[l["action_no"]])["result"] == "ok"), ends)
ok("the facts", {"+": ["moved(0)"], "-": []}.items() <= next(l for l in of("facts") if "moved(0)" in l["+"]).items(), of("facts"))
ok("paused and resumed", of("paused") and of("resumed"))
ok("first and last line", L[0]["what"] == "run_started" and L[0]["format"] == 1 and L[0]["cameras"][0]["name"] == "inspection_oak_w_1"
   and len(L[0]["cameras"][0]["lens_pose"]) == 6 and "K" in L[0]["cameras"][0] and of("run_ended"), L[0])
files = sorted(os.listdir(folder + "/photos"))
want = [f"{l['action_no']:04d}_{k}_inspection_oak_w_1.jpg" for l in starts for k in ("before_action", "after_action")]
ok("a photo before and after every action, the camera in the name", set(want) <= set(files), sorted(set(want) - set(files)))
ok("a stop: one video and one full photo", sorted(f[-4:] for f in files if f.startswith("alarm_")) == [".jpg", ".mp4"]
   and all(f.split(".")[1][4:] == "inspection_oak_w_1" for f in files if f.startswith("alarm_")), files)
ok("an expected alarm (homing) is no stop", len(of("robot_stopped")) == 1 and of("robot_stopped")[0]["stop"] == "alarm", of("robot_stopped"))
E = rt.episode.events()["events"]; st, notes = [e for e in E if e["stop"]], [e for e in E if not e["stop"]]
move0 = next(l for l in starts if l["action"].startswith("move(t0"))
ok("rt.event: noted in its action, with its text", [(e["title"], e["text"], e["action"]) for e in notes] ==
   [("Tube tilted", "Slot 3", move0["action"]), ("No picture of this", "", move0["action"]), ("A typo", "", move0["action"])], notes)
ok("... its video from the camera it names, none without one", [len(e["cameras"]) for e in notes] == [1, 0, 0]
   and os.path.isfile(f"{folder}/{notes[0]['cameras'][0]['video']}") and "/event_" in notes[0]["cameras"][0]["video"], notes)
ok("... a line each, with the project's own keys", [l.get("slot") for l in of("event")] == [3, None, None] and of("event")[0]["action_no"] == move0["action_no"], of("event"))
ok("... it does not wait for the video, and is no pause", max(waits) < 0.1 and len(of("paused")) == 1 and all(e["resumed_at"] is None for e in notes), (waits, notes))
ok("the stop is kept for the Watch section: what, where, its files, the answer", len(st) == 1 and st[0]["stop"] == "alarm"
   and st[0]["title"] == of("robot_stopped")[0]["title"] == "Robot alarm" and st[0]["action"] == starts[of("robot_stopped")[0]["action_no"] - 1]["action"]
   and st[0]["folder"] == os.path.basename(folder) and all(os.path.isfile(f"{folder}/{st[0]['cameras'][0][k]}") for k in ("photo", "video"))
   and st[0]["resumed_at"] >= st[0]["t"] and st[0]["answer"] == "Resume", st)
named = [l["file"] for l in of("photo") + of("video")]
ok("one line per file, and each file is there", sorted(named) == sorted("photos/" + f for f in files), (named, files))
ok("a video line has every frame's time and joints", len(of("video")[0]["frames"]) == 21 and all("joints" in f for f in of("video")[0]["frames"]))
kinds = [a[0] for a in SlowCamera.asked]
ok("the scene copy is the scene", load_scene([folder + "/scene.yaml"]) == ws.scene_cfg)
cam.vision = real_vision
del os.environ["WORKSPACE_LOG_DIR"]
n = len(os.listdir(LOG)); f, out = run()
ok("a new run starts with its own events", [e["title"] for e in rt.episode.events()["events"]] == ["Tube tilted", "No picture of this", "A typo"], rt.episode.events())
ok("no run folder: nothing written, the run is the same", f is None and len(os.listdir(LOG)) == n and out["s"].name == "SUCCESS")

# ── how long runs are kept ────────────────────────────────────────────
ok("log_keep: the defaults", log_keep("/", {}) == LOG_KEEP and log_keep("/", {"log_keep": {"photos": 3}})["photos"] == 3)
ok("log_keep: a typo is refused", raises(lambda: log_keep("/", {"log_keep": {"photo": 3}}), "photo") and
   raises(lambda: log_keep("/", {"log_keep": {"text": -1}}), "text"))
def runs(n, alarms=()):
    d = tempfile.mkdtemp(prefix="episode_keep_")
    for i in range(n):
        os.makedirs(f"{d}/2026-12-{i + 1:02d}_10-00-00/photos")
        open(f"{d}/2026-12-{i + 1:02d}_10-00-00/photos/{'alarm_x' if i + 1 in alarms else '0001_x'}.jpg", "w").close()
    os.makedirs(d + "/not_a_run/photos")
    return d
def left(d):
    r = sorted(x for x in os.listdir(d) if x.startswith("2026"))
    return [int(x[8:10]) for x in r], [int(x[8:10]) for x in r if os.path.isdir(f"{d}/{x}/photos")]
K = dict(photos=3, alarm_photos=2, text=6, recordings=20, disk_max_percent=80)
d = runs(12, alarms=(1, 2, 8)); said = prune_runs(d, K, lambda: 50)
ok("kept: the last 3 with photos, the last 2 alarm runs however old, the last 6 with text",
   left(d) == ([2, 7, 8, 9, 10, 11, 12], [2, 8, 10, 11, 12]) and os.path.isdir(d + "/not_a_run"), left(d))
ok("... and each deletion said", len(said) == 5 + 2, said)
d = runs(5); fill = iter([90, 85, 79]); said = prune_runs(d, {**K, "photos": 5}, lambda: next(fill))
ok("a full disk: the oldest photos go, until it is not", left(d) == ([1, 2, 3, 4, 5], [3, 4, 5]), left(d))
d = runs(3); said = prune_runs(d, {**K, "photos": 0, "text": 0, "alarm_photos": 0}, lambda: 99)
ok("the open run is never touched; still full is said", left(d) == ([3], [3]) and "make room" in said[-1], (left(d), said))

print("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
sys.stdout.flush(); os._exit(1 if FAILS else 0)
