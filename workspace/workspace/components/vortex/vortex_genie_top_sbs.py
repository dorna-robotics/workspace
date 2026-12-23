from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.hotel.hotel import Hotel


@register("vortex_genie_top_sbs")
class VortexGenieTopSbs(Hotel):
    """Vortex-Genie SBS plate top: the ROTATING part of the vortexer. It is the
    plastic cap with the "SBS Plate Adapter - Vortexer" bolted on it
    (4 x M3x12 + nylon locknuts), mounted at vortex_genie_2's ``place`` anchor.
    Built like an SBS hotel with one shelf (``level=1``, ``first_level=0``):
    the slot is ``place_0``.

    Measured off vortex_genie_top_sbs.glb (mm, origin at the cap's bottom face,
    centered on the cup axis): 142 x 100 x 34.5.
      cap      d82, z 0..16 (the adapter spigot d78.2 sits in its recess)
      deck     142 x 100, z 16..20.5. Its top face (z 20.5) is the plate seat;
               the SBS plate (128.06 x 85.78, long side along x) rests on it.
      posts    8 corner locating tabs, 3 mm thick, z 20.5..34.5: two at each
               short side (x +-68..71, y +-20.9..36.9) and two at each long side
               (y +-46.9..50, x +-42..58). That leaves 4 mm clearance around the
               plate. The plate goes in and out from above.
      clb      front face of the deck (y +50), mid-thickness.
    Mesh: static/CAD/vortex_genie_top_sbs.glb.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "top": [0, 0, 34.5, 0, 0, 0], "place": [0, 0, 20.5, 0, 0, 0], "clb": [0, 50, 18.25, -90, 0, 0]}},
        # the cap, the deck slab and the four rows of corner tabs (the
        # plate's space above the deck stays empty) — measured off the mesh
        collision_box={"body": [
            {"pose": [0, 0, 8, 0.0, 0.0, 0.0], "scale": [82, 82, 16], "padding_enabled": True},
            {"pose": [0, 0, 18.25, 0.0, 0.0, 0.0], "scale": [142, 100, 4.5], "padding_enabled": True},
            *[{"pose": [sx * 69.515, 0, 27.5, 0.0, 0.0, 0.0], "scale": [2.97, 73.78, 14], "padding_enabled": True} for sx in (-1, 1)],
            *[{"pose": [0, sy * 48.445, 27.5, 0.0, 0.0, 0.0], "scale": [116.06, 3.11, 14], "padding_enabled": True} for sy in (-1, 1)],
        ]},
        pitch=[0, 0, 0],
        size=[142, 100, 34.5],
        level=1,
        # the deck is the only shelf (Hotel.first_level)
        first_level=0,
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        prm = deepcopy(Hotel.DEFAULTS)
        merge(prm, self.DEFAULTS)
        merge(prm, cfg)
        merge(prm, kwargs)
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))
        super().__init__(name=name, workspace=workspace, **prm)
