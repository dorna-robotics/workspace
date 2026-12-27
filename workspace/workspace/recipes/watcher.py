# workspace/recipes/watcher.py
from __future__ import annotations

import math

import numpy as np

from workspace.recipes.recipe import Recipe


class WatcherCamera(Recipe):
    """The eye of a Watcher (workspace.bt.watcher): one detection on a
    continuous camera, run on one photo after the other while the robot
    works.

        hand_watcher:
          class: workspace.recipes.watcher.WatcherCamera
          kwargs: {component: inspection_oak_w_1, detection_preset: {config: vision/hand.yaml}, confirm: 2, margin: 100}

    ``detection_preset``  a detection, as an Inspector's (vision-guide §5)
    ``detection_name``    its name on the vision server: one per watcher of
                          a camera
    ``confirm``           photos in a row that must show it
    ``margin``            mm the watched area reaches past the fixture
                          plates: a raised hand is seen beside the place
                          it is over

    THE AREA is the preset's ``roi`` when it has ``corners`` — written in
    its config file, or drawn there in the pendant's Watcher section; else
    the fixture plates, where the camera sees them (:meth:`find_area`).

    It reads the photos the vision server already has in memory
    (vision-guide §2 "Trigger or continuous"): the camera is not asked,
    no other detection waits, and it never touches the robot."""

    SCALE = 0.25            # of the camera's size: what the model looks at

    def __init__(self, workspace, core, component=None, detection_preset=None, detection_name="watcher", confirm=2, margin=100, **kwargs):
        super().__init__(workspace=workspace, core=core, **kwargs)
        if component is None or not detection_preset:
            raise ValueError("WatcherCamera needs a camera (component) and a detection_preset")
        if int(confirm) < 1:
            raise ValueError(f"confirm is {confirm!r}: at least 1 photo")
        self.camera = component             # not gated: looking is not work, the robot is not settled for it
        self.confirm, self.margin = int(confirm), float(margin)
        self.simulation = component.vision.simulation
        if not self.simulation and not component.continuous:
            raise ValueError(f"{component.name}: a watcher needs a continuous camera — camera_cfg: "
                             "acquisition: \"continuous\", stream: {fps: 10}")
        self.detection_name = detection_name
        self.preset = dict(detection_preset)
        self.own = component.vision.add_watch(self.detection_name, self.preset)    # the roi of its settings, or None
        self.area = {"corners": []}         # the roi each photo is looked at through
        self.size = None                    # the camera's picture (w, h), from the first photo

    def find_area(self) -> str:
        """Find where to look -> ``own`` (the settings' area), ``plates``
        (the fixture plates, from one photo of the bench as it stands), or
        ``whole`` (the camera fit did not find them: the whole picture)."""
        if self.own:
            self.area = self.own
            return "own"
        name = self.detection_name + "_fit"
        self.camera.vision.add_watch(name, self.camera.cam_fit_preset())
        found = self.camera.detect(name, camera_in_world=self.camera.lens_pose())
        if not found:
            self.area = {"corners": []}
            return "whole"
        plates = self.camera.cam_fit_preset()["detection"]["plates"]
        optics = self.camera.vision.about()
        self.area = {"corners": plate_areas(plates, self.margin, found[0]["tvec"], found[0]["rvec"], optics["K"], found[0]["center"]),
                     "crop": True}
        return "plates"

    def look(self, after: float, img: bool = False):
        """The newest photo, later than ``after`` -> (what was found, the
        picture with it drawn in — a JPEG, None when nothing was found and
        ``img`` is False —, when it was taken)."""
        found, jpeg, meta = self.camera.vision.watch(self.detection_name, after, scale=self.SCALE,
                                                     roi=self.area, img=img)
        self.size = meta["size"]
        return found, jpeg, meta["t"]


def plate_areas(plates, margin, tvec, rvec, K, middle) -> list:
    """The plates' outlines in the picture, each ``margin`` mm larger on
    every side: [[x, y] * 4, ...] in the camera's pixels, inside the
    picture. ``tvec`` / ``rvec`` the camera in world (mm, rotation vector
    in degrees), ``middle`` the picture's. The lens's distortion is left
    out: it is far smaller than the margin."""
    v = np.radians(np.asarray(rvec, float))
    a = float(np.linalg.norm(v))
    k = v / a if a else v
    X = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    R = np.eye(3) + math.sin(a) * X + (1 - math.cos(a)) * X @ X
    K, size, areas = np.asarray(K, float), 2 * np.asarray(middle, float), []
    for corners in plates:
        P = np.asarray(corners, float)
        side = lambda i, j: (P[i] - P[j]) / np.linalg.norm(P[i] - P[j])
        big = [P[i] + margin * (side(i, (i + 1) % 4) + side(i, i - 1)) for i in range(4)]
        seen = [K @ (R.T @ (p - np.asarray(tvec, float))) for p in big]
        areas.append([[float(round(min(max(q[n] / q[2], 0), size[n] - 1), 1)) for n in (0, 1)] for q in seen])
    return areas
