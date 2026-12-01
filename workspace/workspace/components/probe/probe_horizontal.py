from copy import deepcopy

from mergedeep import merge

from workspace.components.factory import register
from workspace.components.probe.probe import Probe


@register("probe_horizontal")
class ProbeHorizontal(Probe):
    # The sideways rod: it runs along -X, its 1 mm tip ball ending 70 mm out (tcp =
    # the ball centre, 69 mm), 4.5 mm above the
    # tool changer face (mesh static/CAD/probe_horizontal.glb, 2026-11; turned
    # +90 about Z with its anchors, the CAD's X and Y were swapped). tcp abc =
    # Rz(90)·Rx(90): its +Z points back along the rod (+X), into a pocket that opens
    # horizontally, as the vertical probes' +Z points back up their rod. One
    # anchor, tcp_0 — named like the vertical probes' so calibrate(tool_anchor=
    # "tcp_0") reads the same — and no tcp_<deg> family: spinning about a level
    # probing axis would tilt the flange off vertical. tcp_0 hangs the tool
    # flange-down, as the gripper is when it slides into a hotel.
    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp": [-69, 0, 4.5, 69.282032, 69.282032, 69.282032], "tip": [-69, 0, 4.5, 69.282032, 69.282032, 69.282032]}},
        ball_radius=1.0,   # mm — the tcp is the ball centre
        collision_box=
            {"body": [
                {"pose": [0.0, 25.5, 9 / 2, 0.0, 0.0, 0.0], "scale": [38, 89, 9]},
            ]},
        has_tool_changer=True,
        output_enable=[[None, None, 0]],
        output_disable=[[None, None, 0]],
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Probe.DEFAULTS)  # default
        merge(prm, self.DEFAULTS)  # self
        merge(prm, cfg)  # cfg
        merge(prm, kwargs)  # kwargs

        # "tcp" becomes tcp_0. Shallow-copy the body dict first so we never
        # mutate the class DEFAULTS.
        body = dict(prm["anchors"]["body"])
        prm["anchors"]["body"] = body
        body["tcp_0"] = body.pop("tcp")

        # update type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        super().__init__(
            name=name,
            workspace=workspace,
            **prm
        )
