from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.decapper.decapper import Decapper
from workspace.components.decapper.decapper_two_slot import DecapperTwoSlot


@register("decapper_two_slot_nalgene_2ml")
class DecapperTwoSlotNalgene2ml(DecapperTwoSlot):
    """Two-slot decapper for Nalgene 2 mL tubes — the decapper's IO and behavior
    (enable / disable the air gripper) with two tube slots.

    A McMaster 6220K102 parallel air gripper on a 40 x 68 x 5.5 mm
    adapter plate (the same adapter and mounting as
    decapper_two_slot_falcon_50ml); the jaws are the Nalgene fingers (31 x 55 x 8,
    'decapper finger nalgene (standalone)'), the second one turned 180 deg. Four 16 mm standoff
    pins (dia 5) per jaw close around two slots.

    Measured off decapper_two_slot_nalgene_2ml.glb (mm, origin at the mounting face = adapter
    bottom, centered in XY):

        body    70.0 x 55.0, z 0..69.6
        base    adapter + gripper, 70 x 40, z 0..30.5
        jaws    x +/-(4..35), y +/-27.50, z 30.5..38.5 (jaw top)
        pins    dia 5 at (+/-9, +/-12) and (+/-9, +/-21),
                z 38.5..69.6 (31.1 mm sleeves), each over an M4x35 socket head screw
                (head under the jaw) whose tip stands to z=69.6
        slots   two, centered on (0, -16.5) and (0, +16.5): 7.56 mm
                from center to the pins (jaws as modeled)
        holes   dia 5 (counterbored from the top) at (0, +/-12.5),
                z=0 — on the 25 mm fixture grid

    ``A1`` (-y) / ``A2`` (+y) are the slot anchors at the jaw top
    (z=38.5, yaw 90 like the decapper's ``place``); ``place`` is the
    midpoint between them, ``top`` the M4x35 screw tips, so ``top - A1`` =
    31.1 mm is how far the decap exit lifts the tube: clear of the
    pins and of the screw tips above them.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "place": [0, 0, 38.5, 0, 0, 90], "top": [0, 0, 69.6, 0, 0, 90],
            "A1": [0, -16.5, 38.5, 0, 0, 90], "A2": [0, 16.5, 38.5, 0, 0, 90],
            "hole_0": [0, 12.5, 0, 0, 0, 0], "hole_1": [0, -12.5, 0, 0, 0, 0],
            # calibration: the plate holes just past the jaws (outside the body), so the
            # calibration block goes on with the decapper still screwed down
            "clb_0": [0, 62.5, 0, 0, 0, 0], "clb_1": [0, -62.5, 0, 0, 0, 0]}},
        collision_box =
            {"body":[
                {"pose":[0.0, 0.0, 69.6/2, 0.0, 0.0, 0.0], "scale":[70.0, 55.0, 69.6], "padding_enabled": True}   #[xyzabc] , [lx,ly,lz]
        ]},
        # cfg
        output_enable = [[None, None, 0.25]], # [[pin, index, time]]
        output_disable = [[None, None, 0.25]], # [[pin, index, time]]
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm — own DEFAULTS only: the 1-slot / two-slot anchors (holes at
        # +/-25) do not exist on this unit
        prm = deepcopy(self.DEFAULTS) # default
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs

        # update type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        # init
        Decapper.__init__(self, name=name, cfg=prm, workspace=workspace)

        # both jaw stations are placeable
        self.slot = {
           "body": ["A1", "A2"]
        }
