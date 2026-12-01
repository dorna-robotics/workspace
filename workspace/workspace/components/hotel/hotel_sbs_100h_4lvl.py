from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.hotel.hotel import Hotel


@register("hotel_sbs_100h_4lvl")
class HotelSBS100h4lvl(Hotel):
    """4-level SBS hotel, 100 mm shelves.

    Measured off hotel_sbs_100h_4lvl.glb (mm, origin at the base, centered in XY):
    99.8 x 149.8 x 315.0. Four 9 mm slabs 102 mm apart (z 0, 102, 204, 306), each
    with the plate pocket 4 mm deep (floor at +5, rim at +9); the base is the first
    shelf (level 0, ``first_level=0``), no roof. Plates slide in and out along +y.
    Mounted by four M5 flat-head screws through the base at (±12.5, ±37.5).
    Mesh: static/CAD/hotel_sbs_100h_4lvl.glb.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "top": [0, 0, 9, 0, 0, 90], "place": [0, 0, 5, 0, 0, 90], "clb": [0, 74.9, 4.5, -90, 0, 0],
                          "hole_0": [12.5, 37.5, 0, 0, 0, 0], "hole_1": [-12.5, 37.5, 0, 0, 0, 0], "hole_2": [-12.5, -37.5, 0, 0, 0, 0], "hole_3": [12.5, -37.5, 0, 0, 0, 0]}},
        # one box per shelf slab (the space between levels stays empty),
        # the back strip up to the rear rods as one solid block, and the
        # two side posts (x ±46.4) — measured off the mesh
        collision_box={"body": [
            *[{"pose": [0, 0, 102 * i + 4.5, 0.0, 0.0, 0.0], "scale": [100, 150, 9], "padding_enabled": True} for i in range(4)],
            {"pose": [0, -69.5, 315 / 2, 0.0, 0.0, 0.0], "scale": [100, 11, 315], "padding_enabled": True},
            *[{"pose": [sx * 46.4, -9.85, 315 / 2, 0.0, 0.0, 0.0], "scale": [6, 7, 315], "padding_enabled": True} for sx in (-1, 1)],
        ]},
        pitch=[0, 0, 102],
        size=[150, 100, 102],
        level=4,
        # the base is the first shelf: level 0 sits on it, levels 1-3 on the
        # slabs above (Hotel.first_level)
        first_level=0,
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Hotel.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
