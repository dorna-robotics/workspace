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
    Nothing is saved: the fit is fast (about 1.5 s), so it runs when needed.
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
        server's result - ``result["result"]`` "PASS" with ``tvec`` /
        ``rvec`` (the camera in world: mm / rotation vector in degrees, as
        a detection reports a pose), or "FAIL" (``gates`` name the one
        that failed). None when the call failed (the vision server is
        then down).

        ``sim_return`` - the result returned in simulation. ``limits`` -
        gate overrides (dorna_vision.camera_fit)."""
        if self.vision.simulation:
            return sim_return
        req = self.fit_request()
        if not req["holes"]:
            raise ValueError(f"{self.name}: the scene has no fixture plate - nothing to fit the camera to")
        out = self.vision.fit(req, limits=limits)
        return None if out is None else out[0]

    def operator_fit(self) -> str:
        """No-arg :meth:`fit` for the operator's "Fit camera" button: one
        line - PASS with where the camera is, or FAIL with the gate."""
        r = self.fit()
        if r is None:
            return "FAIL - the vision server did not answer (its card says why)"
        if self.vision.simulation:
            return "simulation - no photo, nothing fitted"
        if r["result"] == "PASS":
            g = {x["gate"]: x["value"] for x in r["gates"]}
            return (f"PASS - tvec {[round(v, 2) for v in r['tvec']]} mm, rvec {[round(v, 2) for v in r['rvec']]} deg; "
                    f"{g.get('scene')} from the scene, {g.get('accuracy')}")
        bad = [f"{x['gate']}: {x['value']} (needs {x['limit']})" for x in r["gates"] if not x["pass"]]
        return "FAIL - " + "; ".join(bad)

    def operator_actions(self) -> list[dict]:
        return super().operator_actions() + [
            {"label": "Fit camera", "method": "operator_fit", "icon": "eye", "group": "Inspect",
             "hint": "find where the camera really is from one photo of the plates, and prove it"}]
