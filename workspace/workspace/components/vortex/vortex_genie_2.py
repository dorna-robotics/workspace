from __future__ import annotations
from copy import deepcopy
from mergedeep import merge
from dorna2 import Solid
from workspace.components.factory import register


@register("vortex_genie_2")
class VortexGenie2:
    """Vortex-Genie 2 on its holder plate: the FIXED part of the vortexer.

    Mesh = Fusion "SBS plate vortexer": the holder plate plus the Vortex
    Mixer body (toggle switch, knob and drive collar included). The
    rotating plastic cap is NOT in this mesh: it belongs to the tops
    (vortex_genie_top_sbs / _rot90), which attach at ``place``.

    Measured off vortex_genie_2.glb (mm, origin at the holder plate's
    bottom face, centred in XY): 120 x 177.25 x 150
    (x +/-60, y -94.75..82.5; the switch and knob stick out at -y).
      holder plate   z 0..6, 4 x d5 mount holes at (+/-25, +/-75)
      drive collar   d45, z 143..150, on the cup axis (0, 37)
    """

    DEFAULTS = dict(
        # IO — the Genie's mains switch through a robot output pin
        # ([[pin, index, time]] rows, same shape as the shaker's). The
        # scene entry sets the real pin; with the defaults nothing
        # physically switches.
        output_enable=[[None, None, 0.1]],
        output_disable=[[None, None, 0.1]],
        anchors={
            "body": {
                "center": [0, 0, 0, 0, 0, 0],
                "top":    [0, 0, 150.0, 0, 0, 0],   # drive collar, top face
                "place":  [0, 37, 140.0, 0, 0, 0],  # top (cap bottom) mounts here, on the cup axis
                "hole_0": [ 25,  75, 0, 0, 0, 0],  # holder plate d5 mount holes
                "hole_1": [-25,  75, 0, 0, 0, 0],
                "hole_2": [-25, -75, 0, 0, 0, 0],
                "hole_3": [ 25, -75, 0, 0, 0, 0],
            },
        },
        collision_box={
            "body": [
                # full-body AABB measured from CAD; [x,y,z,a,b,c], [lx,ly,lz]
                {"pose": [0.0, -6.125, 75.0, 0.0, 0.0, 0.0], "scale": [120.0, 177.25, 150.0], "padding_enabled": True},
            ],
        },
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(self.DEFAULTS) # default
        merge(prm, cfg) # cfg
        merge(prm, kwargs) # kwargs

        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        self.name = name
        self.workspace = workspace
        self.type = prm["type"]

        # assembly
        self.assembly = {
            k: Solid(
                type=self.type,
                anchors=prm["anchors"][k],
                component=self.name,
                **({"collision_box": cb[k]} if (cb := prm.get("collision_box")) and k in cb else {}),
            )
            for k in prm["anchors"]
        }

        # slot — you place items on the cup
        self.slot = {"body": ["place"]}

        # IO — NOT named output_state on purpose: that attribute would
        # wire these rows into every pick/place trigger_io sequence
        # (recipe._build_io_config), and the Genie's mains switch has
        # no business firing at touch-down.
        self.output_enable = prm["output_enable"]
        self.output_disable = prm["output_disable"]
        self._run_state = 0  # 1 running, 0 off

    # ── atomic ops (component-guide §7) ───────────────────────────────
    # The component owns the switch; the Vortex recipe owns the
    # workflow (flush the held exit, run for a duration, stop).

    def run_state(self, state=None):
        if state is None:
            return self._run_state
        self._run_state = state
        return self._run_state

    def enable(self) -> bool:
        """Switch the vortexer ON. Idempotent."""
        if self._run_state != 1:
            self.workspace.rt.output(config=self.output_enable)
            self._run_state = 1
        return True

    def disable(self) -> bool:
        """Switch the vortexer OFF. Idempotent. Never held: switching a
        spinning device off must not wait for Resume, and must still go
        out on a Kill — a plain ``rt.output`` from the run's thread
        blocks at its checkpoint while paused and raises there once
        killed, which left the Genie spinning. Sent as an operator call,
        which the pause / kill gate lets through."""
        if self._run_state != 0:
            rt = self.workspace.rt
            with rt.operator_call():
                rt.output(config=self.output_disable)
            self._run_state = 0
        return True

    def operator_actions(self) -> list[dict]:
        return [
            {"label": "Enable",  "method": "enable",  "icon": "power",     "group": "Power"},
            {"label": "Disable", "method": "disable", "icon": "power-off", "group": "Power"},
        ]
