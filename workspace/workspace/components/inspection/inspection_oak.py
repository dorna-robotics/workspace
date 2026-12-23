import json
import os
from copy import deepcopy

import numpy as np
from mergedeep import merge
from dorna2.pose import xyzabc_to_T

from workspace.components.factory import register
from workspace.components.fixture_plate.fixture_plate import FixturePlate
from workspace.components.inspection.inspection import Inspection
from workspace.components.work import pure


@register("inspection_oak_w")
class InspectionOakW(Inspection):
    """Luxonis OAK-1 W (USB, Sony IMX378 12 MP, wide lens) on its bar
    clamp, looking down: the overhead camera. It hangs under a camera
    frame's bar — attached in the scene to the frame's ``mount`` anchor
    by its ``hole_0``; more cameras on one bar = the same anchor with an
    x ``offset``.

    Frame (mm), measured off inspection_oak_w.glb (the 4 ft frame's STEP,
    camera + clamp split out): origin = ``hole_0`` = the clamp's seat on
    the bar underside. The body (36 x 54.5 x 27.8) hangs below it:
    x -18.7..17.3, y -22.1..32.4, z -32.4..-4.6; the clamp wraps the bar
    up to z 30.4.

        hole_0   the clamp's seat on the bar (attach point)
        center   the body's centre
        lens     the lens, looking down: 180 deg about y, so its z axis
                 = -z and the image's x axis = -x (as the camera fit
                 finds it on the bench). The drawing value — where the
                 lens really is comes from the camera fit

    The driver type is the component's fact (the scene authors only
    server / serial_number): "oak", colour only (mode "bgr"), no stream
    dict = the full 4056 x 3040 frame; exposure and white balance stay
    on the camera's auto.

    Camera fit (:meth:`fit`, the "Fit camera" button): the vision server
    finds where the camera really is from one fresh photo of the bench -
    the fixture plates' holes and edges, starting from (and bounded by)
    this component's ``lens`` anchor - and proves it with its gates. It
    answers PASS or FAIL; what a FAIL means for a run (pause, retry,
    carry on) is the calling action's decision, never this component's.
    Every attempt is written to ``<core>/camera_fit/<name>_last.json``
    (+ ``.jpg``, the check picture); a PASS also to ``<name>.json`` /
    ``.jpg`` - the fitted pose. A FAIL never touches the fitted pose.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [-0.7, 5.15, -18.5, 0, 0, 0],
                          "lens": [0, 0, -28, 0, 180, 0],
                          "hole_0": [0, 0, 0, 0, 0, 0]}},
        collision_box={"body": [
            {"pose": [0, 2.5, -16.5, 0, 0, 0], "scale": [40, 56, 33], "padding_enabled": True},   # body + clamp below the bar
        ]},
        camera_cfg={"type": "oak", "mode": "bgr", "stream": None},
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Inspection.DEFAULTS)  # default
        merge(prm, self.DEFAULTS)  # self
        merge(prm, cfg)  # cfg
        merge(prm, kwargs)  # kwargs

        # this camera only has hole_0 / center / lens — drop the base's extras (nothing is placed on it)
        for a in ("place", "hole_1", "hole_2", "hole_3"):
            prm["anchors"]["body"].pop(a, None)

        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))

        # init
        super().__init__(name=name, workspace=workspace, **prm)
        self.slot = {"body": []}

    # ── Camera fit ─────────────────────────────────────────────────────

    @pure
    def fit_request(self) -> dict:
        """What the scene says this camera should see, world mm: every
        fixture plate's holes and top rectangle, and the lens pose (4x4,
        z = the view direction). Nothing that can be put in the wrong
        place - no racks, no items, no robot."""
        holes, plates = [], []
        for comp in self.workspace.components.values():
            if isinstance(comp, FixturePlate):
                body = comp.assembly["body"]
                holes += [[float(v) for v in body.pose(h)[:3]] for h in comp.holes]
                plates.append([[float(v) for v in body.pose(f"corner_{i}")[:3]] for i in range(4)])
        return {"holes": holes, "plates": plates,
                "lens_T": np.asarray(xyzabc_to_T(self.lens_pose()), float).tolist()}

    def fit(self, sim_return={"result": "PASS", "gates": []}, limits=None):
        """Fit this camera on a fresh photo and prove it: the vision
        server's result - ``result["result"]`` "PASS" (``camera_mm``: the
        lens position found, ``p``: the pose) or "FAIL" (``gates`` name
        the one that failed). None when the call failed (the vision
        server is then down). Saves as the class doc says.

        ``sim_return`` - the result returned in simulation (nothing is
        saved). ``limits`` - gate overrides (dorna_vision.camera_fit)."""
        if self.vision.simulation:
            return sim_return
        req = self.fit_request()
        if not req["holes"]:
            raise ValueError(f"{self.name}: the scene has no fixture plate - nothing to fit the camera to")
        out = self.vision.fit(req, limits=limits)
        if out is None:
            return None
        result, picture = out
        d = self._fit_dir()
        if d is not None:
            rec = dict(result, component=self.name, scene_lens=self.lens_pose())
            names = [f"{self.name}_last"] + ([self.name] if result.get("result") == "PASS" else [])
            for n in names:
                self._write(os.path.join(d, n + ".json"), json.dumps(rec, indent=1).encode())
                self._write(os.path.join(d, n + ".jpg"), picture)
        return result

    def operator_fit(self) -> str:
        """No-arg :meth:`fit` for the operator's "Fit camera" button: one
        line - PASS with where the lens is, or FAIL with the gate."""
        r = self.fit()
        if r is None:
            return "FAIL - the vision server did not answer (its card says why)"
        if self.vision.simulation:
            return "simulation - no photo, nothing fitted"
        d = self._fit_dir()
        pic = f" - check picture {os.path.join(d, self.name + '_last.jpg')}" if d else ""
        if r["result"] == "PASS":
            g = {x["gate"]: x["value"] for x in r["gates"]}
            return (f"PASS - lens at {r['camera_mm']} mm, {g.get('scene')} from the scene, "
                    f"{g.get('accuracy')}{pic}")
        bad = [f"{x['gate']}: {x['value']} (needs {x['limit']})" for x in r["gates"] if not x["pass"]]
        return "FAIL - " + "; ".join(bad) + pic

    def operator_actions(self) -> list[dict]:
        return super().operator_actions() + [
            {"label": "Fit camera", "method": "operator_fit", "icon": "eye", "group": "Inspect",
             "hint": "find where the camera really is from one photo of the plates, and prove it"}]

    def _fit_dir(self):
        core = self.workspace.components.get("core")
        d = core._core_dir() if core is not None else None
        if d is None:
            return None
        d = os.path.join(str(d), "camera_fit")
        os.makedirs(d, exist_ok=True)
        return d

    @staticmethod
    def _write(path, data: bytes):
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
