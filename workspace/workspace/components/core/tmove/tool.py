"""What the tool limits are held on: the points the flange carries.

The tool speed / acceleration / jerk limits apply to EVERY carried
point, not to one tool point: the flange origin, the corners of every
collision box riding the flange (the tool and whatever it holds, as the
scene has them at that moment) and the tool point itself. Only the
outline matters — a point inside the hull of the others can never be
the fastest — so the hull's vertices are kept.
"""
import math

import numpy as np
from scipy.spatial import ConvexHull, QhullError

# Directions the planner seeds its tool rows with (3 axes, 4 space
# diagonals, 6 face diagonals) and the worst-case cosine between any
# direction and the nearest of them. The limits themselves are held on
# the exact vector norm (tmj_lazy's cuts), not on these.
DIRS = np.array([np.eye(3)[i] for i in range(3)]
                + [np.array(v) / math.sqrt(3) for v in [(1, 1, 1), (1, 1, -1), (1, -1, 1), (-1, 1, 1)]]
                + [np.array(v) / math.sqrt(2) for v in [(1, 1, 0), (1, -1, 0), (1, 0, 1), (1, 0, -1), (0, 1, 1), (0, 1, -1)]])
COSF = 0.886


def box_corners(pose_T, scale):
    """The 8 corners of a box (4x4 pose, [sx, sy, sz] full sizes) in the
    pose's parent frame."""
    hx, hy, hz = [float(v) / 2.0 for v in scale]
    return [(pose_T @ np.array([cx * hx, cy * hy, cz * hz, 1.0]))[:3]
            for cx in (-1, 1) for cy in (-1, 1) for cz in (-1, 1)]


def carried(fk, boxes, tcp, limits):
    """-> the planner's tool description.
    ``boxes``: [(name, 4x4 pose in the flange frame, [sx, sy, sz])],
    ``tcp``: the tool point in the flange frame (mm),
    ``limits``: [speed mm/s, acceleration mm/s^2, jerk mm/s^3]."""
    names, P = ["flange origin"], [np.zeros(3)]
    for name, pose_T, scale in boxes:
        for c in box_corners(np.asarray(pose_T, float), scale):
            names.append(f"{name} corner")
            P.append(c)
    tcp = np.asarray(tcp, float)
    if np.abs(tcp).max() > 1e-9:
        names.append("tool point")
        P.append(tcp)
    # To the micron, BEFORE the hull: the boxes arrive through the scene
    # tree, so the same gripper comes with 1e-13 of noise that depends
    # on where the robot stands — enough to move a corner on or off the
    # hull when faces line up (same gripper, 14 or 16 points over 40
    # poses, measured), and these points are part of the timing cache's
    # key.
    P = np.round(np.array(P), 3) + 0.0
    try:
        keep = np.sort(ConvexHull(P).vertices)
    except (QhullError, ValueError):
        # fewer than four points, or all in one plane: no solid hull —
        # every distinct point is on the outline
        _, keep = np.unique(np.round(P, 6), axis=0, return_index=True)
        keep = np.sort(keep)
    return {"fk": fk, "points": P[keep], "names": [names[k] for k in keep],
            "lim": {"V": float(limits[0]), "A": float(limits[1]), "J": float(limits[2]), "W": None},
            "dirs": DIRS, "cosf": COSF}
