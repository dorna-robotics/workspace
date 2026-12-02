from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.hotel.hotel import Hotel

POST = 150      # the shelves' rise over hotel_sbs_100h_4lvl: 6 mm base plate + the 144 mm post


@register("hotel_sbs_100h_4lvl_144")
class HotelSBS100h4lvl144(Hotel):
    """4-level SBS hotel, 100 mm shelves, on a 144 mm post.

    hotel_sbs_100h_4lvl exactly — four 9 mm slabs 102 mm apart, each with the
    plate pocket 4 mm deep (floor at +5, rim at +9 above its slab), the bottom
    slab the first shelf, no roof, plates sliding in and out along +y — raised
    POST mm onto a 21 mm square post on a 65 x 65 x 6 mm base plate. Measured off
    hotel_sbs_100h_4lvl_144.glb (mm, origin at the base, centred in XY):
    99.8 x 149.8 x 465.0; pocket floors at z 155 / 257 / 359 / 461.

    The base plate mounts like the 144 mm tool rack: four screws at (±25, ±25)
    (hole_0..hole_3, the tool rack's pattern). Every other anchor is the hotel's
    own, POST mm up.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0],
                          "top": [0, 0, POST + 9, 0, 0, 90], "place": [0, 0, POST + 5, 0, 0, 90],
                          "clb": [0, 74.9, POST + 4.5, -90, 0, 0],
                          "hole_0": [25, 25, 0, 0, 0, 0], "hole_1": [-25, 25, 0, 0, 0, 0],
                          "hole_2": [-25, -25, 0, 0, 0, 0], "hole_3": [25, -25, 0, 0, 0, 0]}},
        collision_box={"body": [
            {"pose": [0, 0, POST + 315 / 2, 0.0, 0.0, 0.0], "scale": [100, 150, 315], "padding_enabled": True},   # the shelves
            {"pose": [0, 0, POST / 2, 0.0, 0.0, 0.0], "scale": [22, 22, POST], "padding_enabled": True},          # the post
            {"pose": [0, 0, 3, 0.0, 0.0, 0.0], "scale": [65, 65, 6], "padding_enabled": True},                    # the base plate
        ]},
        pitch=[0, 0, 102],
        size=[150, 100, 102],
        level=4,
        # the Hotel recipe lifts a plate just clear of THIS shelf's rim
        # (top_<level>) before sliding it out — see recipes/hotel.py
        lift_from_shelf=True,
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
