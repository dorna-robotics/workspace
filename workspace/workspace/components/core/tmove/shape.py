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

A CORNER THAT STAYS SHARP (no radius, or a curve the gate refused) is
followed INTO the corner. The timing runs on a smooth spline through
the knots this module returns, and through a bare sharp knot that
spline swings wide of both legs — 100 mm on a short lift followed by a
long hop (measured) — over ground the path planner never checked. So
each leg at a sharp knot gets guard knots, one every STEP mm for GUARD
knots: the spline then stays on the legs to about a millimetre and
turns inside the last STEP, and the timing slows there as a sharp turn
needs.

``check(curve, sharp) -> bool`` is the collision gate: the curve's points
and the sharp polyline it replaces. A curve it refuses is dropped and
its corner knots stay as they were — the caller owns the rule (the
platform's: rounding may not add a collision the sharp corner did not
have).
"""
import math

import numpy as np
from scipy.interpolate import BSpline

ANGLE_DEG = 20.0       # tool-path turn that makes a knot a corner
STEP = 5.0             # mm of straight leg kept next to a path end
CURVE_POINTS = 121     # knots one corner curve hands to the timing
GUARD = 10             # guard knots (STEP apart) on each leg at a corner that stays sharp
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


def _guard(fk, tcp, K):
    """Guard knots on the legs at every knot of K that is still a
    sharp turn (see the module text). The turn is measured between the
    two legs' directions AT the knot (the last / first millimetre of
    each leg, tool-path metric): a long joint leg is an arc in tool
    space, so its chord says nothing about the direction it leaves in.
    Legs no longer than STEP — the inside of a curve — have their
    knots already."""
    K = np.asarray(K, float)
    if len(K) < 3:
        return K
    a, b = K[:-1], K[1:]
    X = _metric(fk, tcp, K)
    chord = np.linalg.norm(X[1:] - X[:-1], axis=1)
    h = np.minimum(0.5, 1.0 / np.maximum(chord, 1e-9))[:, None]          # about 1 mm of each leg
    leave = _metric(fk, tcp, a + h * (b - a)) - X[:-1]                     # direction leaving knot i on leg i
    arrive = X[1:] - _metric(fk, tcp, b - h * (b - a))                     # direction arriving at knot i + 1 on leg i
    cos_lim = math.cos(math.radians(ANGLE_DEG))
    sharp = [False] * len(K)
    for i in range(1, len(K) - 1):
        v1, v2 = arrive[i - 1], leave[i]
        n1, n2 = np.linalg.norm(v1), np.linalg.norm(v2)
        sharp[i] = bool(chord[i - 1] >= 1.0 and chord[i] >= 1.0 and n1 > 1e-9 and n2 > 1e-9
                        and float(np.dot(v1, v2)) / (n1 * n2) < cos_lim)
    out = [K[0]]
    f = np.linspace(0.0, 1.0, 201)
    for i in range(len(K) - 1):
        if sharp[i] or sharp[i + 1]:
            c = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(_metric(fk, tcp, a[i] + f[:, None] * (b[i] - a[i])), axis=0), axis=1))]
            L = float(c[-1])
            if L > STEP:
                reach = min(GUARD * STEP, L / 2.0 if sharp[i] and sharp[i + 1] else L - STEP)
                d = np.arange(1, GUARD + 1) * STEP
                d = d[d <= reach + 1e-9]
                at = np.r_[d if sharp[i] else [], (L - d)[::-1] if sharp[i + 1] else []]
                for g in np.interp(np.unique(np.round(at, 6)), c, f):
                    if 0.0 < g < 1.0:
                        out.append(a[i] + g * (b[i] - a[i]))
        out.append(K[i + 1])
    return np.array(out)


def corner_rule(knots, radius, fk, tcp, check=None):
    """-> (knots after the rule as an (m, 8) array, report).
    ``fk(J (n, 8)) -> (n, 4, 4)`` is the flange transform in mm, ``tcp``
    the tool point in the flange frame. report = {"corners": [knot
    indices], "curves": n rounded, "kept": [corner groups left sharp],
    "guarded": n guard knots added at corners that stay sharp}."""
    K = np.asarray(knots, float)
    X = _metric(fk, tcp, K)
    cos_lim = math.cos(math.radians(ANGLE_DEG))
    corners = []
    for i in range(1, len(K) - 1):
        v1, v2 = X[i] - X[i - 1], X[i + 1] - X[i]
        n1, n2 = np.linalg.norm(v1), np.linalg.norm(v2)
        if n1 >= 1.0 and n2 >= 1.0 and float(np.dot(v1, v2)) / (n1 * n2) < cos_lim:
            corners.append(i)
    report = {"corners": corners, "curves": 0, "kept": [], "guarded": 0}
    if not corners or radius <= 0.0:
        final = _guard(fk, tcp, K)
        report["guarded"] = len(final) - len(K)
        return final, report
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
        arm_in = max(0.0, min(radius, leg[first - 1] - STEP if first - 1 == 0 else leg[first - 1] / 2.0))
        arm_out = max(0.0, min(radius, leg[last] - STEP if last + 1 == len(K) - 1 else leg[last] / 2.0))
        A = _leg_point(fk, tcp, K[first - 1], K[first], arm_in, True)
        B = _leg_point(fk, tcp, K[last], K[last + 1], arm_out, False)
        out += [K[j] for j in range(done + 1, first)]
        Cs = [K[c] for c in g]
        ctrl = np.array([A, (A + Cs[0]) / 2.0] + (Cs * 2 if len(Cs) == 1 else Cs) + [(Cs[-1] + B) / 2.0, B])
        n = len(ctrl)
        kn = np.r_[np.zeros(DEGREE), np.linspace(0.0, 1.0, n - DEGREE + 1), np.ones(DEGREE)]
        arc = BSpline(kn, ctrl, DEGREE)(np.linspace(0.0, 1.0, CURVE_POINTS))
        if check is None or check([[float(v) for v in q] for q in arc],
                                  [[float(v) for v in q] for q in [A] + Cs + [B]]):
            out += list(arc)
            report["curves"] += 1
        else:
            out += Cs
            report["kept"].append(list(g))
        done = last
    out += [K[j] for j in range(done + 1, len(K))]
    kept = [out[0]]
    for q in out[1:]:
        if np.abs(q - kept[-1]).max() > 1e-9:
            kept.append(q)
    final = _guard(fk, tcp, kept)
    report["guarded"] = len(final) - len(kept)
    return final, report
