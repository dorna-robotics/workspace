#!/usr/bin/env python3
"""make_thumbs.py OUTDIR PROJECT [type,type]: render the library pictures (the
scene builder's own renderer, headless chromium, :5000 running) and save
OUTDIR/<type>.png (static/CAD/thumbs). Rerun after adding or changing a part;
it skips pictures that exist (delete one to remake it)."""
import json, os, random, subprocess, sys, tempfile, time, urllib.request, base64
import websocket
out, project = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
types = json.load(urllib.request.urlopen(f"http://localhost:5000/scene-builder/api/catalog?devmode={project}"))["items"]
if len(sys.argv) > 3: types = sys.argv[3].split(",")
port = random.randint(20000, 40000)
prof = tempfile.mkdtemp(prefix="gth-")
p = subprocess.Popen(["chromium", "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={prof}",
    "--window-size=1024,768", "--no-first-run", "--disable-gpu", "--use-gl=swiftshader", "--enable-unsafe-swiftshader",
    "--remote-allow-origins=*", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(100):
        try:
            page = next(t for t in json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json")) if t.get("type") == "page"); break
        except Exception: time.sleep(0.2)
    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=600)
    n = [0]
    def cmd(m, **pr):
        n[0] += 1; i = n[0]; ws.send(json.dumps({"id": i, "method": m, "params": pr}))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == i: return r.get("result", {})
    cmd("Page.enable")
    cmd("Page.navigate", url=f"http://localhost:5000/scene-builder/index.html?devmode=1&project={project}")
    for _ in range(120):
        time.sleep(1)
        v = cmd("Runtime.evaluate", expression="typeof window.__sbRenderThumb", returnByValue=True)
        if v.get("result", {}).get("value") == "function": break
    ok = 0
    types = [t for t in types if not os.path.exists(os.path.join(out, t + ".png"))]
    for t in types:
        r = cmd("Runtime.evaluate", expression=f"window.__sbRenderThumb({json.dumps(t)})", awaitPromise=True, returnByValue=True)
        u = r.get("result", {}).get("value")
        if isinstance(u, str) and u.startswith("data:image/png;base64,"):
            open(os.path.join(out, t + ".png"), "wb").write(base64.b64decode(u.split(",", 1)[1])); ok += 1
        else:
            print("FAIL", t, flush=True)
    print("saved", ok, "of", len(types), flush=True)
finally:
    p.kill()
