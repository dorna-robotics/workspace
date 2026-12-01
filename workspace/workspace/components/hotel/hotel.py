from copy import deepcopy
from mergedeep import merge
from dorna2 import Solid
from dorna2 import Pose

class Hotel:
    DEFAULTS = dict(
        anchors={"body":{"center":[0, 0, 0, 0, 0, 0], "top": [0, 0, 0, 0, 0, 0], "place": [0, 0, 0, 0, 0, 0], "clb": [0, 75, 4, -90, 0, 0]}},
        pitch = [0, 0, 52],
        size  = [150, 100, 52],
        level=3,
        # Pitches between the base anchors (center/top/place/clb) and level 0:
        # shelf i sits (i + first_level) pitches up. 1 = the first shelf is one
        # pitch above the base (the base holds no plate); 0 = the base IS the
        # first shelf (hotel_sbs_100h_4lvl).
        first_level=1,
    )

    def __init__(self, name: str, workspace, type=None, **kwargs):
        # prm
        prm = deepcopy(self.DEFAULTS) # default
        merge(prm, kwargs) # self

        # init
        self.name = name
        self.workspace = workspace
        self.type = type

        # dim
        self.pitch = prm["pitch"]
        self.size = prm["size"]
        # anchors
        p = Pose(anchors=prm["anchors"][next(iter(prm["anchors"]))])
        # levels
        self.level = prm["level"]
        self.first_level = int(prm["first_level"])
        for i in range(self.level):
            k = i + self.first_level            # pitches above the base
            # center
            prm["anchors"][next(iter(prm["anchors"]))][f"center_{i}"] = p.pose("center", offset=[0, 0, k*self.pitch[2], 0, 0, 0])
            # top
            prm["anchors"][next(iter(prm["anchors"]))][f"top_{i}"] = p.pose("top", offset=[0, 0, k*self.pitch[2], 0, 0, 0])
            #place
            prm["anchors"][next(iter(prm["anchors"]))][f"place_{i}"] = p.pose("place", offset=[0, 0, k*self.pitch[2], 0, 0, 0])
            # clb
            prm["anchors"][next(iter(prm["anchors"]))][f"clb_{i}"] = p.pose("clb", offset=[0, -k*self.pitch[2], 0, 0, 0, 0])

        # assembly
        self.assembly = {
            k: Solid(type=self.type, anchors=prm["anchors"][k], component=self.name, **({"collision_box": cb[k]} if (cb := prm.get("collision_box")) and k in cb else {})) for k in prm["anchors"]
        }

        # slot
        self.slot = {
           next(iter(prm["anchors"])): [f"place_{i}" for i in range(self.level)] 
        }