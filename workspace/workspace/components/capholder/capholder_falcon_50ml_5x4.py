from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.rack.rack import Rack


@register("capholder_falcon_50ml_5x4")
class CapholderFalcon50ml5x4(Rack):
    """Cap holder for Falcon 50 mL screw caps, 5 rows x 4 cols on a 50 mm
    grid: a 3 mm plate with 20 pegs (dia 29.4, 6 mm tall with a lead-in).
    A cap sits open side down over its peg and rests on the plate, so a
    slot is at the plate surface, z 3. Six dia 5.05 mounting holes on the
    50 mm grid at (+/-50, -50 / 0 / +50) — each halfway between two caps.

    Measured off capholder_falcon_50ml_5x4.glb (mm, origin at the base,
    centered in XY): 200.0 x 250.0 x 9.0. Rows A..E along y, cols 1..4
    along x: A1 at (-75, -100).
    """
    DEFAULTS = dict(
        anchors = {"body": {"center": [0, 0, 0, 0, 0, 0], "place": [0, 0, 3, 0, 0, 0], "top": [0, 0, 9, 0, 0, 0],
        "hole_0":[50, 50, 0, 0, 0, 0], "hole_1": [-50, 50, 0, 0, 0, 0], "hole_2": [-50, -50, 0, 0, 0, 0], "hole_3": [50, -50, 0, 0, 0, 0],
        "hole_4":[50, 0, 0, 0, 0, 0], "hole_5": [-50, 0, 0, 0, 0, 0]}},
        collision_box =
            {"body":[
                {"pose":[0.0, 0.0, 9/2, 0.0, 0.0, 0.0], "scale":[200.0, 250.0, 9], "padding_enabled": True}#[xyzabc] , [lx,ly,lz]
        ]},
        offset=[-50*(4-1)/2, -50*(5-1)/2, 3],
        pitch=[50, 50, 0],
        rvec_safe=[0, 0, 45],
        rows=[chr(c) for c in range(ord("A"), ord("E") + 1)],
        cols= [i for i in range(1, 4+1)],
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Rack.DEFAULTS) # default
        merge(prm, self.DEFAULTS) # self
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs

        # update type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        super().__init__(
            name=name,
            workspace=workspace,
            **prm
        )
