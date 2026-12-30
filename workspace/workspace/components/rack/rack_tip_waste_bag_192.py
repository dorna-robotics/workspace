from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.rack.rack import Rack

POST = 198      # top of the 192 mm post: 6 mm base plate + 192 mm
TOP = 208.05    # top face of the top plate (the tip opening)


@register("rack_tip_waste_bag_192")
class RackTipWasteBag192(Rack):
    """Pipette tip waste: a bag hung under two plates on a 192 mm post.

    A 65 x 65 x 6 mm base plate (the base cam's) carries a 24 mm square
    post, 192 mm tall; on top of it a 5 mm lower plate and a 5 mm top
    plate (86 x 105, out along +y) clamp the rim of a Ø69 bag between them.
    Tips go in through the Ø15 opening in the top plate, centred over the
    bag. Fusion: "waste_tip_holder" (folder waste).

    Measured off rack_tip_waste_bag_192.glb (mm, origin at the base
    bottom, centred on the post):

        body     97.0 x 131.0, x -48.5..48.5, y -32.5..98.5, z 0..208.05
        base     65 x 65 x 6, z 0..6
        post     24 x 24, z 6..198
        plates   x -43..43, y -12..93, z 198..208.05 (bag rim Ø97 between)
        opening  Ø15 at (0, 50), top face z=208.05
        bag      Ø69 at (0, 50), z 13.3..203

    ``place`` / the A1 slot is the tip opening at the top face (tip drop
    point over the bag); ``top`` the same point. The base plate mounts like
    the hotel and tool rack on the base cam: four screws at (±25, ±25)
    (hole_0..hole_3). Calibration points clb_0 / clb_1 sit on the top face,
    25 mm either side of the opening's centre: (-25, 50) and (25, 50).
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "place": [0, 50, TOP, 0, 0, 0], "top": [0, 50, TOP, 0, 0, 0],
            "hole_0": [25, 25, 0, 0, 0, 0], "hole_1": [-25, 25, 0, 0, 0, 0],
            "hole_2": [-25, -25, 0, 0, 0, 0], "hole_3": [25, -25, 0, 0, 0, 0],
            # calibration points on the top face, 25 mm either side of the opening's centre
            "clb_0": [-25, 50, TOP, 0, 0, 0], "clb_1": [25, 50, TOP, 0, 0, 0]}},
        # base, post, plates (with the bag rim) and the hanging bag
        collision_box =
            {"body":[
                {"pose":[0.0, 0.0, 3.0, 0.0, 0.0, 0.0], "scale":[65, 65, 6], "padding_enabled": True},
                {"pose":[0.0, 0.0, (6 + POST) / 2, 0.0, 0.0, 0.0], "scale":[24, 24, POST - 6], "padding_enabled": True},
                {"pose":[0.0, 43.25, (POST + TOP) / 2, 0.0, 0.0, 0.0], "scale":[97, 110.5, TOP - POST], "padding_enabled": True},
                {"pose":[0.0, 50.0, (13.3 + POST) / 2, 0.0, 0.0, 0.0], "scale":[69, 69, POST - 13.3], "padding_enabled": True},   #[xyzabc] , [lx,ly,lz]
        ]},
        offset=[0, 50, TOP],
        pitch=[0, 0, 0],
        rvec_safe = [0, 0, 0],
        rows=[chr(c) for c in range(ord("A"), ord("A") + 1)],
        cols= [i for i in range(1, 1+1)],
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
