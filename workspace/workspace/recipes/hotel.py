from copy import deepcopy
from mergedeep import merge
from workspace.recipes.recipe import Recipe, RecipeError


class Hotel(Recipe):
    DEFAULTS = dict(
        # ref joints
        target_anchor="clb_0",
        target_offset=[0, 0, 10, 0, 180, 0],
        # motion
        jmove_vaj=[150, 750, 4500],
        lmove_vaj=[300, 800, 4000],  # short slide legs: accel + jerk bound them, not the 300 cap
        # IK
        left_approach=True,
        base_distance=250,
        rail_step=25, #10
        rail_span=1, # 5    
        # calibration
        calibrate_abc = True, # True
    )

    def __init__(self, workspace, core, component, **kwargs):
        # prm
        prm = deepcopy(Recipe.DEFAULTS) # default
        merge(prm, self.DEFAULTS) # self
        merge(prm, kwargs) # kwargs

        # super init
        super().__init__(
            workspace=workspace,
            core=core,
            component=component,
            **prm
        )
        
    
    def pick(self, level=0, solid_name="body", approach=True, exit=True, attachment=True, trigger_io=True, padding=15, gap=2, slide=None, fuse=False, motion_plan_kwargs={"gravity_vec":[0, 0, 1], "gravity_thr": 5}, **kwargs):
        """Pick a plate from the hotel shelf at ``level`` using a lateral slide-in approach.

        Hotels have side-loaded shelves, so the approach enters from the
        side (``size[0] + padding`` out in X), slides in, descends, picks.
        Exit mirrors that path.

        The lift clears the shelf's own rim, ``top_{level}`` — not the
        hotel's base ``top``, which would lift the plate the hotel's whole
        height under the shelf, straight through the shelves above.

        Args:
            level: Integer shelf level — builds anchor ``place_{level}``.
            padding, gap: Side offset and clearance (mm).
            slide: None (default) — the exit as below. A number: the plate
                lifts ``slide`` mm over the rim, slides all the way out at
                that height and only then rises to ``padding`` — for a
                shelf whose next shelf up leaves little room over the plate
                (a 50 mm hotel holding racks of tubes).
            fuse: False (default) — the exit runs to its own stop at the
                Hotel's lmove speed, so the plate leaves the shelf at
                slide speed. True — the exit's last group may merge into
                the next travel (replay fusion), timed by joint limits.
        """
        # anchor
        anchor = f"place_{level}"
        self._wire_verb("pick", anchor)

        # pick parameters
        motion_prm = self.pick_setting(anchor=anchor, solid_name=solid_name, approach=approach, exit=exit, attachment=attachment, trigger_io=trigger_io, padding=padding, gap=gap, top_anchor=f"top_{level}", **kwargs)
        if not motion_prm:
            raise RecipeError("pick_setting failed — could not compute pick parameters")

        # update approach
        motion_prm["approach"] = [
                            [
                                [self.component.size[0] + padding, 0, motion_prm["height_load"] + motion_prm["height_tool"]+ gap, 0, 0, 0],
                                # 53.5 = half the micronic rack (129 / 2) - the SBS gripper's jaw offset (11):
                                # the jaws stop at the plate's near edge
                                [53.5 + gap, 0, motion_prm["height_load"] + motion_prm["height_tool"] + gap, 0, 0, 0],
                            ],
                            [
                                [padding, 0, motion_prm["height_load"] + motion_prm["height_tool"] + gap, 0, 0, 0],
                                [padding, 0, motion_prm["height_load"], 0, 0, 0],
                                motion_prm["contact"]
                            ],
                        ]

        # update exit
        # three groups: the lift off the shelf, a short slide out just above
        # the rim, then out to the out point — with fuse=True the last
        # group is the tail that fuses with the next motion
        motion_prm["exit"] = [[[0, 0, motion_prm["height_container"] + gap, 0, 0, 0]],
                    [[55+gap, 0, motion_prm["height_container"] + 2*gap, 0, 0, 0]],
                    [
                        [self.component.size[0] + padding, 0, motion_prm["height_container"] + padding, 0, 0, 0]
                    ]]
        if slide is not None:
            # low all the way out, up only once clear of the hotel
            out, low = self.component.size[0] + padding, motion_prm["height_container"] + slide
            motion_prm["exit"] = [[[0, 0, low, 0, 0, 0]],
                                  [[out, 0, low, 0, 0, 0]],
                                  [[out, 0, motion_prm["height_container"] + padding, 0, 0, 0]]]

        # run touch
        return self.touch(**motion_prm, motion_plan_kwargs=motion_plan_kwargs, fuse=fuse)


    def place(self, level=0, solid_name="body", approach=True, exit=True, attachment=True, trigger_io=True, padding=15, gap=2, slide=None, fuse=False, load_anchor="center", motion_plan_kwargs={"gravity_vec":[0, 0, 1], "gravity_thr": 5}, **kwargs):
            """Place a plate into the hotel shelf at ``level`` via a lateral slide-in.

            Mirror of ``pick`` — approaches from the side, slides in, lowers,
            releases, then exits laterally. See ``pick`` for args; ``slide``
            here: None (default) — the plate slides in ``padding`` mm over the
            rim. A number: it still arrives outside ``padding`` up, drops
            there to ``slide`` mm over the rim and slides in at that height.
            """
            # anchor
            anchor = f"place_{level}"
            self._wire_verb("place", anchor)

            # place parameters
            motion_prm = self.place_setting(anchor=anchor, solid_name=solid_name, approach=approach, exit=exit, attachment=attachment, trigger_io=trigger_io, padding=padding, gap=gap, load_anchor=load_anchor, top_anchor=f"top_{level}", **kwargs)
            if not motion_prm:
                raise RecipeError("place_setting failed — could not compute place parameters")

            # update approach
            motion_prm["approach"] = [
                            [[self.component.size[0] + padding, 0, motion_prm["height_container"] + padding, 0, 0, 0]],
                            [[60+gap, 0, motion_prm["height_container"] + padding, 0, 0, 0]],
                            [
                                [0, 0, motion_prm["height_container"] + padding, 0, 0, 0],
                                motion_prm["contact"]
                            ]
                            ]
            if slide is not None:
                # arrive outside and up, drop there, slide in low
                out, hc = self.component.size[0] + padding, motion_prm["height_container"]
                motion_prm["approach"] = [
                    [[out, 0, hc + padding, 0, 0, 0]],
                    [[out, 0, hc + slide, 0, 0, 0], [60+gap, 0, hc + slide, 0, 0, 0]],
                    [[0, 0, hc + slide, 0, 0, 0], motion_prm["contact"]]]

            # update exit
            motion_prm["exit"] = [[[padding, 0, max(motion_prm["height_load"], motion_prm["height_container"]) + motion_prm["height_tool"] + gap, 0, 0, 0],
                        [self.component.size[0] + padding, 0, max(motion_prm["height_load"], motion_prm["height_container"]) + motion_prm["height_tool"] + gap, 0, 0, 0]]]

            # run touch
            return self.touch(**motion_prm, motion_plan_kwargs=motion_plan_kwargs, fuse=fuse)