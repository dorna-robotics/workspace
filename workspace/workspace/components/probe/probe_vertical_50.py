from copy import deepcopy

import numpy as np
from mergedeep import merge

import dorna2.pose as dorna_pose
from workspace.components.factory import register
from workspace.components.probe.probe import Probe


@register("probe_vertical_50")
class ProbeVertical50(Probe):
    # Straight-down calibration rod, 60 mm from the tool changer face to the end of
    # its 1 mm-radius tip ball (the successor of probe_rod) — simple-mode stations.
    # The tcp is the BALL CENTRE (59 mm; ball_radius below). Its position +
    # Rx(180) straight-down orientation live once in the DEFAULTS "tcp" below,
    # the BASE for the tcp_<deg> yaw family: __init__ builds tcp_0..tcp_180 from it
    # (each = the base spun <deg> about Z) and drops the plain "tcp". tcp_0 is the
    # canonical anchor. Mesh: static/CAD/probe_vertical_50.glb.
    TCP_YAWS = [0, 45, 90, 135, 180, -45, -90, -135]

    DEFAULTS = dict(
        anchors={"body": {"center": [0, 0, 0, 0, 0, 0], "tcp": [0, 0, 59, 127.279221, 127.279221, 0], "tip": [0, 0, 60, 127.279221, 127.279221, 0]}},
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
