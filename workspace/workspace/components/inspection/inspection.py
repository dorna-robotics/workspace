from contextlib import contextmanager
from copy import deepcopy
from mergedeep import merge
import numpy as np
from dorna2 import Solid
from dorna2 import pose as dorna_pose

from workspace.components.work import pure

from workspace.components.inspection.vision_server import VisionServer
from workspace.components.inspection.vision_station import VisionStation


class Inspection:
    """Camera component: one camera on a vision server, its session and
    detections through :class:`VisionStation`.

    The ``Camera`` object and ``Detection`` runtime live on the vision
    server (typically a different Pi where the camera is plugged in). The
    server is its own component and device (``vision_server``); this
    camera names it in ``camera_cfg.server`` — declared above it in the
    scene. Two cards: ``camera:<sn>`` is the camera hardware (the vision
    server process publishes it), the server's card is every capture and
    detection (a failure puts it down; Recover there).

    Simulation:
        ``simulation=True`` (or no server / no serial) → no session,
        ``detect()`` returns the caller's ``sim_return``. Robot motions in
        the recipes are NOT gated on simulation — only the vision calls.
    """

    DEFAULTS = dict(
        anchors={"body":{"center":[0, 0, 0, 0, 0, 0], "lens": [0, 0, 0, 0, 0, 0], "place": [0, 0, 0, 0, 0, 0],
                "hole_0":[25, 25, 0, 0, 0, 0], "hole_1": [-25, 25, 0, 0, 0, 0], "hole_2": [-25, -25, 0, 0, 0, 0], "hole_3": [25, -25, 0, 0, 0, 0],}},
        # All camera-related config under one dict. ``server`` names the
        # vision_server component, ``serial_number`` the camera it should
        # manage; the rest is forwarded to ``camera_add`` on the server.
        camera_cfg={
            "server": "",
            "serial_number": "",
            # Camera driver on the vision server: "d405" (RealSense,
            # depth+color), "ueye_xs" (IDS uEye XS, color + autofocus),
            # "hikrobot" (Hikrobot GigE, color) or "oak" (Luxonis OAK
            # over USB, e.g. the OAK-1 W: color, factory intrinsics).
            "type": "d405",
            "stream": {"width":1280, "height":720, "fps":30},
            "mode": "bgrd",
            "filter": {},
            "exposure": None,
            "native_res": None,
            # "trigger": a photo only when something asks for one.
            # "continuous": the camera takes ``stream.fps`` photos a second
            # all the time and the vision server keeps the last
            # ``history_s`` seconds in memory; every run then saves a photo
            # before and after each action and a video of each robot stop,
            # at ``photo_scale`` (1, 0.5, 0.25) of the camera's size
            # (workspace/episode.py, data-collection-guide).
            "acquisition": "trigger",
            "history_s": 2,
            "photo_scale": 0.5,
            # True: the pendant's Watch section shows this camera's live
            # video. Needs "continuous".
            "live": False,
        },
        simulation=True,
    )

    def __init__(self, name: str, workspace, type=None, **kwargs):
        # prm
        prm = deepcopy(self.DEFAULTS)
        merge(prm, kwargs)

        # init
        self.name = name
        self.workspace = workspace
        self.type = type

        # assembly
        self.assembly = {
            k: Solid(type=self.type, anchors=prm["anchors"][k], component=self.name, **({"collision_box": cb[k]} if (cb := prm.get("collision_box")) and k in cb else {})) for k in prm["anchors"]
        }

        # slot
        self.slot = {
           "body": ["place"]
        }

        # The camera's session on its server (VisionStation): the
        # simulation gate, camera_add on connect, the add_detection /
        # detect / close surface. Components build in scene order, so
        # the server is declared above the camera.
        cam_cfg = prm["camera_cfg"]
        server = None
        if cam_cfg["server"]:
            comp = workspace.components.get(cam_cfg["server"])
            if not isinstance(comp, VisionServer):
                raise ValueError(f"{name}: camera_cfg.server {cam_cfg['server']!r} is not a "
                                 f"vision_server declared above it in the scene")
            server = comp.server
        self.vision = VisionStation(
            server=server,
            serial_number=cam_cfg["serial_number"],
            camera_cfg=cam_cfg,
            simulation=prm["simulation"],
            label=self.name,
        )

        # Detection the operator "Detect" button runs (the last one
        # registered via ``add_detection``; defaults to "default").
        self._default_detection = "default"
        self._lens_in_body = None       # the last fit that passed (lens_view)

    @property
    def warnings(self) -> list[str]:
        """What the operator should know (Workspace.say_warnings)."""
        return [self.vision.warning] if self.vision.warning else []

    @property
    def device_ids(self) -> list[str]:
        """Device ids this component depends on. See docs/device-guide.md §8."""
        sn = self.vision.serial_number
        return [f"camera:{sn}"] if sn else []

    def device_claim(self, device_id: str) -> str:
        """Project-level sim/real claim for ``device_id``.

        The vision server owns the camera's bus entry (it holds the USB
        handle), so the workspace cannot truthfully publish the camera
        as sim. Instead, this method tells the panel + orchestrator
        that *this project* uses the camera in sim mode — a workspace-
        side annotation that overlays the daemon's bus state without
        overwriting it.
        """
        sn = self.vision.serial_number
        if sn and device_id == f"camera:{sn}":
            return "sim" if self.vision.simulation else "real"
        return "real"

    # ── Convenience wrappers (delegate to the helper) ──────────────────

    def add_detection(self, name: str, **detection_preset) -> bool:
        self._default_detection = name
        return self.vision.add_detection(name, **detection_preset)

    @pure
    def lens_pose(self) -> list:
        """The lens's CURRENT world pose (xyzabc) — the per-capture
        frame the Inspector passes so detections report in scene
        coordinates. Fixed vs robot-mounted is purely where this
        component sits in the kinematic tree."""
        return [float(v) for v in self.assembly["body"].pose("lens")]

    def capture(self, name: str, data=None, camera_in_world=None) -> dict:
        """Capture a fresh atomic snapshot (camera frames + robot joints)
        and cache it server-side. Pair with ``detect(name, use_last=True)``
        so detection runs only on a confirmed-fresh frame. See
        VisionStation.capture for the reply shape and ``data`` modes.
        """
        return self.vision.capture(name, data=data, camera_in_world=camera_in_world)

    @property
    def continuous(self) -> bool:
        """Does this camera record (``camera_cfg.acquisition``)? False in
        simulation."""
        return self.vision.continuous

    @property
    def live_view(self) -> dict | None:
        """The camera's live video for the Watch section, None when the
        scene does not ask for one (``camera_cfg.live``): where a page
        finds it, or ``{"simulation": True}``."""
        if not self.vision.live:
            return None
        return {"simulation": True} if self.vision.simulation else self.vision.live_video

    def lens_view(self) -> dict:
        """How this continuous camera sees the scene, for a page that draws
        the CAD over its live picture (``GET /lens_view``): ``size``,
        ``K``, ``D`` (OpenCV's), and ``lens``, its pose (xyzabc) in the
        body of this component, whose solid is ``body`` in the 3D scene.

        The pose is fitted now, on one photo of the fixture plates
        (cam_fit). When that fails it is the last one that passed, else
        the scene's own, with ``why``. Never stops a run."""
        if not self.continuous:
            raise ValueError(f"{self.name}: only a continuous camera that is not simulated has a live picture")
        optics, scene = self.vision.about(), self.lens_pose()
        why = ""
        try:
            found = self.vision.look_once("lens_view", self.cam_fit_preset(), scene)
            if found:
                self._lens_in_body = self._in_body(found[0]["tvec"] + found[0]["rvec"])
            else:
                why = "the fixture plates are not clear enough in the picture"
        except Exception as ex:
            why = str(ex)
        fitted = self._lens_in_body is not None
        return {"size": [optics["stream"]["width"], optics["stream"]["height"]], "K": optics["K"], "D": optics["D"],
                "body": f"{self.name}_body", "lens": self._lens_in_body if fitted else self._in_body(scene),
                "why": "" if fitted else why}

    def _in_body(self, pose) -> list:
        """A world pose (xyzabc) in this component's body."""
        body = np.array(dorna_pose.xyzabc_to_T(self.assembly["body"].pose()))
        return [float(v) for v in dorna_pose.T_to_xyzabc(np.linalg.inv(body) @ np.array(dorna_pose.xyzabc_to_T(pose)))]

    # ── Recording (workspace/recordings.py) ────────────────────────────

    @pure
    def record_start(self, title: str) -> None:
        """Keep this continuous camera's live video as a file, from now to
        ``record_stop(title)``; started in a run, it ends with the run at
        the latest. ``title`` is its name in the Watch section; one of
        that name that is going on goes on. Returns at once. Nothing in
        simulation."""
        if self.vision.simulation:
            return
        if not self.continuous:
            raise ValueError(f"{self.name}: only a continuous camera records - camera_cfg: "
                             "acquisition: \"continuous\", stream: {fps: 10}")
        self.workspace.rt.recordings.start(self.name, title, self.vision.video_url)

    @pure
    def record_stop(self, title: str) -> None:
        """End the recording ``title``; nothing when it is not going on."""
        self.workspace.rt.recordings.stop(self.name, title)

    @pure
    @contextmanager
    def recording(self, title: str):
        """``with cam.recording("Filling"):`` - recorded while inside."""
        self.record_start(title)
        try:
            yield
        finally:
            self.record_stop(title)

    OPERATOR_RECORDING = "Recording"

    def operator_record(self) -> str:
        """The "Record" button: here and in the Watch section."""
        if not self.continuous:
            return "simulation - nothing recorded" if self.vision.simulation else "not a continuous camera - nothing recorded"
        self.record_start(self.OPERATOR_RECORDING)
        return "recording - it is in the Watch section"

    def operator_record_stop(self) -> str:
        """The "Stop recording" button."""
        going = self.workspace.rt.recordings.going(self.name, self.OPERATOR_RECORDING)
        self.record_stop(self.OPERATOR_RECORDING)
        return "saved - it is in the Watch section" if going else "nothing was recording"

    def frame(self, quality: int = 100):
        """One frame from this camera as JPEG bytes, no detection
        (VisionStation.frame); ``None`` in simulation."""
        return self.vision.frame(quality=quality)

    @pure
    def get_img(self, name: str, kind: str = "img", quality: int = 85, max_side=None, meta=False):
        """The named detection's last image as JPEG bytes (``"img"`` the
        drawn frame, ``"img_roi"`` the crop); ``None`` in simulation or
        on failure; ``meta=True`` adds the server's meta (the full frame's
        ``source_shape``). See VisionStation.get_img."""
        return self.vision.get_img(name, kind=kind, quality=quality, max_side=max_side, meta=meta)

    def detect(self, name: str, sim_return=[], use_last: bool = False, data=None, camera_in_world=None, **kwargs):
        """Run the named detection: the result list, ``[]`` when nothing
        is found, None when the read failed (the server is then down). By
        default captures a fresh frame first and runs on it; pass
        ``use_last=True`` to run on the previously cached frame. See
        VisionStation.detect.

        ``sim_return`` (device-guide §17) — the detection result returned
        in sim (default ``[]``); pass detections to inject them.
        """
        return self.vision.detect(name, sim_return=sim_return, use_last=use_last, data=data,
                                  camera_in_world=camera_in_world, **kwargs)

    # ── Camera fit (the vision server's "cam_fit" detection) ──────────

    @pure
    def cam_fit_preset(self, limits=None) -> dict:
        """The "cam_fit" detection's settings for this scene: every
        fixture plate's holes and top rectangle, world mm - nothing that
        can be put in the wrong place (no racks, no items, no robot).
        Register it with ``add_detection(name, **preset)`` and run it with
        ``detect(name, camera_in_world=self.lens_pose())``: the lens pose
        is the fit's start and bound. The result: ``[]`` on a FAIL, else
        one item whose ``tvec`` / ``rvec`` are the camera (the lens frame)
        in world, mm / rotation vector in degrees, with every ``gates``
        value, and ``outlines``, the plates in the picture's pixels; the
        detection's image shows every gate. ``limits`` - gate
        overrides (dorna_vision.camera_fit.LIMITS)."""
        from workspace.components.fixture_plate.fixture_plate import FixturePlate
        holes, plates = [], []
        for comp in self.workspace.components.values():
            if isinstance(comp, FixturePlate):
                body = comp.assembly["body"]
                holes += [[float(v) for v in body.pose(h)[:3]] for h in comp.holes]
                plates.append([[float(v) for v in body.pose(f"corner_{i}")[:3]] for i in range(4)])
        if not holes:
            raise ValueError(f"{self.name}: the scene has no fixture plate - nothing to fit the camera to")
        return {"detection": {"cmd": "cam_fit", "holes": holes, "plates": plates, **({"limits": limits} if limits else {})}}

    # ── Operator action (workspace.components.operator_actions) ────────

    def operator_fit(self) -> str:
        """The "Fit camera" button: registers this scene's "cam_fit"
        detection and runs it from the lens anchor - one line: PASS with
        where the camera is, or FAIL (the detection's image shows the
        gates). The "Detect" button's detection is unchanged."""
        if self.vision.simulation:
            return "simulation - no photo, nothing fitted"
        self.vision.add_detection("cam_fit", **self.cam_fit_preset())
        r = self.detect("cam_fit", camera_in_world=self.lens_pose())
        if r is None:
            return "FAIL - the vision server did not answer (its card says why)"
        if not r:
            return "FAIL - the cam_fit detection's image shows which gate"
        g = {x["gate"]: x["value"] for x in r[0]["gates"]}
        return (f"PASS - tvec {[round(v, 2) for v in r[0]['tvec']]} mm, rvec {[round(v, 2) for v in r[0]['rvec']]} deg; "
                f"{g.get('scene')} from the scene, {g.get('accuracy')}")

    def operator_detect(self):
        """No-arg ``detect`` for the Operator Actions UI — runs the
        default detection (the last one registered, or "default"). In
        sim this returns the canned ``sim_return``; against a real vision
        server the detection result, or None when it failed. A camera with
        no detection registered says so and leaves the server alone (a
        run on a missing detection would put the server down). Inherited
        by every inspection component (module, horizontal, …)."""
        if not self.vision.simulation and self._default_detection not in self.vision.detections:
            return (f"no detection registered on {self.name} - the project adds one with "
                    f"add_detection(name, ...); Detect runs the last one added")
        return self.detect(self._default_detection)

    def operator_actions(self) -> list[dict]:
        record = [{"label": "Record", "method": "operator_record", "group": "Record",
                   "hint": "keep the live video as a file, until Stop recording"},
                  {"label": "Stop recording", "method": "operator_record_stop", "group": "Record"}
                  ] if self.vision.acquisition == "continuous" else []
        return record + [{"label": "Detect", "method": "operator_detect", "icon": "eye", "group": "Inspect"},
                {"label": "Fit camera", "method": "operator_fit", "icon": "eye", "group": "Inspect",
                 "hint": "find where the camera really is from one photo of the fixture plates, and prove it"}]

    def close(self):
        self.vision.close()
