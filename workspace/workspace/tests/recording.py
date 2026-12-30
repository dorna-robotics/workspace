"""A camera's live video kept as a file (workspace/recordings.py): in a
run, outside one, by two at once, cut off, a full disk — and how long the
files stay. A few seconds; no camera: a small server plays the vision
server's ``/live/<serial>.flv``. Needs av >= 14.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.recording
"""
import http.server, io, os, sys, tempfile, threading, time, types
from fractions import Fraction
import av, numpy as np, yaml
P = tempfile.mkdtemp(prefix="recording_"); LOG = os.environ["WORKSPACE_LOG_DIR"] = os.path.join(P, "log"); os.makedirs(LOG)
from workspace.workspace import Workspace
from workspace import recordings
from workspace.project_dirs import log_keep
from gui.orchestrator.workspace_info import prune_runs

FPS, FAILS = 15, []
def ok(label, c, x=""):
    print(("PASS " if c else "FAIL ") + label, "" if c else x, flush=True)
    if not c: FAILS.append(label)

class Live(http.server.BaseHTTPRequestHandler):
    cut = False
    def do_GET(self):
        self.send_response(200); self.end_headers()
        class Out:
            def write(_, b): self.wfile.write(b); return len(b)
        try:
            with av.open(Out(), "w", format="flv", options={"flush_packets": "1"}) as o:
                s = o.add_stream("libx264", rate=FPS); c = s.codec_context
                c.width, c.height, c.pix_fmt, c.gop_size, c.options = 320, 240, "yuv420p", FPS, {"tune": "zerolatency", "preset": "ultrafast"}
                n = 0
                while not Live.cut:
                    f = av.VideoFrame.from_ndarray(np.full((240, 320, 3), n % 255, np.uint8), format="bgr24"); f.pts = n
                    o.mux(s.encode(f)); n += 1; time.sleep(1 / FPS)
        except Exception: pass
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Live); threading.Thread(target=srv.serve_forever, daemon=True).start()

yaml.safe_dump({"core": {"type": "core", "simulation": True}, "cam": {"type": "inspection_oak_w", "simulation": True,
                "camera_cfg": {"serial_number": "1", "acquisition": "continuous", "stream": {"fps": FPS}, "live": True}}},
               open(P + "/s.yaml", "w"), sort_keys=False)
ws = Workspace(config_path=[P + "/s.yaml"], port=8994, project_dir=P)
rt, cam = ws.rt, ws.components["cam"]
said = []; _step = rt.step; rt.step = lambda t, *a, **k: (said.append(t), _step(t, *a, **k))[1]
cam.record_start("x"); ok("simulation: nothing recorded, no error", rt.recordings.list()["recordings"] == [] and "simulation" in cam.operator_record())
real = cam.vision
cam.vision = types.SimpleNamespace(simulation=False, continuous=True, acquisition="continuous", serial_number="1",
                                   video_url=f"http://127.0.0.1:{srv.server_port}/live/1.flv")
L = lambda: rt.recordings.list()["recordings"]
def until(fn, s=5):
    t0 = time.time()
    while time.time() - t0 < s and not fn(): time.sleep(0.02)
    return fn()
def video(e):
    with av.open(os.path.join(LOG, e["file"])) as c:
        return sum(1 for _ in c.decode(video=0)), float(c.duration or 0) / 1e6

t0 = time.time(); cam.record_start("Filling"); took = time.time() - t0
cam.record_start("Filling"); cam.operator_record(); until(lambda: L()[0]["seconds"] >= 2)
ok("start returns at once; the same name goes on; the operator's beside it", took < 0.1 and [e["title"] for e in L()] == ["Filling", "Recording"], (took, L()))
raw = open(os.path.join(LOG, L()[0]["file"]), "rb").read(); open(P + "/cut.mp4", "wb").write(raw)
with av.open(P + "/cut.mp4") as c: n = sum(1 for _ in c.decode(video=0))
ok("the power gone now: the file plays", n >= FPS, n)
cam.record_stop("Filling"); until(lambda: L()[0]["state"] == "saved"); e = L()[0]; n, s = video(e)
ok("stopped: every picture is there, with a length to seek in", abs(n - e["seconds"] * FPS) <= 2 and abs(s - e["seconds"]) < 0.3 and s > 1.5, (n, s, e))
ok("outside a run: log/recordings; the other one goes on", e["file"].startswith("recordings/recording_2") and L()[1]["state"] == "recording" and not e["why"], L())
rt.mark_running(); run = os.path.basename(rt.run_log_dir)
ok("a run starts: the page is told again", "recordings_n" in rt._op, rt._op)
with cam.recording("One step"): time.sleep(1.2)
cam.record_start("Whole run"); time.sleep(0.6); rt.mark_idle()
until(lambda: [e["state"] for e in L()[2:]] == ["saved"] * 2)
ok("in a run: in its photos folder; it ends with the run", [e["file"].split("/")[:2] for e in L()[2:]] == [[run, "photos"]] * 2
   and L()[3]["state"] == "saved" and L()[1]["state"] == "recording", L())
ok("nothing said so far", not said, said)
Live.cut = True; until(lambda: L()[1]["state"] == "saved")
ok("the camera gone: kept until then, and said", L()[1]["state"] == "saved" and "ended" in L()[1]["why"] and len(said) == 1 and video(L()[1])[0] > 3 * FPS, (L()[1], said))
Live.cut = False; recordings.DISK_LEFT_GB = 1e6; cam.operator_record(); until(lambda: L()[-1]["state"] != "recording")
ok("a full disk ends it", "disk is full" in L()[-1]["why"], L()[-1])
srv.shutdown(); srv.server_close(); cam.operator_record(); until(lambda: L()[-1]["state"] != "recording")
ok("no vision server: failed, said, and nothing raised", L()[-1]["state"] == "failed" and L()[-1]["why"], L()[-1])
ok("stop without a recording", cam.operator_record_stop() == "nothing was recording")
cam.vision = types.SimpleNamespace(simulation=False, continuous=False, acquisition="trigger")
try: cam.record_start("x"); ok("a trigger camera is refused", False)
except ValueError as ex: ok("a trigger camera is refused", "continuous" in str(ex))
ok("... and has no Record button", "Record" not in [a["label"] for a in cam.operator_actions()])
cam.vision = real

d = tempfile.mkdtemp(); os.makedirs(d + "/recordings")
for i in range(1, 6):
    os.makedirs(f"{d}/2026-12-{i:02d}_10-00-00/photos"); open(f"{d}/recordings/recording_2026-12-{i:02d}_12-00-00.000_cam.mp4", "w").close()
K = {**log_keep("/", {}), "recordings": 3}; days = lambda p: sorted(int(n[18:20]) for n in os.listdir(d + "/recordings"))
prune_runs(d, K, lambda: 50); ok("log_keep: the last 3 recordings", days(d) == [3, 4, 5], days(d))
fill = iter([90, 89, 88, 87, 86, 79]); prune_runs(d, K, lambda: next(fill))
left = [i for i in range(1, 6) if os.path.isdir(f"{d}/2026-12-{i:02d}_10-00-00/photos")]
ok("a full disk: photos and recordings go, the oldest first", (left, days(d)) == ([5], [4, 5]), (left, days(d)))
print("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS), flush=True); os._exit(bool(FAILS))
