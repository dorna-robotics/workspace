from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.hotel.hotel import Hotel

POST = 150      # the shelves' rise over the base: 6 mm base plate + the 144 mm post
PITCH = 52      # 50 mm standoffs, 4 mm into the slab below and 3 mm into the one above
HEIGHT = 3 * PITCH + 9   # bottom slab to top of the top slab


@register("hotel_sbs_50h_4lvl_144")
class HotelSBS50h4lvl144(Hotel):
    """4-level SBS hotel, 50 mm standoffs (52 mm shelf pitch), on a 144 mm post.

    hotel_sbs_100h_4lvl_144 with 50 mm standoffs in place of the 100 mm ones
    (Fusion "hotel lifted 50" / "4 Level 50 Hotel") — four 9 mm slabs 52 mm
    apart, each with the plate pocket 4 mm deep (floor at +5, rim at +9 above
    its slab), the bottom slab the first shelf, no roof, plates sliding in and
    out along +y — raised POST mm onto a 24 mm square post on a 65 x 65 x 6 mm
    base plate. Measured off hotel_sbs_50h_4lvl_144.glb (mm, origin at the
    base, centred in XY): 99.8 x 149.8 x 315.0; slabs at z 150 / 202 / 254 /
    306, pocket floors at 155 / 207 / 259 / 311. Pocket floor to the slab
    above: 47 mm (about 32.6 mm over a 14.35 mm SBS plate).

    The base plate mounts like the 144 mm tool rack: four screws at (±25, ±25)
    (hole_0..hole_3, the tool rack's pattern). Every other anchor is the hotel's
    own, POST mm up. Mesh: static/CAD/hotel_sbs_50h_4lvl_144.glb.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0],
                          "top": [0, 0, POST + 9, 0, 0, 90], "place": [0, 0, POST + 5, 0, 0, 90],
                          "clb": [0, 74.9, POST + 4.5, -90, 0, 0],
                          "hole_0": [25, 25, 0, 0, 0, 0], "hole_1": [-25, 25, 0, 0, 0, 0],
                          "hole_2": [-25, -25, 0, 0, 0, 0], "hole_3": [25, -25, 0, 0, 0, 0]}},
        # hotel_sbs_100h_4lvl_144's boxes at the 52 mm pitch — one per shelf
        # slab (the space between levels stays empty), the back strip up to
        # the rear rods, the two side posts (x ±46.4) — plus the post and its
        # base plate; measured off the mesh
        collision_box={"body": [
            *[{"pose": [0, 0, POST + PITCH * i + 4.5, 0.0, 0.0, 0.0], "scale": [100, 150, 9], "padding_enabled": True} for i in range(4)],
            {"pose": [0, -69.5, POST + HEIGHT / 2, 0.0, 0.0, 0.0], "scale": [100, 11, HEIGHT], "padding_enabled": True},
            *[{"pose": [sx * 46.4, -9.85, POST + HEIGHT / 2, 0.0, 0.0, 0.0], "scale": [6, 7, HEIGHT], "padding_enabled": True} for sx in (-1, 1)],
            {"pose": [0, 0, (6 + POST) / 2, 0.0, 0.0, 0.0], "scale": [24, 24, POST - 6], "padding_enabled": True},
            {"pose": [0, 0, 3, 0.0, 0.0, 0.0], "scale": [65, 65, 6], "padding_enabled": True},
        ]},
        pitch=[0, 0, PITCH],
        size=[150, 100, PITCH],
        level=4,
        # four plates: on the bottom slab (the first shelf) and the three above
        first_level=0,
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Hotel.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
