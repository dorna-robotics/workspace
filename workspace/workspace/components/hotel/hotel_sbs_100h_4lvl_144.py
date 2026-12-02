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
    POST mm onto a 24 mm square post on a 65 x 65 x 6 mm base plate. Measured off
    hotel_sbs_100h_4lvl_144.glb (mm, origin at the base, centred in XY):
    99.8 x 149.8 x 465.0; slabs at z 150 / 252 / 354 / 456, pocket floors at
    155 / 257 / 359 / 461.

    The base plate mounts like the 144 mm tool rack: four screws at (±25, ±25)
    (hole_0..hole_3, the tool rack's pattern). Every other anchor is the hotel's
    own, POST mm up. Mesh: static/CAD/hotel_sbs_100h_4lvl_144.glb.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0],
                          "top": [0, 0, POST + 9, 0, 0, 90], "place": [0, 0, POST + 5, 0, 0, 90],
                          "clb": [0, 74.9, POST + 4.5, -90, 0, 0],
                          "hole_0": [25, 25, 0, 0, 0, 0], "hole_1": [-25, 25, 0, 0, 0, 0],
                          "hole_2": [-25, -25, 0, 0, 0, 0], "hole_3": [25, -25, 0, 0, 0, 0]}},
        # hotel_sbs_100h_4lvl's boxes POST mm up — one per shelf slab (the
        # space between levels stays empty), the back strip up to the rear
        # rods, the two side posts (x ±46.4) — plus the post and its base
        # plate; measured off the mesh
        collision_box={"body": [
            *[{"pose": [0, 0, POST + 102 * i + 4.5, 0.0, 0.0, 0.0], "scale": [100, 150, 9], "padding_enabled": True} for i in range(4)],
            {"pose": [0, -69.5, POST + 315 / 2, 0.0, 0.0, 0.0], "scale": [100, 11, 315], "padding_enabled": True},
            *[{"pose": [sx * 46.4, -9.85, POST + 315 / 2, 0.0, 0.0, 0.0], "scale": [6, 7, 315], "padding_enabled": True} for sx in (-1, 1)],
            {"pose": [0, 0, (6 + POST) / 2, 0.0, 0.0, 0.0], "scale": [24, 24, POST - 6], "padding_enabled": True},
            {"pose": [0, 0, 3, 0.0, 0.0, 0.0], "scale": [65, 65, 6], "padding_enabled": True},
        ]},
        pitch=[0, 0, 102],
        size=[150, 100, 102],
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
