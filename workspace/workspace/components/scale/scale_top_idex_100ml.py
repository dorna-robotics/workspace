from copy import deepcopy
from mergedeep import merge
from dorna2 import Solid
from workspace.components.factory import register


@register("scale_top_idex_100ml")
class ScaleTopIdex100ml:
    """Scale pan top for the IDEX 100 mL bottle, 82.9 mm across, 36 mm tall: one pocket (dia 51.7) whose floor at z 11 the bottle stands on (place), like the library's scale_top_amber_40ml.

    Measured off scale_top_idex_100ml.glb (mm, origin at the base, centered in XY): 82.9 x 82.9 x 36.0.
    """
    KIND = "other"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "place": [0.0, 0.0, 11.0, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 36.0, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [0.0, 0.0, 18.0, 0.0, 0.0, 0.0], "scale": [82.88, 82.94, 36.0], "padding_enabled": True}
        ]},
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        self.name = name
        self.workspace = workspace
        self.type = prm["type"]
        self.assembly = {
            k: Solid(type=self.type, anchors=prm["anchors"][k], component=self.name,
                     **({"collision_box": cb[k]} if (cb := prm.get("collision_box")) and k in cb else {}))
            for k in prm["anchors"]
        }
