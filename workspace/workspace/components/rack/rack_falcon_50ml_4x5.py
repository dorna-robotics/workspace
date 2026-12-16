from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.rack.rack import Rack


@register("rack_falcon_50ml_4x5")
class RackFalcon50ml4x5(Rack):
    """Rack for Falcon 50 mL tubes, 4x5, 215 x 165 x 78 mm: two plates on standoffs, raised on four 20 mm feet at (+/-100, +/-75) whose 4 mm holes take its adapter's pins. Lower plate z 20-24 with 20 pockets (dia 30 narrowing to 28) on a 40 mm pitch, upper plate z 74-78 with dia 32 guide holes. A tube's cone seats on the lower pocket's edge with its tip at z 5: the slots.

    Measured off rack_falcon_50ml_4x5.glb (mm, origin at the base, centered in XY): 215.0 x 165.0 x 78.0.
    """
    KIND = "rack"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "place": [0.0, 0.0, 5.0, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 78.0, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [0.0, 0.0, 39.0, 0.0, 0.0, 0.0], "scale": [215.0, 165.0, 78.0], "padding_enabled": True}
        ]},
        offset=[-80.0, -60.0, 5.0],
        pitch=[40.0, 40.0, 0],
        rows=['A', 'B', 'C', 'D'],
        cols=[1, 2, 3, 4, 5],
        rvec_safe=[0.0, 0.0, 45.0],
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Rack.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
