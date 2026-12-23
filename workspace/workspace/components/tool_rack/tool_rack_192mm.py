from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.tool_rack.tool_rack import ToolRack



@register("tool_rack_192mm")
class ToolRack192mm(ToolRack):
    DEFAULTS = dict(
        anchors = {"body": {"center": [0,0,0,0,0,0], "place": [0, 46, 201, 127.27922061357856, -127.27922061357854, 0],
            "hole_0":[25, 25, 0, 0, 0, 0], "hole_1": [-25, 25, 0, 0, 0, 0], "hole_2": [-25, -25, 0, 0, 0, 0], "hole_3": [25, -25, 0, 0, 0, 0],
            "clb_0": [0, 15, 202, 0, 0, 0]}}, 
        collision_box = 
            {"body":[
                # 20 mm margin behind the rack (-y), none on its tool side (+y, where the
                # arm comes from): a margin there put the arm's unfolded pose in the box
                {"pose":[0, 3.75, (158+48+600)/2, 0.0, 0.0, 0.0], "scale":[65, 92.5+20, 158+48+600], "padding_enabled": True},#[xyzabc] , [lx,ly,lz]
        ]}
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(ToolRack.DEFAULTS) # default
        merge(prm, self.DEFAULTS) # self
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs

        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))

        # init
        super().__init__(name=name, workspace=workspace, **prm)