from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.cap.cap import Cap


@register("cap_falcon_50ml")
class CapFalcon50ml(Cap):
    """Falcon 50 mL screw cap, 34 mm across, 13.5 mm tall: a 4.6 mm top over a skirt 8.9 mm deep inside (r 15.4). Screw estimated from bna's amber cap scaled to this one - set the real thread when known.

    Measured off cap_falcon_50ml.glb (mm, origin at the base, centered in XY): 34.0 x 34.0 x 13.5.
    """
    KIND = "cap"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 13.5, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [0.0, 0.0, 6.75, 0.0, 0.0, 0.0], "scale": [33.95, 33.98, 13.5], "padding_enabled": True}
        ]},
        cap_type='screw',
        twist=886.0,
        pitch=4.35,
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Cap.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
