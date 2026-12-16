from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.adapter.adapter import Adapter


@register("adapter_plate_falcon_50ml_4x5")
class AdapterPlateFalcon50ml4x5(Adapter):
    """Adapter for the Falcon 50 mL 4x5 rack: four locating pins on fixture-plate holes 200 x 150 mm apart (hole_0..3 at +/-100, +/-75). Each pin: a dia 3.8 stub 6 mm down into the plate, a dia 5 shoulder to z 3.33 where the rack's feet sit (place), a tip into the foot to z 4 (top). Calibration points on plate holes (multiples of 25 mm from hole_0): the ring inside the pins at (+/-75, +/-50) and two by the centre.

    Measured off adapter_plate_falcon_50ml_4x5.glb (mm, origin at the base, centered in XY): 205.0 x 155.0 x 10.0.
    """
    KIND = "adapter"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "place": [0.0, 0.0, 3.33, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 4.0, 0.0, 0.0, 0.0],
            "hole_0": [100.0, 75.0, 0.0, 0.0, 0.0, 0.0],
            "hole_1": [-100.0, 75.0, 0.0, 0.0, 0.0, 0.0],
            "hole_2": [-100.0, -75.0, 0.0, 0.0, 0.0, 0.0],
            "hole_3": [100.0, -75.0, 0.0, 0.0, 0.0, 0.0],
            "clb_0": [75.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "clb_1": [-75.0, 50.0, 0.0, 0.0, 0.0, 0.0],
            "clb_2": [-75.0, -50.0, 0.0, 0.0, 0.0, 0.0],
            "clb_3": [75.0, -50.0, 0.0, 0.0, 0.0, 0.0],
            "clb_4": [25.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "clb_5": [-25.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [100.0, 75.0, -1.0, 0.0, 0.0, 0.0], "scale": [5.0, 5.0, 10.0], "padding_enabled": True},
            {"pose": [-100.0, 75.0, -1.0, 0.0, 0.0, 0.0], "scale": [5.0, 5.0, 10.0], "padding_enabled": True},
            {"pose": [-100.0, -75.0, -1.0, 0.0, 0.0, 0.0], "scale": [5.0, 5.0, 10.0], "padding_enabled": True},
            {"pose": [100.0, -75.0, -1.0, 0.0, 0.0, 0.0], "scale": [5.0, 5.0, 10.0], "padding_enabled": True}
        ]},
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Adapter.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
