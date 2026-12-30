"""The project's recovery screen (launch.yaml ``recover:``, rt.ask screen=),
worked in a real browser. In simulation, about a minute per half.

    cd ~/Downloads/workspace/workspace && python3 -m workspace.tests.recover_screen 1 | 2 [folder for screenshots]

The Workspace server (its own ports, home and registry) launches a copy
of examples/recovery in which Place is stopped; headless
Chromium opens the operator screen and presses what an operator presses.
Proves:
  - the window opens with the question, above the bar: Park and Kill are
    not covered
  - its × answers nothing; the Start tile reads Answer and reopens it;
    so does the message line; a page refresh shows it again
  - each answer goes back to the action; the window closes with it
  - (2) Park during a question: it is answered first, the tube in the
    gripper is put down, then the run parks
  - (2) a screen that fails to load: the card, its Dismiss, and Answer again
"""
import base64, json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request
import websocket

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
HALF = int(sys.argv[1])
SHOTS = sys.argv[2] if len(sys.argv) > 2 else None
PORT, RUN_PORT, CDP_PORT = (p + 10 * HALF for p in (5920, 5921, 5922))
for p in (PORT, RUN_PORT, CDP_PORT):
    with socket.socket() as k:
        if k.connect_ex(("127.0.0.1", p)) == 0: sys.exit(f"port {p} is in use: an earlier run of this test is still up")
TMP = tempfile.mkdtemp(prefix="recover_")
P = os.path.join(TMP, "recovery")
shutil.copytree(os.path.join(ROOT, "examples", "recovery"), P,
                ignore=shutil.ignore_patterns("log", "records", "replays", "core", "__pycache__"))

# The simulated robot stops half-way, as in tests/err_halt.py: going in
# with a hit, going in with an alarm, going out with a hit (half 2: the first only).
with open(P + "/actions.py", "a") as f:
    f.write('''

_STOPS = [("in", -700), ("in", -600), ("out", -700)][:%d]
_execute = Place.execute
def _stopped(self, tube):
    core = self.ctx.workspace.components["core"]
    sim = object.__getattribute__(core.robot_api, "_api")
    if _STOPS and not hasattr(sim, "_real_lmove"):
        where, code = _STOPS.pop(0)
        sim._real_lmove = sim.lmove
        def lmove(*a, **k):
            real = sim._real_lmove
            if (where == "in") != bool(core.tool_holds_load()):
                return real(*a, **k)
            sim.lmove = real
            del sim._real_lmove
            real(**{**k, "joint": [(p + q) / 2 for p, q in zip(sim.joints, k["joint"])]})
            return code
        sim.lmove = lmove
    return _execute(self, tube)
Place.execute = _stopped
''' % (3 if HALF == 1 else 1))
if HALF == 2:
    open(P + "/hmi/recover.js", "w").write("export default { mount() { throw new Error('broken'); } };")
json.dump({"version": 1, "workspaces": [{"name": "recovery", "path_to_file": P + "/main.py", "port": RUN_PORT}]},
          open(TMP + "/registry.json", "w"))

FAILS, t0 = [], time.time()
def ok(label, c, x=""):
    print(f"{time.time() - t0:4.0f} s  " + ("PASS " if c else "FAIL ") + label, "" if c else x, flush=True)
    if not c: FAILS.append(label)

import site
env = {**os.environ, "HOME": TMP, "PYTHONUSERBASE": site.getuserbase(), "HOST": "127.0.0.1", "PORT": str(PORT),
       "ORCH_REG_PATH": TMP + "/registry.json", "OMP_NUM_THREADS": "1",
       # offline: a fresh HOME would register as a new system on the account server
       # every run (and its first version would go to GitHub) — 55 of them by 2026-12-28
       "DORNA_ACCOUNT_SERVER": "http://127.0.0.1:9", "DORNA_SYNC": "0"}
env.pop("SUDO_USER", None)
server = subprocess.Popen([sys.executable, "gui/server.py"], cwd=os.path.join(ROOT, "workspace"), env=env, start_new_session=True,
                          stdout=open(TMP + "/server.log", "w"), stderr=subprocess.STDOUT)
chrome = subprocess.Popen(["chromium", "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                           f"--remote-debugging-port={CDP_PORT}", "--remote-allow-origins=*", "--window-size=1280,800",
                           f"--user-data-dir={TMP}/chrome", "about:blank"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def get(url, body=None):
    req = urllib.request.Request(url, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=30))
def wait(fn, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            v = fn()
            if v: return v
        except Exception: pass
        time.sleep(0.1)
    return None
API = f"http://127.0.0.1:{PORT}/orchestrator/api/workspace/recovery"
cmd = lambda c, **k: get(API + "/cmd", {"cmd": c, **k})
status = lambda: get(API + "/status")

class Page:
    def __init__(s):
        tab = wait(lambda: next(t for t in get(f"http://127.0.0.1:{CDP_PORT}/json") if t["type"] == "page"))
        s.ws, s.id = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=30), 0
        s.call("Emulation.setDeviceMetricsOverride", width=1280, height=800, deviceScaleFactor=1, mobile=False)
    def call(s, method, **params):
        s.id += 1; s.ws.send(json.dumps({"id": s.id, "method": method, "params": params}))
        while True:
            m = json.loads(s.ws.recv())
            if m.get("id") == s.id: return m.get("result", m)
    def js(s, expr):
        r = s.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r: raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")
    def point(s, find):
        """The middle of what ``find`` returns — None when something covers it."""
        return s.js(f"""(() => {{ const e = ({find}); if (!e) return null; const r = e.getBoundingClientRect();
          if (!r.width) return null; const x = r.x + r.width/2, y = r.y + r.height/2;
          const root = e.getRootNode(), h = root.elementFromPoint(x, y), top = document.elementFromPoint(x, y);
          return h && e.contains(h) && (root === document ? e.contains(top) : top === root.host) ? [x, y] : null; }})()""")
    def tap(s, find):
        p = wait(lambda: s.point(find), 10)
        if not p: return False
        for t in ("mousePressed", "mouseReleased"):
            s.call("Input.dispatchMouseEvent", type=t, x=p[0], y=p[1], button="left", clickCount=1)
        return True
    def shot(s, name):
        if SHOTS:
            os.makedirs(SHOTS, exist_ok=True); time.sleep(0.5)
            open(f"{SHOTS}/{name}.png", "wb").write(base64.b64decode(s.call("Page.captureScreenshot", format="png")["data"]))

IN = "document.querySelector('#recoverBody > div')?.shadowRoot"
Q = lambda sel: f"document.querySelector({json.dumps(sel)})"
S = lambda sel: f"{IN}?.querySelector({json.dumps(sel)})"
CARD = lambda label: f"[...document.querySelectorAll('#msgStack .msg-card button')].find(b => b.textContent.trim() === {json.dumps(label)})"
START = Q("#pendantStart")
def half1(pg, open_, label, title):
    cmd("start", kwargs={"tube_count": 2})
    ok("a hit in Place: the window opens by itself", wait(lambda: open_() and title() == "The robot hit something", 60), (label(), title(), status()))
    time.sleep(0.4); pg.shot("1_stopped")
    ok("... Park and Kill are not covered and can be pressed", all(pg.point(Q(b)) and not pg.js(Q(b) + ".disabled") for b in ("#pendantPark", "#pendantKill")))
    ok("... nothing is drawn over it, the question is said once", pg.js("document.querySelectorAll('#msgStack .msg-card').length") == 1 and pg.js("document.getElementById('msgStack').hidden"))
    ok("... everything of the screen is inside the window", pg.js(f"(() => {{ const m = {S('main')}; return m.scrollHeight <= m.clientHeight + 1; }})()"))
    ok("... the tile reads Answer", label() == "Answer" and not pg.js(START + ".disabled"), label())
    pg.tap(Q("#btnRecoverClose")); time.sleep(0.4)
    ok("×: hidden, the run still waits", not open_() and status()["state"] == "PAUSED" and label() == "Answer", (label(), status().get("state")))
    pg.shot("2_closed")
    pg.tap(START); ok("Answer opens it again", wait(open_, 5))
    pg.tap(Q("#btnRecoverClose")); time.sleep(0.2)
    pg.tap("[...document.querySelectorAll('.pendant-overlay .msg-chip')].find(e => e.offsetWidth)"); ok("the message line opens it too", wait(open_, 5))
    pg.call("Page.reload"); ok("after a refresh it is there", wait(lambda: open_() and title() == "The robot hit something"))

    pg.tap(S("[data-answer=out]"))
    ok("Move out: the next question, on its own screen", wait(lambda: open_() and title() == "Fix the tube, then choose"), title())
    time.sleep(0.4); pg.shot("3_in_gripper")
    pg.js("window.__sent = []; { const s = WebSocket.prototype.send; WebSocket.prototype.send = function (d) { window.__sent.push(d); return s.call(this, d); }; } 0")
    pg.tap(S("[data-meth=tool_disable]")); time.sleep(0.5); pg.tap(S("[data-meth=tool_enable]"))
    ok("... Open and Close gripper are sent", wait(lambda: len(pg.js("window.__sent.filter(x => /tool_(dis|en)able/.test(x))")) == 2, 5))
    pg.tap(S("[data-answer=retry]"))
    ok("Try again: placed again, the alarm asks", wait(lambda: open_() and title() == "The robot stopped with an alarm"), title())
    time.sleep(0.4); pg.shot("4_alarm")
    pg.tap(S("[data-answer=out]")); wait(lambda: title() == "Fix the tube, then choose")
    pg.tap(S("[data-answer=removed]"))
    ok("Take the tube out: on with A2, a hit going out", wait(lambda: open_() and title() == "The robot hit something" and pg.js(S("header p") + ".textContent").find("A2") > 0), title())
    pg.tap(S("[data-answer=out]"))
    ok("... the tube is in the decapper: its own screen", wait(lambda: open_() and title() == "Look at the tube, then choose"), title())
    time.sleep(0.4); pg.shot("5_in_decapper")
    pg.tap(S("[data-answer=seated]"))
    ok("Go on: capped, the run finishes", wait(lambda: status()["state"] not in ("RUNNING", "PAUSED", "PARKING"), 60) and not status().get("last_error"), status())
    ok("... the window is gone, the tile is Start again", not open_() and wait(lambda: label() == "Start", 5), label())

def half2(pg, open_, label, title):
    cmd("start", kwargs={"tube_count": 1})
    ok("a screen that fails to load: the card", wait(lambda: pg.point(CARD("Move out")), 60) and not open_())
    pg.shot("6_card")
    pg.tap(CARD("Dismiss")); time.sleep(0.5)
    ok("... Dismiss puts it away, the tile reads Answer", not pg.point(CARD("Move out")) and label() == "Answer", label())
    pg.tap(START); ok("... Answer brings it back", wait(lambda: pg.point(CARD("Move out")), 5))
    pg.tap(CARD("Move out")); ok("... its button answers", wait(lambda: pg.point(CARD("Try again"))))
    x, y = pg.point(Q("#pendantPark"))
    pg.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1); time.sleep(2.4)
    pg.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
    ok("Park, held: the question comes back", wait(lambda: pg.point(CARD("Try again")), 10))
    pg.tap(CARD("Try again"))
    ok("... answered: the run parks", wait(lambda: status()["state"] == "PARKING", 30))
    log = lambda: open(P + "/log/workspace.log").read()
    ok("... and ends there: the tube was placed, not capped", wait(lambda: status()["state"] not in ("RUNNING", "PAUSED", "PARKING"), 40)
       and "BT leaf DONE : place(t0) (branch=seated)" in log() and "BT leaf DONE : cap(" not in log(), status())

try:
    ok("the server is up", wait(lambda: get(API + "/launch_config")["kwargs_schema"]["_recover"]["src"] == "recover.js"), open(TMP + "/server.log").read()[-800:])
    pg = Page()
    # the 3D view is not what this proves, and drawing it without a GPU takes the whole machine
    pg.call("Network.enable"); pg.call("Network.setBlockedURLs", urls=[f"http://127.0.0.1:{RUN_PORT}/"])
    cmd("launch"); ok("the project is launched", wait(lambda: status().get("state") in ("IDLE", "READY"), 60), status())
    cmd("speed", speed=16)
    url = f"http://127.0.0.1:{PORT}/orchestrator/workspace.html?name=recovery&pendant=1"
    pg.call("Page.navigate", url=url)
    open_ = lambda: pg.js("document.getElementById('recoverOverlay')?.classList.contains('show')")
    label = lambda: pg.js(START + "?.textContent.trim()")
    title = lambda: pg.js(S("h1") + "?.textContent")
    wait(lambda: label() == "Start")
    (half1 if HALF == 1 else half2)(pg, open_, label, title)
finally:
    try: cmd("kill")
    except Exception as ex: print("kill:", ex)
    for p in (chrome, server):
        p.terminate()
        try: p.wait(10)
        except subprocess.TimeoutExpired: p.kill()
print(f"\n{time.time() - t0:.0f} s", "ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
if FAILS: print("logs:", TMP)
else: shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
