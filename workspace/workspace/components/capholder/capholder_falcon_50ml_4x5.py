from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.rack.rack import Rack


@register("capholder_falcon_50ml_4x5")
class CapholderFalcon50ml4x5(Rack):
    """Cap holder for the Falcon 50 mL screw caps, 4x5 on the Falcon rack's footprint (215 x 165 mm): a 3 mm plate with 20 tapered pegs (dia 28 at the base, 6 mm tall) on the rack's 40 mm grid, so each tube's cap has the matching position. A cap sits open side down over its peg and rests on the plate: a slot is at the plate surface, z 3. It sits on the Falcon rack's adapter (adapter_plate_falcon_50ml_4x5).

    Measured off capholder_falcon_50ml_4x5.glb (mm, origin at the base, centered in XY): 215.0 x 165.0 x 9.0.
    """
    KIND = "capholder"

    DEFAULTS = dict(
        anchors={"body": {
            "center": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "place": [0.0, 0.0, 3.0, 0.0, 0.0, 0.0],
            "top": [0.0, 0.0, 9.0, 0.0, 0.0, 0.0]
        }},
        collision_box={"body": [
            {"pose": [0.0, 0.0, 4.5, 0.0, 0.0, 0.0], "scale": [215.0, 165.0, 9.0], "padding_enabled": True}
        ]},
        offset=[-80.0, -60.0, 3.0],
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
