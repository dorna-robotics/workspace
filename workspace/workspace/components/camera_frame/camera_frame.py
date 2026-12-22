from copy import deepcopy
from mergedeep import merge
from dorna2 import Solid

from workspace.components.factory import register


class CameraFrame:
    """Overhead camera frame — part of the Core chassis (static fixture).

    A gantry of 30 mm extrusion over the bench's centre line: two posts
    at the table's two ends, a top bar between them with the blue RGB LED
    strip on its -y face and the camera on a mount under the middle of
    the bar, looking down. Each post stands on a foot whose inner end
    bolts into the fixture plates' outermost hole row (two M5 holes 25 mm
    apart, across the bar); the outer end steps down one plate thickness
    (7 mm) past the plate edge onto the table, with the post on it.

    Frame (mm), measured off the STEP models: origin at the bench centre
    line midway between the feet, z = 0 at the table (the outer foot's
    bottom; the knuckle over the holes sits Z_KNUCKLE higher, on the
    plate), +x along the bar (the -x end carries the wiring box), LED
    strip on the -y side.

        hole_0..3   the feet's plate holes: back foot (-x) +y / -y,
                    front foot (+x) +y / -y
        camera      the camera lens, looking down (-z); later integration
        top         top of the bar
    """
    HALF_HOLES = 487.5      # foot plate holes, +/- along x
    HALF_POSTS = 595.75     # post centres, +/- along x
    HALF_BAR = 610.0        # top bar ends
    FOOT = (481.0, 610.0, 40.0)   # foot from x (abs) .. x, width
    Z_KNUCKLE = 7.0         # knuckle bottom over the holes = plate top (plate 7 mm thick)
    Z_POST = 12.0           # post bottom (foot top)
    Z_BAR = 926.0           # top bar bottom = post top
    Z_TOP = 956.5           # top bar top
    Z_LENS = 898.0

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        h, p, b = self.HALF_HOLES, self.HALF_POSTS, self.HALF_BAR
        f0, f1, fw = self.FOOT
        zp, zb, zt, zk = self.Z_POST, self.Z_BAR, self.Z_TOP, self.Z_KNUCKLE
        defaults = dict(
            anchors={"body": {
                "center": [0, 0, 0, 0, 0, 0], "place": [0, 0, 0, 0, 0, 0], "top": [0, 0, zt, 0, 0, 0],
                "hole_0": [-h, 12.5, zk, 0, 0, 0], "hole_1": [-h, -12.5, zk, 0, 0, 0],
                "hole_2": [h, 12.5, zk, 0, 0, 0], "hole_3": [h, -12.5, zk, 0, 0, 0],
                "camera": [0, 0, self.Z_LENS, 0, 0, 0]}},
            collision_box={"body": [
                {"pose": [-p, 0, (zp + zb) / 2, 0, 0, 0], "scale": [30, 30, zb - zp], "padding_enabled": True},     # back post
                {"pose": [p, 0, (zp + zb) / 2, 0, 0, 0], "scale": [30, 30, zb - zp], "padding_enabled": True},      # front post
                {"pose": [0, 0, (zb + zt) / 2, 0, 0, 0], "scale": [2 * b, 30, zt - zb], "padding_enabled": True},   # top bar + LED
                {"pose": [0, 2.5, (self.Z_LENS - 5 + zb) / 2, 0, 0, 0], "scale": [40, 56, zb - self.Z_LENS + 5], "padding_enabled": True},  # camera
                {"pose": [-(f0 + f1) / 2, 0, (zk + zp) / 2, 0, 0, 0], "scale": [f1 - f0, fw, zp - zk], "padding_enabled": True},  # back foot (from the plate top up; below it is the plate / table)
                {"pose": [(f0 + f1) / 2, 0, (zk + zp) / 2, 0, 0, 0], "scale": [f1 - f0, fw, zp - zk], "padding_enabled": True},   # front foot
            ]},
        )
        prm = deepcopy(defaults)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        self.name = name
        self.workspace = workspace
        self.type = prm["type"]
        self.assembly = {
            k: Solid(
                type=self.type,
                anchors=prm["anchors"][k],
                component=self.name,
                **({"collision_box": cb[k]} if (cb := prm.get("collision_box")) and k in cb else {}),
            )
            for k in prm["anchors"]
        }


@register("camera_frame_4ft")
class CameraFrame4ft(CameraFrame):
    """4 ft frame, for Core 500 (48 x 30 table): feet in plate columns
    1 and 20 of the 1000 mm bench (the CAD's adapter holes sit 0.7 mm
    further out, within the slot)."""


@register("camera_frame_6ft")
class CameraFrame6ft(CameraFrame):
    """6 ft frame, for Core 1000 (72 x 30 table): feet in plate columns
    1 and 20 of the 1500 mm bench."""
    HALF_HOLES = 737.5
    HALF_POSTS = 900.5
    HALF_BAR = 914.0
    FOOT = (732.0, 914.5, 36.0)
