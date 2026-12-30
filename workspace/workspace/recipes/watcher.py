# workspace/recipes/watcher.py
from __future__ import annotations

from workspace.recipes.recipe import Recipe


class WatcherCamera(Recipe):
    """The eye of a Watcher (workspace.bt.watcher): one detection on a
    continuous camera, run on one photo after the other while the robot
    works.

        hand_watcher:
          class: workspace.recipes.watcher.WatcherCamera
          kwargs: {component: inspection_oak_w_1, detection_preset: {config: vision/hand.yaml}, confirm: 2}

    ``detection_preset``  a detection, as an Inspector's (vision-guide §5)
    ``detection_name``    its name on the vision server: one per watcher of
                          a camera
    ``confirm``           photos in a row that must show it

    THE AREA is the preset's ``roi`` when it has ``corners`` — written in
    its config file, or drawn there in the pendant's Watch section; else
    the fixture plates, where the camera sees them (:meth:`find_area`).

    It reads the photos the vision server already has in memory
    (vision-guide §2 "Trigger or continuous"): the camera is not asked,
    no other detection waits, and it never touches the robot."""

    SCALE = 0.25            # of the camera's size: what the model looks at

    def __init__(self, workspace, core, component=None, detection_preset=None, detection_name="watcher", confirm=2, **kwargs):
        super().__init__(workspace=workspace, core=core, **kwargs)
        if component is None or not detection_preset:
            raise ValueError("WatcherCamera needs a camera (component) and a detection_preset")
        if int(confirm) < 1:
            raise ValueError(f"confirm is {confirm!r}: at least 1 photo")
        self.camera = component             # not gated: looking is not work, the robot is not settled for it
        self.confirm = int(confirm)
        self.simulation = component.vision.simulation
        if not self.simulation and not component.continuous:
            raise ValueError(f"{component.name}: a watcher needs a continuous camera — camera_cfg: "
                             "acquisition: \"continuous\", stream: {fps: 10}")
        self.detection_name = detection_name
        self.preset = dict(detection_preset)
        self.own = component.vision.add_watch(self.detection_name, self.preset)    # the roi of its settings, or None
        self.area = {"corners": []}         # the roi each photo is looked at through
        self.size, self.outlines = None, []     # of the last photo: its (w, h), what was looked at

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
        self.area = {"corners": found[0]["outlines"], "crop": True}
        return "plates"

    def look(self, after: float):
        """The newest photo, later than ``after`` -> (what was found, the
        picture with it drawn in — a JPEG, None when nothing was found —,
        when it was taken)."""
        found, jpeg, meta = self.camera.vision.watch(self.detection_name, after, scale=self.SCALE,
                                                     roi=self.area)
        self.size, self.outlines = meta["size"], meta["area"]
        return found, jpeg, meta["t"]

    def view(self, after: float) -> tuple:
        """The newest picture for the live view, later than ``after`` ->
        (a JPEG, when it was taken)."""
        return self.camera.vision.view(after)
