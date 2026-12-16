from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.adapter.adapter import Adapter


@register("adapter_capholder_falcon_50ml_5x4")
class AdapterCapholderFalcon50ml5x4(Adapter):
    """Adapter for the Falcon 50 mL 5x4 cap holder (capholder_falcon_50ml_5x4): the standard two-standoff bar, two McMaster 97493A119 studs (dia 5, 6 mm into the fixture plate, 6 mm up) 100 mm apart, the same model as adapter_capholder_nalgene_2ml_4x6 / adapter_capholder_idex_100ml_4x4 (from adapter autosampler7x8). The studs go through the cap holder's dia 5.05 holes hole_4 / hole_5 at (+/-50, 0) — each halfway between two caps — and the cap holder rests on the fixture plate. Anchors follow the siblings: origin at mid-bar, place at the holes' height, top on the stud tops; calibration points on fixture-plate holes (multiples of the 25 mm pitch from hole_0 / hole_1): the 4 corners of the widest grid rectangle inside the cap holder's 200 x 250 footprint, clear of its 6 holes, and 2 by the centre, clear of the studs.

    Measured off adapter_capholder_falcon_50ml_5x4.glb (mm, origin at the base, centered in XY): 105.0 x 5.0 x 12.0.
    """
    KIND = "adapter"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "place": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 6.0, 0.0, 0.0, 0.0],
            "hole_0": [50.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "hole_1": [-50.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "clb_0": [75.0, 100.0, 0.0, 0.0, 0.0, 0.0],
            "clb_1": [-75.0, 100.0, 0.0, 0.0, 0.0, 0.0],
            "clb_2": [-75.0, -100.0, 0.0, 0.0, 0.0, 0.0],
            "clb_3": [75.0, -100.0, 0.0, 0.0, 0.0, 0.0],
            "clb_4": [25.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "clb_5": [-25.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0], "scale": [105.0, 5.0, 12.0], "padding_enabled": True}
        ]},
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Adapter.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
