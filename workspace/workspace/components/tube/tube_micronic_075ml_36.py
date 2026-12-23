from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.tube.tube import Tube

@register("tube_micronic_075ml_36")
class TubeMicronic075ml36(Tube):
    """Micronic (Matrix) 0.75 mL tube at its real 36 mm length (the
    tube_micronic_075ml model is 44 mm), same 7.75 mm diameter. Mesh:
    static/CAD/tube_micronic_075ml_36.glb, tube_micronic_075ml's mesh scaled
    to 36 mm in z."""
    DEFAULTS = dict(
        anchors={
            "body": {"center":[0, 0, 0, 0, 0, 0], "top": [0, 0, 34, 0, 0, 0], "place":[0, 0, 0, 0, 0, 0], "cap_seat":[0, 0, 0, 0, 0, 0]},
        },
        collision_box = 
            {"body":[
                {"pose":[0,0,18,0,0,0], "scale":[8,8,36]}#[xyzabc] , [lx,ly,lz]
        ]}
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Tube.DEFAULTS) # default
        merge(prm, self.DEFAULTS) # self
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs

        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))
        
        # init
        super().__init__(name=name, workspace=workspace, **prm)