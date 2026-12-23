from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.decapper.decapper import Decapper


@register("decapper_vacutainer")
class DecapperVacutainer(Decapper):
    """Single-slot decapper for Vacutainer tubes — the decapper's IO and
    behavior (enable / disable the air gripper) with one tube slot, on the
    new decapper base (the adapter of decapper_two_slot_falcon_50ml).

    A McMaster 6220K102 parallel air gripper on the 40 x 68 mm adapter
    plate; each jaw (31 x 25 x 11.25 block) reaches 9 mm past the gripper
    finger toward the slot, like the 2 mL autosampler jaws: the 8 mm gap
    between the jaws is a floor for the 12 mm tube, and the jaws meeting
    limits how far the posts can close. Each jaw carries two 8 mm posts
    (35 mm tall); the four posts close around one tube slot and grip the
    tube body (not the cap). Fusion: "Vacutainer single decapper"
    (Decapping Station 1 on "decapper adapter").

    Measured off decapper_vacutainer.glb (mm, origin at the mounting
    face = adapter bottom, centered in XY):

        body    82.8 x 40.0, x -47.8..35 (air fittings on -x), z 0..75.6
        base    adapter z 0..7.8, gripper from z 5.5
        jaws    x +/-(4..35), y +/-12.5, z 29.25..40.5 (jaw top);
                8 mm gap between them (tube floor)
        posts   dia 8 at (+/-10.5, +/-6), z 40.5..75.5, each over an
                91290A196 socket head screw whose tip stands to z=75.6
        slot    one, centered on (0, 0): 8.1 mm from center to the posts
                as modelled (jaws open, dia 16.2 opening); the jaws meet
                at a dia 8.2 opening, so a 12 mm tube body is gripped
        holes   dia 5 at (0, +/-12.5), z=0 — on the 25 mm fixture grid,
                same as the Falcon two-slot decapper

    ``place`` is the slot anchor at the jaw top (z=40.5, yaw 90 like the
    decapper's); ``top`` the screw tips, so ``top - place`` = 35.1 mm is
    how far the decap exit lifts the tube to clear the posts.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "place": [0, 0, 40.5, 0, 0, 90], "top": [0, 0, 75.6, 0, 0, 90],
            "hole_0": [0, 12.5, 0, 0, 0, 0], "hole_1": [0, -12.5, 0, 0, 0, 0],
            # calibration: the first fixture-plate holes past the body in y
            # (outside the adapter and jaws), so the calibration block goes on
            # with the decapper still screwed down
            "clb_0": [0, 37.5, 0, 0, 0, 0], "clb_1": [0, -37.5, 0, 0, 0, 0]}},
        collision_box =
            {"body":[
                {"pose":[-6.4, 0.0, 75.6/2, 0.0, 0.0, 0.0], "scale":[82.8, 40.0, 75.6], "padding_enabled": True}   #[xyzabc] , [lx,ly,lz]
        ]},
        # cfg
        output_enable = [[None, None, 0.25]], # [[pin, index, time]]
        output_disable = [[None, None, 0.25]], # [[pin, index, time]]
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm — own DEFAULTS only: the 1-slot decapper's holes at +/-25 do
        # not exist on this unit
        prm = deepcopy(self.DEFAULTS) # default
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs

        # update type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        # init (sets slot = {"body": ["place"]})
        Decapper.__init__(self, name=name, cfg=prm, workspace=workspace)
