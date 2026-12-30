"""A camera that another client keeps on other settings than the scene's:
the launch goes on, and the operator reads it — at launch and as a run
starts. No camera, no server: the vision client is a fake. A few seconds.

    cd ~/Downloads/workspace/workspace && sudo python3 -m workspace.tests.camera_settings
"""
import os, sys, tempfile, types
import yaml

KEPT = {"settings": {"stream": {"asked": {"fps": 10}, "open": {"fps": 15}}}, "used_by": ["10.0.0.9"]}
REPLY = {"serial_number": "1", "kept": KEPT}
class Client:
    def connect(self, **k): pass
    def camera_add(self, **k): return dict(REPLY)
    def __getattr__(self, name): return lambda *a, **k: {}
sys.modules["dorna_vision_client"] = types.SimpleNamespace(VisionClient=Client)

from workspace.workspace import Workspace
f = os.path.join(tempfile.mkdtemp(), "s.yaml")
yaml.safe_dump({
    "core": {"type": "core", "simulation": True},
    "server": {"type": "vision_server", "simulation": False, "ip": "127.0.0.1", "port": 4001},
    "cam": {"type": "inspection_oak_w", "simulation": False,
            "camera_cfg": {"server": "server", "serial_number": "1", "stream": {"fps": 10}}}}, open(f, "w"), sort_keys=False)
ws = Workspace(config_path=[f], port=8989)

FAILS = []
def ok(label, c, x=""):
    print("PASS" if c else "FAIL", label, "" if c else x, flush=True)
    if not c: FAILS.append(label)
said = lambda: [s["label"] for s in (ws.rt.step_info or {}).get("steps", []) if s["level"] == "warning" and "cam: " in s["label"]]
ok("launched, and it says which settings and who", len(said()) == 1 and "10.0.0.9" in said()[0] and "stream" in said()[0], said())
ws.rt._clear_steps(); ws.say_warnings()
ok("said again as a run starts", len(said()) == 1, said())
REPLY.pop("kept"); ws.components["cam"].vision.reconnect(); ws.rt._clear_steps(); ws.say_warnings()
ok("the other one left, Recover: nothing to say", said() == [], said())
print("ALL PASS" if not FAILS else f"FAILED: {FAILS}", flush=True); os._exit(bool(FAILS))
