"""The tmove path rule: one degree-5 curve per sharp corner.

Input is the fold's corner polyline BEFORE any rounding (joint space,
[j0..j5, rail, aux]). A knot is a corner when the tool path turns by
more than ANGLE_DEG there. Each corner is replaced by one degree-5
B-spline that leaves its incoming leg ``radius`` before the corner and
joins its outgoing leg ``radius`` after it (tool-path millimetres plus
rail millimetres); both arms are capped at half a shared leg, or at the
whole leg less STEP next to a path end. Corners closer than two radii
share ONE curve. Everything outside the curves is the original straight
leg, and a curve stays inside the hull of its corner's control points,
so the path never leaves the corner's radius.

``check(curve, sharp) -> bool`` is the collision gate: the curve's points
and the sharp polyline it replaces — the caller owns the rule (the
platform's: rounding may not add a collision the sharp corner did not
have). A curve it refuses is tried again with its arms at each SHRINK
fraction of the radius in turn; the first the gate passes is the
corner's curve. Only when every one is refused do its corner knots stay
as they were: a sharp corner is a deep slow-down in the middle of a
travel (bench, falcon barcode -> decapper: the 100 mm curve was refused,
the kept corner took j0 from 74 to 26 deg/s and back; at 50 mm it
passes, 3.99 s -> 3.81 s).
"""
import math

import numpy as np
from scipy.interpolate import BSpline

ANGLE_DEG = 20.0       # tool-path turn that makes a knot a corner
STEP = 5.0             # mm of straight leg kept next to a path end
CURVE_POINTS = 61      # knots one corner curve hands to the timing. The timing grid
                       # takes every knot (falcon Start + Verify, 7 travels, solve /
                       # motion / joint-jerk sign flips): 121 -> 28.2 s / 17.98 s / 311;
                       # 61 -> 14.4 s / 18.09 s / 307; 31 -> 10.7 s / 18.32 s / 365 —
                       # fewer is rougher and slower to run, more only costs solve time.
SHRINK = (0.5, 0.25, 0.125)   # a refused curve is tried again at these fractions of the radius
DEGREE = 5


def _metric(fk, tcp, J):
    """Tool point (rail taken out) + rail, mm: the space corners and
    radii are measured in."""
    J = np.atleast_2d(np.asarray(J, float)).copy()
    rail = J[:, 6].copy()
    J[:, 6] = 0.0
    T = fk(J)
    return np.c_[np.einsum("nij,j->ni", T[:, :3, :3], tcp) + T[:, :3, 3], rail]


def _leg_point(fk, tcp, a, b, dist, from_end):
    """The point on the straight joint leg a -> b that lies ``dist``
    metric-mm from its start (or from its end)."""
    f = np.linspace(0.0, 1.0, 201)
    c = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(_metric(fk, tcp, a + f[:, None] * (b - a)), axis=0), axis=1))]
    g = float(np.interp(c[-1] - dist if from_end else dist, c, f))
    return a + g * (b - a)


def corner_rule(knots, radius, fk, tcp, check=None):
    """-> (knots after the rule as an (m, 8) array, report).
    ``fk(J (n, 8)) -> (n, 4, 4)`` is the flange transform in mm, ``tcp``
    the tool point in the flange frame. report = {"corners": [knot
    indices], "curves": n rounded, "smaller": [[corner group, arm mm]
    for the curves rounded below the radius], "kept": [corner groups
    left sharp]}."""
    K = np.asarray(knots, float)
    X = _metric(fk, tcp, K)
    cos_lim = math.cos(math.radians(ANGLE_DEG))
    corners = []
    for i in range(1, len(K) - 1):
        v1, v2 = X[i] - X[i - 1], X[i + 1] - X[i]
        n1, n2 = np.linalg.norm(v1), np.linalg.norm(v2)
        if n1 >= 1.0 and n2 >= 1.0 and float(np.dot(v1, v2)) / (n1 * n2) < cos_lim:
            corners.append(i)
    report = {"corners": corners, "curves": 0, "smaller": [], "kept": []}
    if not corners or radius <= 0.0:
        return K, report
    leg = [float(np.linalg.norm(np.diff(_metric(fk, tcp, np.linspace(K[i], K[i + 1], 101)), axis=0), axis=1).sum())
           for i in range(len(K) - 1)]
    groups = [[corners[0]]]
    for c in corners[1:]:
        if c == groups[-1][-1] + 1 and leg[c - 1] < 2.0 * radius:
            groups[-1].append(c)
        else:
            groups.append([c])
    out, done = [K[0]], 0
    for g in groups:
        first, last = g[0], g[-1]
        out += [K[j] for j in range(done + 1, first)]
        Cs = [K[c] for c in g]
        rounded = False
        for frac in (1.0,) + tuple(SHRINK):
            r = radius * frac
            arm_in = max(0.0, min(r, leg[first - 1] - STEP if first - 1 == 0 else leg[first - 1] / 2.0))
            arm_out = max(0.0, min(r, leg[last] - STEP if last + 1 == len(K) - 1 else leg[last] / 2.0))
            A = _leg_point(fk, tcp, K[first - 1], K[first], arm_in, True)
            B = _leg_point(fk, tcp, K[last], K[last + 1], arm_out, False)
            ctrl = np.array([A, (A + Cs[0]) / 2.0] + (Cs * 2 if len(Cs) == 1 else Cs) + [(Cs[-1] + B) / 2.0, B])
            n = len(ctrl)
            kn = np.r_[np.zeros(DEGREE), np.linspace(0.0, 1.0, n - DEGREE + 1), np.ones(DEGREE)]
            arc = BSpline(kn, ctrl, DEGREE)(np.linspace(0.0, 1.0, CURVE_POINTS))
            if check is None or check([[float(v) for v in q] for q in arc],
                                      [[float(v) for v in q] for q in [A] + Cs + [B]]):
                rounded = True
                break
        if rounded:
            out += list(arc)
            report["curves"] += 1
            if frac < 1.0:
                report["smaller"].append([list(g), round(r, 3)])
        else:
            out += Cs
            report["kept"].append(list(g))
        done = last
    out += [K[j] for j in range(done + 1, len(K))]
    kept = [out[0]]
    for q in out[1:]:
        if np.abs(q - kept[-1]).max() > 1e-9:
            kept.append(q)
    return np.array(kept), report
