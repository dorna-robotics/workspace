from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.gripper.gripper import Gripper


@register("gripper_tube_large")
class GripperTubeLarge(Gripper):
    DEFAULTS = dict(
        #anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp":[0, 0, 48, 0, 0, -90], "tip": [0, 0, 59.5, 0, 0, -90]}},
        # anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp":[0, 0, 48.5, 0, 0, -90], "tip": [0, 0, 59.5, 0, 0, -90]}},
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp":[0, 0, 49.5+2.5, 0, 0, -90], "tip": [0, 0, 59.5+2.5, 0, 0, -90]}},
        collision_box = 
            {"body":[
                {"pose":[0,0,(60+2.5)/2,0,0,0], "scale":[40,70,60+2.5]},#[xyzabc] , [lx,ly,lz]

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

@register("gripper_falcon_50ml")
class GripperFalcon50ml(GripperTubeLarge):
    """gripper_tube_large with M5x40 finger screws instead of M5x25: the
    fingers stand 15 mm taller, so tcp, tip and the collision box move up 15.
    Same model (it still shows the short fingers)."""
    LONGER = 15.0
    DEFAULTS = deepcopy(GripperTubeLarge.DEFAULTS)
    DEFAULTS["anchors"]["body"]["tcp"][2] += LONGER
    DEFAULTS["anchors"]["body"]["tip"][2] += LONGER
    _h = 60 + 2.5 + LONGER
    DEFAULTS["collision_box"] = {"body": [{"pose": [0, 0, _h / 2, 0, 0, 0], "scale": [40, 70, _h]}]}

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        super().__init__(name, cfg, workspace, **kwargs)
        self.assembly["body"].type = "gripper_tube_large"
