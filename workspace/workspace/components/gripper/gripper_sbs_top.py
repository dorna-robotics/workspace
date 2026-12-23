from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.gripper.gripper import Gripper

@register("gripper_sbs_top")
class gripperSBSTop(Gripper):
    """SBS microplate gripper, top grip: MHF2-12D1 air gripper on the robot
    mounting plate, two vertical jaws pointing down (+z) that close on the
    plate from above, along y.

    Measured off gripper_sbs_top.glb (mm, origin at the mounting plate
    bottom = tool changer face, centered in XY): 64 x 114 x 88.5.
        mounting plate  z 0..9 (9 mm robot mounting plate; gripper_sbs_width has 6.5)
        adapter         z 9..16.8, gripper above it
        jaws    y +/-(50.5..57), x +/-32, z 39.5..88.5 (jaw tips)
        pads    z 83..88 (tcp at their middle, z 85.5)
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp":[0, 0, 85.5+2.5, 0, 0, 0], "tip": [0, 0, 88.5+2.5, 0, 0, 0]}},
        collision_box = 
            {"body":[
                {"pose":[0, 0, (88.5+2.5)/2, 0.0, 0.0, 0.0], "scale":[64, 114, 88.5+2.5]},#[xyzabc] , [lx,ly,lz]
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
