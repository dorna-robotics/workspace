"""A device that is down comes back by Recover only, and the run waits for
it (device-guide §5). In simulation, its own broker, under a minute.

    cd ~/Downloads/workspace/workspace && python3 -m workspace.tests.device_down

A two-item run on a copy of examples/capping, by the real launcher and
engine; its reader is a fake device on the real bus. Proves:
  - unused, a dead link is not looked for; used, the device is down and
    the run pauses
  - the cable back: nobody reconnects it
  - Resume without Recover: the same step pauses the run again, and says
    which device and what to press; it is not tried again and again
  - Recover does not resume; Recover, then Resume: the run finishes
  - a step that does not succeed with every device up still replans
    without a pause
"""
import os, shutil, subprocess, sys, tempfile, threading, time, types
PORT = 18932
os.environ["DEVICE_MQTT_HOST"], os.environ["DEVICE_MQTT_PORT"] = "127.0.0.1", str(PORT)
broker = subprocess.Popen(["mosquitto", "-p", str(PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(0.5)
import yaml
from workspace.workspace import Workspace
from workspace.j2 import render_file
from workspace.bt import Action, predicate
from workspace.bt.launcher import run_protocol
from workspace.devices import DeviceDown, attach_device

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
P = os.path.join(tempfile.mkdtemp(prefix="devdown_"), "p")
shutil.copytree(os.path.join(ROOT, "examples", "capping"), P,
                ignore=shutil.ignore_patterns("log", "records", "replays", "core", "__pycache__"))
files = []
for rel in yaml.safe_load(open(P + "/launch.yaml"))["scene"]:
    out = os.path.join(P, os.path.basename(rel).replace(".j2", ".yaml"))
    yaml.safe_dump(yaml.safe_load(render_file(os.path.join(P, rel))), open(out, "w"), sort_keys=False)
    files.append(out)
ws = Workspace(config_path=files, port=8991, project_dir=P)
core, rt = ws.components["core"], ws.rt
assert core._simulation_mode

FAILS = []
def ok(label, c, x=""):
    print(("PASS " if c else "FAIL ") + label, "" if c else x, flush=True)
    if not c: FAILS.append(label)
def until(cond, timeout=5):
    t0 = time.time()
    while time.time() - t0 < timeout and not cond(): time.sleep(0.02)
    return cond()

class Reader:
    """The smallest device of the guide: a failed read is down, and DeviceDown."""
    id, state, msg, cable, recovers, reads = "reader:fake", "down", "not connected", True, 0, 0
    def __init__(self): self.cbs = []
    def on_state_change(self, cb): self.cbs.append(cb)
    def _set_state(self, state, msg=""):
        self.state, self.msg = state, msg
        for cb in self.cbs: cb(state, msg)
    def recover(self):
        self.recovers += 1
        self._set_state("recovering", "reconnecting")
        self._set_state("ok" if self.cable else "down", "" if self.cable else "no answer")
        return self.cable
    def release(self): self._set_state("down", "released")
    def read(self):
        self.reads += 1
        if self.state != "ok": raise DeviceDown(self)
        if not self.cable: self._set_state("down", "no answer"); raise DeviceDown(self)
        return 1.0

reader = Reader(); reader.recover()
claims = ws.devices.claim_resolver          # the scene does not declare the fake one
ws.devices.claim_resolver = lambda i: "real" if i == reader.id else claims(i)
attach_device(reader, kind="reader", sim=False, critical=True)
until(lambda: (ws.devices.get(reader.id) or {}).get("state") == "ok")

started, read, parked = predicate("started"), predicate("read"), predicate("parked")
hook = {"before": None, "fail": 0}
class Start(Action):
    resource = "robot"
    def pre(self): return ~started()
    def eff(self): return {"started": +started()}
    def execute(self): return "started"
class Read(Action):
    params, duration, resource = ["tube"], 1, "robot"
    def pre(self, t): return started() & ~read(t)
    def eff(self, t): return {"read": +read(t)}
    def execute(self, t):
        if hook["before"]: hook["before"](t)
        if hook["fail"]: hook["fail"] -= 1; return False
        reader.read(); return "read"
class Park(Action):
    resource = "robot"
    def pre(self):
        e = ~parked()
        for t in self._ctx_items(): e = e & read(t)
        return e
    def eff(self): return {"parked": +parked()}
    def execute(self): return "parked"
class OperatorPark(Park): trigger = "park"
A = types.SimpleNamespace(__name__="devdown", ROUTE=[Start, Read, Park], setup=lambda **k: {
    "initial_facts": frozenset(), "objects": {"tube": [0, 1]}, "goal": lambda s: ("parked",) in s,
    "item_done": lambda s, t: ("read", t) in s, "item_components": lambda w, t: []})

steps, _step = [], rt.step
rt.step = lambda label, level="info": (steps.append((level, str(label))), _step(label, level=level))[1]
def run():
    rt.reset(); steps.clear(); reader.reads = 0; rt.start(); out = {}
    t = threading.Thread(target=lambda: out.update(s=run_protocol(ws, core, A, recipes={}, project_name="devdown", tick_hz=50)), daemon=True)
    t.start(); return t, out
def errors(): return [s for lv, s in steps if lv == "error"]

def test():
    hook["fail"] = 2
    t, out = run(); t.join(20)
    ok("every device up: a failed step replans, no pause", out.get("s") and out["s"].name == "SUCCESS" and not errors(), (out, errors()))

    def cut(t): reader.cable = t != 1       # the cable goes before the second tube
    hook["before"] = cut; n = reader.recovers
    t, out = run()
    ok("used with the cable out: down, and the run pauses", until(lambda: rt.paused, 15) and reader.state == "down")
    hook["before"] = None; reader.cable = True; time.sleep(6)
    ok("the cable back for 6 s: nobody reconnects it", reader.state == "down" and reader.recovers == n and rt.paused)
    k = reader.reads; steps.clear(); rt.resume()
    ok("Resume without Recover: paused again", until(lambda: errors() and rt.paused, 10), steps)
    ok("... it says which device and what to press", errors() and "reader:fake is down (no answer)" in errors()[0] and "press Recover, then Resume" in errors()[0], errors())
    time.sleep(1); ok("... after one try, not fifty", reader.reads == k + 1, reader.reads - k)
    ws.devices.recover(reader.id); until(lambda: ws.devices.get(reader.id)["state"] == "ok"); time.sleep(0.5)
    ok("Recover: ok, and the run still waits", reader.state == "ok" and rt.paused)
    rt.resume(); t.join(20)
    ok("Resume: the run finishes", out.get("s") and out["s"].name == "SUCCESS", out)

try: test()
finally: broker.terminate()
print("FAILED: %s" % FAILS if FAILS else "ALL PASSED", flush=True)
os._exit(bool(FAILS))
