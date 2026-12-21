from copy import deepcopy
from mergedeep import merge
from dorna2 import pose as dorna_pose
from workspace.recipes.recipe import Recipe, RecipeError

class ToolRack(Recipe):
    DEFAULTS = dict(
        # ref joints
        target_solid_name="body",
        target_anchor="clb_0",
        target_offset=[0, 0, 0, 0, 180, 0],
        # motion
        lmove_vaj=[400, 500, 1500], # [150, 350, 1500],
        # calibration
        calibrate_abc=True,
        # The tool changer is a LATCH: every open/close must happen
        # with the robot stopped at its classic moment — never
        # overlapped with motion (bench: the latch visibly opened as
        # the next motion started). Discrete IO for every verb here.
        io_overlap=False,
        # Nothing leaves the tool rack fused. THE reason is place's
        # exit: its exit IO is the changer's RE-ARM, and deferred onto
        # a fused exit it fired while the flange was still lifting off
        # the seated tool — the changer re-engaged and the tool never
        # separated (real bench, pins verified; sim cannot catch the
        # mechanics). The re-arm needs the corridor fully cleared, i.e.
        # a classic exit. One explicit default here, no per-call
        # override inside the verbs: what recipes.j2 says is what runs.
        fuse=False,
        # Nothing flows into the approach: the previous exit stops
        # classically, and the rack's own travel stops at the first
        # approach point; the approach group then runs as one chain.
        # The rack approach ends in tight bends, and one certified
        # profile for a fused chain would drive the whole travel at the
        # speed of that last corner (bench). Override in recipes.j2.
        fuse_in=False,
        # How much DEEPER than the mated anchors the pick presses the
        # changer plates together, mm, positive = deeper (the recipe
        # puts the sign on: in the rack anchor's frame "down" is a plus
        # on the contact offset). Applies to the pick's contact point
        # only. Per project in recipes.j2, per call on pick().
        latch_press=0.0,
        # The lift height above the seated tool, mm, on both sides of a
        # tool change: the pick lifts the tool straight up this far
        # before sliding it out, the place slides it in at this height
        # before setting it down. Per project in recipes.j2, per call
        # on pick() / place().
        gap=4.0,
    )

    def __init__(self, workspace, core, component, **kwargs):
        # prm
        prm = deepcopy(Recipe.DEFAULTS) # default
        merge(prm, self.DEFAULTS) # self
        merge(prm, kwargs) # kwargs
        self.latch_press = float(prm.pop("latch_press"))
        self.gap = float(prm.pop("gap"))

        super().__init__(
            workspace=workspace,
            core=core,
            component=component,
            **prm
        )


    def pick(self, anchor="place", solid_name="body", padding=None, gap=None, latch_press=None, **kwargs):
        """Pick a tool from the rack via the tool-changer interface.

        ``latch_press`` (mm, positive = deeper) presses the changer
        plates that much past the mated anchors at the contact point;
        None takes the recipe's (``latch_press`` in recipes.j2, default
        0). Requires ``core.has_tool_changer`` and that ``anchor`` currently holds
        a tool. Approaches from above, drops onto the changer's
        ``tool_changer_connection``, actuates the changer, attaches the tool
        to the robot side, and retracts.

        Raises:
            RecipeError: If no tool changer, no tool at anchor, or
                ``ref_joints`` undefined.
        """
        self._wire_verb("pick", anchor)
        # per-call > recipe (recipes.j2 kwargs) > 60 — the shared
        # Recipe.padding resolution, same as the rack/doser verbs.
        padding = self._padding(padding, default=60)
        gap = self.gap if gap is None else float(gap)     # per-call > recipe (gap in recipes.j2)
        # per-call > recipe (latch_press in DEFAULTS / recipes.j2)
        latch_press = self.latch_press if latch_press is None else float(latch_press)
        # ref joints
        if self.ref_joints is None:
            raise RecipeError("no reference joints defined")

        # check if the robot has a tool changer
        if not self.core.has_tool_changer:
            raise RecipeError("no tool changer attached to the robot")

        # next we verify there is a tool to pick
        tool = self.solid_attached_to_anchor(self.component.assembly[solid_name], anchor)
        if tool is None:
            raise RecipeError(f"no item found in position {anchor}")
        
        # offset height
        height_offset = abs(dorna_pose.transform_pose([0, 0, 0, 0, 0, 0], 
                                                        from_frame=tool.pose("tool_changer_connection"),
                                                        to_frame=tool.pose("tool_rack_connection"))[2])
        
        # output approach
        output_approach = [[self.core.tool_changer_cfg["output_detach"][:], None, None]]

        # output touch
        output_touch = [[self.core.tool_changer_cfg["output_attach"][:], None, None]]

        # motion prm
        motion_prm ={
            "target_solid": self.component.assembly[solid_name],
            "target_anchor": anchor, 
            "output_approach": output_approach,
            "approach_tool": {"solid": self.core.tool_changer_robot_side, "anchor": "tool_changer_connection", "offset":[0, 0, 0, 0, 0, 0]},
            # Groups: the entry corridor flows as one motion; mating
            # the changer plates is the contact group after the
            # stop+verify boundary.
            "approach": [
                            [
                                [-3*padding, 0, -2*padding-height_offset, 0, 0, 0],
                                [0, 0, -2*padding-height_offset, 0, 0, 0],
                                [0, 0, -12-gap-height_offset, 0, 0, 0],
                            ],
                            [
                                # contact: the mated anchors, plus latch_press deeper
                                [0, 0, -height_offset + latch_press, 0, 0, 0],
                            ],
                        ],
            "output_touch": output_touch,
            "actions": [],
            "sleep": 0.1,
            "attach": [tool, {"parent": self.core.tool_changer_robot_side, "parent_anchor":"tool_changer_connection", "child_anchor":"tool_changer_connection"}],
            "exit_tool": {"solid": self.core.tool_changer_robot_side, "anchor": "tool_changer_connection", "offset":[0, 0, 0, 0, 0, 0]},
            "exit": [[
                        [0, 0, -gap-height_offset, 0, 0, 0]
                    ],
                    [
                        [-padding,0,-gap-height_offset,0,0,0],
                        [-padding,0,-padding-height_offset,0,0,0],
                        [-3*padding,0,-4*padding-height_offset,0,0,0]
                    ],
                ],
        }

        # motion
        return self.touch(**motion_prm)


    def place(self, anchor="place", solid_name="body", padding=None, gap=None, motion_plan_kwargs={"gravity_vec":[0, 0, 1], "gravity_thr": 45}, **kwargs):
        """Put the currently-held tool back into the rack slot at ``anchor``.

        Inverse of ``pick``. Verifies that the rack slot is free and that the
        robot is actually holding a tool, then lowers onto the rack,
        deactivates the changer, transfers the tool solid to the rack, and
        retracts.

        The exit IO is the changer's RE-ARM (output_attach), and it
        needs a classic exit — see ``fuse=False`` in DEFAULTS for the
        bench story. Nothing here forces it per call: the recipe's own
        ``fuse`` is what runs.

        Raises:
            RecipeError: If the slot is already occupied, no tool on robot,
                or no tool changer.
        """
        self._wire_verb("place", anchor)
        # per-call > recipe (recipes.j2 kwargs) > 60 — the shared
        # Recipe.padding resolution, same as the rack/doser verbs.
        padding = self._padding(padding, default=60)
        gap = self.gap if gap is None else float(gap)     # per-call > recipe (gap in recipes.j2)
        # ref joints
        if self.ref_joints is None:
            raise RecipeError("no reference joints defined")

        # check if the robot has a tool changer
        if not self.core.has_tool_changer:
            raise RecipeError("no tool changer attached to the robot")

        # check if there is a tool in tool change ror not
        if self.solid_attached_to_anchor(self.component.assembly[solid_name], anchor) is not None:
            raise RecipeError(f"position {anchor} is already occupied")

        # next we find the tool attached to the robot
        tool = None
        for child in self.core.tool_changer_robot_side.children["tool_changer_connection"]:
            tool = child["child_solid"]
            break
        if tool is None:
            raise RecipeError("no tool attached to robot")
        
        # offset height
        height_offset = abs(dorna_pose.transform_pose([0, 0, 0, 0, 0, 0], 
                                                        from_frame=tool.pose("tool_changer_connection"),
                                                        to_frame=tool.pose("tool_rack_connection"))[2])


        # output touch
        output_touch = [[self.core.tool_changer_cfg["output_detach"][:], None, None]]

        # output exit
        output_exit = [[self.core.tool_changer_cfg["output_attach"][:], None, None]]

        # motion prm
        motion_prm ={
            "target_solid": self.component.assembly[solid_name],
            "target_anchor": anchor, 
            "approach_tool": {"solid": tool, "anchor": "tool_changer_connection", "offset":[0, 0, 0, 0, 0, 0]},
            # Groups: entry corridor as one motion; seating the tool
            # into the rack slot is the contact group after the stop.
            "approach": [
                            [
                                [-3*padding,0,-4*padding-height_offset,0,0,0],
                                [-padding,0,-2*padding-height_offset,0,0,0],
                                [-padding,0,-gap-height_offset,0,0,0],
                                [0, 0, -gap-height_offset, 0, 0, 0],
                            ],
                            [
                                [0, 0, -height_offset, 0, 0, 0],
                            ],
                        ],
            "output_touch": output_touch,
            "actions": [],
            "sleep": 0.1,
            "attach": [tool, {"parent": self.component.assembly[solid_name], "parent_anchor": anchor, "child_anchor":"tool_rack_connection"}],
            "exit_tool": {"solid": self.core.tool_changer_robot_side, "anchor": "tool_changer_connection", "offset":[0, 0, 0, 0, 0, 0]},
            "exit": [   [
                            [0, 0, -(12+2)-height_offset, 0, 0, 0]
                        ],
                        [
                            [0, 0, -padding-height_offset, 0, 0, 0],
                            [-3*padding, 0, -2*padding-height_offset, 0, 0, 0],
                        ]],
            "output_exit": output_exit,
        }

        # motion
        return self.touch(**motion_prm, motion_plan_kwargs=motion_plan_kwargs)
