from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.tube.tube import Tube


@register("tube_falcon_50ml")
class TubeFalcon50ml(Tube):
    """Falcon 50 mL conical tube, 31.5 mm across at its thread band, 114.4 mm tall: a cone from the tip to r 14.0 at z 15, the body widening to r 14.75 at z 104.4, the thread band (r 15.75) from 104.4 to the lip at 114.4. Screwed on, the cap's inside roof meets the lip, so the cap's base sits at 114.4 - 8.9 = 105.5 (cap_seat, on the tube's collar step at 105.4); place 1 mm under it.

    Measured off tube_falcon_50ml.glb (mm, origin at the base, centered in XY): 31.5 x 31.3 x 114.4.
    """
    KIND = "tube"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 114.4, 0.0, 0.0, 0.0],
            "cap_seat": [0.0, 0.0, 105.5, 0.0, 0.0, 0.0],
            "place": [0.0, 0.0, 104.5, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [0.0, 0.0, 57.2, 0.0, 0.0, 0.0], "scale": [31.5, 31.27, 114.4], "padding_enabled": True}
        ]},
        size=[31.5, 31.27, 114.4],
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Tube.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
