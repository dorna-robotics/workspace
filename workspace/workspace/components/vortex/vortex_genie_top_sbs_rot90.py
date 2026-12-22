from copy import deepcopy
from mergedeep import merge
from dorna2 import Solid

from workspace.components.factory import register


# Vortex-Genie SBS plate top, rotated 90 deg — the ROTATING part of the vortexer:
# the plastic cap, the "SBS Plate Adapter - Vortexer 90" bolted to it, turned
# 90 deg about the cup axis (its M3 pattern is swapped to 49.5 x 33 so it
# still bolts to the same cap)
# (4 x M3x12 + nylon locknuts). It attaches at vortex_genie_2's "place" anchor.
# Measured off vortex_genie_top_sbs_rot90.glb (mm, origin at the cap's bottom
# face, centred on the cup axis): 100 x 142 x 34.5.
#   cap        d82, z 0..16; adapter spigot d78.2 sits in its d78.8 recess
#   adapter    100 x 142 outline, z 12..34.5; SBS plate pocket (128.06 x 85.78)
#              open at the z = 34.5 rim, floor at z = 20.5, centred on (0, 0),
#              long side along y (place / top carry yaw 90)
#   anchors:  [x, y, z, a, b, c]  (position + orientation, relative to center)
#   collision_box: {"pose": [x, y, z, a, b, c], "scale": [lx, ly, lz]}
@register("vortex_genie_top_sbs_rot90")
class VortexGenieTopSbsRot90:
    DEFAULTS = dict(
        anchors={"body": {
            "center": [0, 0, 0, 0, 0, 0],
            "place":  [0, 0, 20.5, 0, 0, 90],   # pocket floor — the SBS plate sits here
            "top":    [0, 0, 34.5, 0, 0, 90],   # adapter rim
        }},
        collision_box =
            {"body":[
                {"pose":[0.0, 0.0, 34.5/2, 0.0, 0.0, 0.0], "scale":[100.0, 142.0, 34.5], "padding_enabled": True}#[xyzabc] , [lx,ly,lz]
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

        # slot — the SBS plate sits in the pocket
        self.slot = {"body": ["place"]}
