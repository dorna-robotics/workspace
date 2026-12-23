from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.rack.rack import Rack

@register("rack_micronic_96_2_short")
class RackMicronic962Short(Rack):
    """rack_micronic_96_2 with a 21 mm frame (from 30 mm), same SBS footprint
    and 9 mm well grid, the tubes seated 2 mm above its bottom face: with the
    real 36 mm tubes (tube_micronic_075ml_36) the rack and tubes stand 38 mm
    tall overall. Mesh:
    static/CAD/rack_micronic_96_2_short.glb, the full rack's mesh scaled to
    21 mm in z."""
    DEFAULTS = dict(
        anchors={"body": {"center":[0, 0, 0, 0, 0, 0], "place": [0, 0, 3, 0, 0, 0], "top": [0, 0, 10, 0, 0, 0]}},
        collision_box = 
            {"body":[
                {"pose":[0, 0, 10.5, 0, 0, 0], "scale":[129,87,21], "padding_enabled": True}#[xyzabc] , [lx,ly,lz]
        ]},
        offset=[-9*(12-1)/2, -9*(8-1)/2, 2],
        pitch=[9, 9, 0],
        rvec_safe=[0, 0, 0],
        rows=[chr(c) for c in range(ord("A"), ord("H") + 1)],
        cols= [i for i in range(1, 12+1)],
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Rack.DEFAULTS) # default
        merge(prm, self.DEFAULTS) # self
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs
        
        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        
        # init
        super().__init__(name=name, workspace=workspace, **prm)
