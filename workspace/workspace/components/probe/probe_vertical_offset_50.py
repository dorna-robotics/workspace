from copy import deepcopy

import numpy as np
from mergedeep import merge

import dorna2.pose as dorna_pose
from workspace.components.factory import register
from workspace.components.probe.probe import Probe


@register("probe_vertical_offset_50")
class ProbeVerticalOffset50(Probe):
    # Straight-down rod 15 mm off the flange axis, its 1 mm tip ball ending 60 mm
    # out (tcp = the ball centre, 59 mm) (the longer sibling of
    # probe_vertical_offset_22_5) — precise mode with the three-pocket jig: the offset lets
    # the tcp_<deg> family (base spun <deg> about Z, built in __init__) read the
    # tilt as well as the position. Mesh: static/CAD/probe_vertical_offset_50.glb.
    TCP_YAWS = [0, 45, 90, 135, 180, -45, -90, -135]

    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp": [0, -15, 59, 127.279221, 127.279221, 0], "tip": [0, -15, 60, 127.279221, 127.279221, 0]}},
        ball_radius=1.0,   # mm — the tcp is the ball centre
        collision_box=
            {"body": [
                {"pose": [0, 0.0, 60/2, 0.0, 0.0, 0.0], "scale": [38, 38, 60]},  # [xyzabc] , [lx,ly,lz]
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

        # Build the tcp_<deg> yaw family from the base "tcp", then drop "tcp":
        # tcp_0 (same orientation) is the canonical anchor that replaces it.
        # Shallow-copy the body dict first so we never mutate the class DEFAULTS.
        body = dict(prm["anchors"]["body"])
        prm["anchors"]["body"] = body
        tcp_xyz, tcp_abc = list(body["tcp"][:3]), list(body["tcp"][3:6])
        base_R = np.array(dorna_pose.abc_to_rmat(tcp_abc))
        for deg in self.TCP_YAWS:
            R = base_R @ np.array(dorna_pose.abc_to_rmat([0, 0, deg]))
            body[f"tcp_{deg}"] = tcp_xyz + [round(float(a), 6) for a in dorna_pose.rmat_to_abc(R)]
        del body["tcp"]

        # update type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", cfg.get("type")))

        super().__init__(
            name=name,
            workspace=workspace,
            **prm
        )
