from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.gripper.gripper import Gripper

@register("gripper_sbs_width")
class gripperSBSWidth(Gripper):
    DEFAULTS = dict(
        # jaw: the tcp moved back along x onto the line across the two jaws'
        # heads — the jaws run x 50.7..108.0 (measured off gripper_sbs_width.glb)
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp":[119, 0, 45+2.5, 0, 0, 0], "tip": [119, 0, 56+2.5, 0, 0, 0],
                          "jaw": [108, 0, 45+2.5, 0, 0, 0]}},
        collision_box = 
            {"body":[
                {"pose":[54-10.5, 0, (56+2.5)/2, 0.0, 0.0, 0.0], "scale":[130, 132, 56+2.5]},#[xyzabc] , [lx,ly,lz]
        ]},
        #cfg
        has_tool_changer = False,
        output_enable=[[1, 0, 0], [0, 0, 0.5]],
        output_disable=[[0, 1, 0.5], [1, 1, 0.75], [1, 0, 0.1]],
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Gripper.DEFAULTS) # default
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
