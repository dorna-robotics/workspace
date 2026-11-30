from copy import deepcopy
from mergedeep import merge
from dorna2 import Solid

from workspace.components.factory import register


# Calibration block — the probing target the calibration runner's probes
# touch (gui/calibration/run.py, components/probe_calibration.py). Mesh:
# static/CAD/calibration_block.glb. 50 x 25 x 12 mm; mm, Z up; z = 0 on the
# station it is mounted on.
#
#   two Ø20 pockets at x = ±12.5, floors 6 mm up, a shoulder screw in each
#   the Ø4 middle hole at the centre
#
# Mounted two ways, by what is being calibrated:
#   precise (tool racks, hotels): on its small middle hole — `center` on the
#       station's clb anchor; the probe works both pockets and the hole.
#   simple (every other station): on one big pocket, that pocket's screw in
#       the station's hole — `mount_pocket` on the clb anchor; that pocket is
#       the one probed.
# The pocket floors are ProbeCalibration.POCKET_OFFSETS (place1 / place2 /
# place3), relative to the middle hole.
#   anchors:  [x, y, z, a, b, c]  (position + orientation, relative to center)
#   collision_box: {"pose": [x, y, z, a, b, c], "scale": [lx, ly, lz]}
@register("calibration_block")
class CalibrationBlock:
    DEFAULTS = dict(
        anchors={"body": {
            "center":       [0, 0, 0, 0, 0, 0],       # the middle hole's bottom — the precise mount
            "mount_pocket": [12.5, 0, 0, 0, 0, 0],    # a big pocket's screw axis — the simple mount
            "place1":       [12.5, 0, 6, 0, 0, 0],    # big pocket floor (+x)
            "place2":       [-12.5, 0, 6, 0, 0, 0],   # big pocket floor (-x)
            "place3":       [0, 0, 6, 0, 0, 0],       # the middle hole, at the pocket floors' height
            "top":          [0, 0, 12, 0, 0, 0],      # top face
        }},
        collision_box=
            {"body": [
                {"pose": [0.0, 0.0, 12.0 / 2, 0.0, 0.0, 0.0], "scale": [50.0, 25.0, 12.0], "padding_enabled": True},
        ]},
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(self.DEFAULTS)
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
