"""A pump or pipettor lost, or refusing, at each of its calls in turn: the
pump and pipetting examples from Start to Park, every robot move replaced by
"done" (device-guide §5). In simulation, about a minute.

    cd ~/Downloads/workspace/workspace && python3 -m workspace.tests.liquid_down

The plunger is modelled: Recover empties it. Proves, for every call:
  - lost: pauses, Resume without Recover pauses again, then the run finishes
  - refused: pauses once and says so, then the run finishes
  - nothing is left in a vessel or extended while it waits
  - every tube ends with its dose; never a second tip onto the first
Not proved: a dose cut off halfway (the call is lost before it moves).
"""
import sys,os,shutil,tempfile,threading,time
import subprocess
NAMES=("pipetting","pump"); T0=time.time()
if len(sys.argv)<2:                     # both examples, each in its own process
    runs=[subprocess.Popen([sys.executable,"-m","workspace.tests.liquid_down",n]) for n in NAMES]
    bad=[r.wait() for r in runs]; print("FAILED" if any(bad) else "ALL PASSED"); sys.exit(any(bad))
name=sys.argv[1]; port=8995+NAMES.index(name)
ROOT=os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from workspace.workspace import Workspace
from workspace.devices import DeviceDown
import workspace.recipes.recipe as RR, workspace.recipes.dip as DP
from workspace.recipes.doser import DosingSite
P=os.path.join(tempfile.mkdtemp(prefix="nm_"),name)
shutil.copytree(os.path.join(ROOT,"examples",name),P,ignore=shutil.ignore_patterns("log","records","replays","__pycache__"))
sys.path.insert(0,P); os.chdir(P)
import main as M
ws=Workspace(config_path=[os.path.join(P,x) for x in M.LAUNCH["scene"]],port=port,project_dir=P)
rt,core=ws.rt,ws.components["core"]; assert core._simulation_mode
R=RR.Recipe; where={"in":None,"arm":False}; tube={}
R._move_along_path=lambda self,*a,**k:None
R._run_exit_group=lambda self,*a,**k:True
R._tail_deposit=lambda self,*a,**k:(False,None)
R.park=lambda self,*a,**k:True
def imm(self,dist=0,anchor="place",**k): assert where["in"] is None; where["in"]=anchor; return True
def ret(self,dist=0,anchor="place",**k): where["in"]=None; return True
R.immerse,R.retract=imm,ret
steps=[]; _s=rt.step
rt.step=lambda label,level="info":(steps.append((level,str(label))) if level!="progress" else None,_s(label,level=level))[1]
n=[0]; fault={"at":0,"kind":""}; tips={"on":0,"max":0}; ops=[]
def gate(op,do):
    def f(*a,**k):
        n[0]+=1; ops.append(op)
        if st.state!="ok": raise DeviceDown(st)
        if n[0]==fault["at"]:
            if fault["kind"]=="lost": st._set_state("down","cable out"); raise DeviceDown(st)
            return False
        return do(*a,**k)
    return f
if name=="pipetting":
    st=ws.components["pipettor"].pump; kw={"transfer_count":2}; held=[0]
    def asp(v,**k): held[0]+=v; return True
    def dis(v,**k):
        got=min(v,held[0]); held[0]-=got; tube[where["in"]]=tube.get(where["in"],0)+got; return True   # an empty tip pushes air, and says True
    st.aspirate,st.dispense=gate("aspirate",asp),gate("dispense",dis); st.eject_tip=gate("eject",lambda **k:True)
    def home(): held[0]=0
    pk,ej=DosingSite.pick_tip,DosingSite.eject_tip
    def pick(self,*a,**k): r=pk(self,*a,**k); tips["on"]+=1; tips["max"]=max(tips["max"],tips["on"]); return r
    def eject(self,*a,**k): r=ej(self,*a,**k); tips["on"]-=1; return r      # not when it raises
    DosingSite.pick_tip,DosingSite.eject_tip=pick,eject
    want={"A2":400,"A3":400}
else:
    c=ws.components["pump_1"]; st=c.pump; kw={"batch_size":2}; st._sim_wait=lambda s:True
    st.move_to_steps=gate("move",st.move_to_steps); st.valve_to=gate("valve",st.valve_to)
    arm=ws.components["needle_dispense_arm_1"]; d,u=arm.down,arm.up
    arm.down=lambda *a,**k:(where.update(arm=True),d(*a,**k))[1]; arm.up=lambda *a,**k:(where.update(arm=False),u(*a,**k))[1]
    def home(): st._sim_steps=0
    vd=DosingSite.dispense
    def disp(self,v,**k):
        ok=vd(self,v,**k)
        if ok: tube[where["in"]]=tube.get(where["in"],0)+v
        return ok
    DosingSite.dispense=disp; want=None
st._set_state("ok","")
dflt={k:v.get("default") for k,v in (M.LAUNCH.get("default") or {}).items() if isinstance(v,dict)}; dflt.update(kw)
tip0={k:c for k,c in ws.components.items()}
def run(at,kind):
    global want
    rt.reset(); steps.clear(); ops.clear(); tube.clear(); n[0]=0; fault.update(at=at,kind=kind); tips.update(on=0,max=0); where.update({"in":None,"arm":False}); home(); rt.start()
    out={}; th=threading.Thread(target=lambda:out.update(s=M.workflow_fn(workspace=ws,core=core,**dflt)),daemon=True); th.start()
    bad=[]; pauses=0; t=time.time()
    while th.is_alive() and time.time()-t<12:
        time.sleep(.02)
        if rt.paused:
            time.sleep(.05); pauses+=1
            if where["in"] or where["arm"]: bad.append("left in the vessel")
            if kind=="lost" and pauses==1: rt.resume(); continue   # Resume without Recover first
            home(); st._set_state("ok",""); rt.resume()        # Recover, or what the message of a refusal asks for: both home it
            if pauses>4: break
    r=getattr(out.get("s"),"name",out.get("s"))
    if r!="SUCCESS": bad.append(f"run {r} {[s for s in steps if s[0]=='error'][-1:]}")
    expect={"lost":2,"refused":1}.get(kind,0)
    if pauses!=expect: bad.append(f"pauses {pauses}, expected {expect}")
    say={"lost":"press Recover, then Resume","refused":"refused"}.get(kind)
    if say and not any(say in s for l,s in steps if l=="error"): bad.append(f"no message {say!r}")
    if want is None: want=dict(tube)
    if tube!=want: bad.append(f"doses {tube}, expected {want}")
    if tips["max"]>1 or tips["on"]: bad.append(f"tips {tips}")
    return bad
b=run(0,""); calls=n[0]; seq=list(ops); print(f"{name}: no fault: {'PASS' if not b else b}; {calls} pump calls; doses {tube}",flush=True)
F=int(bool(b))
if not b:
    for kind in ("lost","refused"):
        for i in range(1,calls+1):
            b=run(i,kind); F+=bool(b)
            if b: print("FAIL",kind,"at call",i,seq[i-1],b,flush=True)
        print(f"{name}: {kind} at each of {calls} calls: {'PASS' if not F else str(F)+' FAIL'}  {time.time()-T0:.0f}s",flush=True)
shutil.rmtree(os.path.dirname(P),ignore_errors=True); sys.stdout.flush(); os._exit(bool(F))
