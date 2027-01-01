from copy import deepcopy
from mergedeep import merge
from workspace.recipes.recipe import Recipe


"""
ONE inspector for fixed AND robot-mounted cameras. Fixed vs mobile is a
SCENE property — where the camera solid sits in the kinematic tree —
not a class split. Every capture/detect states the lens's world pose at
imaging time (``camera_in_world``): the workspace is the single
kinematic authority, and the vision server never models the robot.

Contract (vision-guide §5):
  * capture at REST — ``present()`` ends checkpointed; mobile detection
    while moving is not supported.
  * the component's ``lens`` anchor is calibrated — every world result
    inherits its accuracy. A component without a ``lens`` anchor (the
    core camera, until its mount is calibrated) passes no pose and the
    server falls back to its configured ``base_in_world``.

detection_preset shape: a dict configuring a single Detection on the vision server.
Example:
    detection_preset = {
        "roi":       {"corners": [], "inv": False, "crop": False},
        "detection": {"cmd": "kp", "path": "model/microplate_keypoint.pkl", "conf": 0.5, "cls": {}},
        "sort":      {"cmd": "shuffle", "max_det": 100},
        "display":   {"label": 0, "save_img": False, "save_img_roi": False},
    }

Full reference — camera wiring, intrinsics, save_img paths, USB
fallback, ROI boxes: docs/vision-guide.md.

The recipe registers this preset under a single name (default "default") on the
vision server during construction; ``detect()`` runs it via RPC. Robot motions
(``present()``, ``rotate()``) always run — only the detection call short-circuits
in simulation, so workflow timing stays the same with or without hardware.
"""


class Inspector(Recipe):
    DEFAULTS = dict(
        base_distance=200,
        # ref joints
        target_anchor="place",
    )

    def __init__(self, workspace, core, component=None, detection_preset=None,
                 detection_name="default", **kwargs):
        # prm
        prm = deepcopy(Recipe.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, kwargs)

        # The camera is a component, always: a station's, or a camera
        # bolted to the arm (an inspection_*_robot written in the scene).
        # The core is a robot, not a camera.
        if component is None:
            raise ValueError(f"inspector {detection_name!r}: no component — name the camera "
                             f"component (a station, or a robot-mounted inspection_*_robot)")
        camera = component
        # A camera attached under a robot link is no station: the recipe
        # gets no component — no reference IK, present() refused. The
        # scene's attach decides (Workspace.rides_robot), nothing else.
        station = None if workspace.rides_robot(camera) else camera
        super().__init__(
            workspace=workspace,
            core=core,
            component=station,
            **prm,
        )
        # Behind the gate (recipes/gated.py), as every device a recipe
        # drives: a capture or a detection is WORK — the robot's held
        # motion runs first, so the picture is of the world the model
        # already describes (a decap's held lift, the cap still over the
        # tube, would otherwise be in the frame).
        self._vision_owner = self.gated(camera)

        # Cache the name we registered the detection under so detect() can
        # find it. Each Inspector instance owns one named detection.
        self.detection_name = detection_name
        if detection_preset:
            self._vision_owner.add_detection(self.detection_name, **detection_preset)

    def _camera_in_world(self):
        """The lens's world pose at THIS moment — the per-capture frame.
        None when the owning component has no calibrated ``lens`` anchor
        yet (the server then uses its configured base_in_world)."""
        try:
            return self._vision_owner.lens_pose()
        except Exception:
            return None

    def present(self, approach=True, padding=50, soft_approach=False, load_anchor="center", **kwargs):
        """Position the held item in front of the inspector's camera.

        Robot motion runs whether or not we're in simulation — only
        ``detect()`` returns canned values when the component is offline.
        Requires a station component (raises on the core-camera form —
        the robot-mounted camera moves with the arm instead).
        """
        if self.component is None:
            raise ValueError("present() needs a station component — the "
                             "robot-mounted camera moves with the arm instead")
        return self.place(
            anchor="place",
            solid_name="body",
            approach=approach,
            exit=False,
            attachment=False,
            trigger_io=False,
            padding=padding,
            gap=2,
            soft_approach=soft_approach,
            load_anchor=load_anchor,
            gravity_offset=0,
            **kwargs,
        )

    def capture(self, data=None) -> dict:
        """Capture a fresh atomic snapshot for this inspector's detection
        and cache it server-side, stamped with the lens's current world
        pose. Pair with ``detect(use_last=True)`` for one-frame/many-
        detections flows; ``detect()`` already captures by default.
        """
        return self._vision_owner.capture(
            self.detection_name, data=data,
            camera_in_world=self._camera_in_world())

    def frame(self, quality=100):
        """One frame from this inspector's camera as JPEG bytes — no
        detection runs. For a vlm verdict over several poses: move, take
        a frame, move, take a frame, then ``detect(data=[f1, f2, ...])``
        judges them as the views of one part in ONE request. ``None`` in
        simulation."""
        return self._vision_owner.frame(quality=quality)

    def get_img(self, kind="img", quality=85, max_side=None, meta=False):
        """This inspector's last image as JPEG bytes — ``"img"`` the frame
        as the server drew it (boxes and labels when the preset's
        ``display.label`` is on), ``"img_roi"`` the crop the model saw.
        ``None`` in simulation or on failure: a project that keeps its
        captures with the project (``<project>/captures/``) writes what
        it gets and never fails a run over a missing picture. ``"color_img"``
        is the camera's frame as captured, nothing drawn. ``meta=True``
        returns ``(bytes, meta)``: ``meta["source_shape"]`` is the full
        frame's [h, w], so a ``max_side``-downscaled picture still maps to
        frame pixels."""
        return self._vision_owner.get_img(self.detection_name, kind=kind, quality=quality,
                                          max_side=max_side, meta=meta)

    def detect(self, sim_return=True, **kwargs):
        """Run the inspector's detection. By default, captures a fresh
        frame first (stamped with the lens's current world pose) and
        runs on it. Returns the result list; a read that failed raises
        ``DeviceDown`` (the vision server's card is then down —
        vision-guide §6). Returns ``sim_return`` (default True) in simulation —
        device-guide §17. ``use_last=True`` skips capture; ``data=...``
        bypasses the live camera for replay/testing; ``data=[f1, f2, ...]``
        (vlm) judges those frames as the views of one part, as given.
        """
        kwargs.setdefault("camera_in_world", self._camera_in_world())
        return self._vision_owner.detect(self.detection_name, sim_return=sim_return, **kwargs)

    def rotate(self, rotation=90, **kwargs):
        """Rotate j5 — used to flip the camera angle."""
        return super().rotate(rotation=rotation, joint="j5", **kwargs)
