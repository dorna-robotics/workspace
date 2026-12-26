"""tmj + TOOL-SPACE limits (scratch copy of tmj/tmj.py; tmj.py untouched).

    plan(knots, caps, dt=0.01, tool=None) -> Result

tool = {"fk": J(n,8) -> world T (n,4,4) of the flange (the platform's
tree: arm + rail), "points": (P,3) flange-frame points (the convex-hull
vertices of the corners of every solid carried by the robot + the flange
origin), "names": [P], "lim": {"V": mm/s, "A": mm/s^2, "J": mm/s^3,
"W": deg/s or None}, "dirs": (nd,3) unit directions, "cosf": float}.

Point limits, same representation as the joints. p(s) = the world point
at FK(q(s)); p1, p2, p3 = its 1st..3rd derivative along s by central
differences of the platform FK on the segment's own cubic (step DS):
    v: |p1| sdot <= V                      -> b <= V^2/|p1|^2   EXACT, linear
    W: |w1| sdot <= W (tool angular rate)  -> b <= W^2/|w1|^2   EXACT, linear
    a: |p2 b + p1 alpha| <= A              -> polyhedral INNER approximation:
       |d . (p2 b + p1 alpha)| <= A cosf for every d in dirs, cosf = the
       covering factor of the direction set (every unit vector lies within
       acos(cosf) of some +-d), so the polytope lies inside the ball
    j: sqrt(b)|p3 b + 3 p2 alpha + p1 alpha'| <= J -> the same directions,
       each a scalar channel linearized exactly like tmj's joint jerk
       (tangent of J b^-1/2: an inner approximation)
Each (point, direction) pair is one more scalar channel next to the
joints (v cap inf, a cap A cosf, j cap J cosf); the start/end ramps use
the exact |p1| (at rest a point's jerk is p1 sdddot).
Finish: the plan's TRUE-norm peaks of every point (and W) join the joint
peaks in the closed-form time scale k; the stream is then validated for
joints (validate.py, exact) AND points (the executed uniform cubic
B-spline of the samples, FK at dt/SUB, v/a/j/w by central differences);
a point ratio > 1 raises k by the same closed form and re-samples (at
most FINISH_ROUNDS); status "ok" only when joints and points are <= 1.

--- original tmj docstring ---
Jerk-limited time-optimal timing of a joint chain for tmove.

    plan(knots, caps, dt=0.01) -> Result

Geometry: the executor's own SplinePath (natural cubic, chord-length s)
through the knots, exactly as smove uses it. Only the timing s(t) is
chosen here.

Representation, on an s-grid (every knot is a grid node, so each grid
interval lies inside one spline segment):
    b(s) = sdot^2, alpha(s) = sddot, b' = 2 alpha
alpha is continuous and linear in s on each interval, b is quadratic
(trapezoid rule exact), so sdddot = sqrt(b) alpha' is finite: jerk is
bounded by construction. The first and last interval are constant-jerk
ramps from and to rest (s = j0 t^3 / 6 <=> b1 = 1.5 s1 alpha1), the only
way a jerk-bounded motion leaves rest.

Limits, per moving joint, at both ends and the middle of every interior
interval, with q''' = 6 d of that interval's own spline segment:
    v: |q' sdot|                              <= V
    a: |q'' b + q' alpha|                     <= A
    j: sqrt(b) |q''' b + 3 q'' alpha + q' alpha'| <= J
v and a are linear in (b, alpha). j is |L| <= J b^-1/2 with a convex
right side; its tangent at the current iterate is a linear INNER
approximation, so every LP solution is feasible for the true limit at
these points (sequential convex programming, Debrouwere et al. T-RO
2013; Lee et al. ICRA 2024). The motion time T ~ sum c_k b_k^-1/2 enters
the LP as an epigraph with tangent cuts.

Start: the velocity + acceleration only time-optimal profile on the same
grid (one LP: b at the nodes, alpha constant per interval, the limits at
every node from both sides), halved. Halving keeps sdot^2 > 0 inside the
path and leaves room for the jerk limit, so the first LP, linearized
there, has a strictly feasible interior. That LP's solution is the first
iterate. Each further step: LP at the current iterate, exact
golden-section line search on T between the iterate and the LP vertex
(both feasible for the same convex set, so every point between is).
Stop when the relative time gain of a step is below TOL, or at
MAX_LPS.

Finish: the limits hold at the collocation points; the continuous
plan's peaks are then measured densely (PEAK_POINTS per interval and
per ramp) and the profile is uniformly time-scaled by the closed form
k = max(rv, ra^1/2, rj^1/3) (v ~ 1/k, a ~ 1/k^2, j ~ 1/k^3), so its
worst peak is the cap (less PEAK_MARGIN). The stream's difference quotients are
weighted averages of the continuous derivatives (B-spline kernels of
unit mass), so they sit at or under the plan's peaks. The stream is
then sampled every dt and validate.py is the judge: status "ok" only if
it passes at <= 1.0.

Failures are reported, never patched: every reason is a Result.status.
"""
import math
import time
from dataclasses import dataclass

import numpy as np
from scipy import sparse
from scipy.optimize import linprog

from ..core import SplinePath

from . import validate

DS = 0.02             # s-step of the point-derivative stencils (s = chord length in deg|mm)
SUB = 10              # point validation: executed B-spline evaluated at dt / SUB
FINISH_ROUNDS = 6

N_JOINTS = 8
GRID_INTERVALS = 150          # uniform spacing target D / GRID_INTERVALS
END_REFINE = (1 / 16, 1 / 8, 1 / 4, 1 / 2)   # extra nodes inside the first/last interval
FRACTIONS = (0.0, 0.5, 1.0)   # collocation points per interior interval
RAMP_JERK_SHARE = 0.9         # ramp: q' sdddot may use this share of J; q'', q''' terms get the rest
CUTS = (1e-4, 1e-3, 1e-2, 0.05, 0.15, 0.3, 0.5, 0.75, 1.0, 1.4, 2.0, 3.0)   # epigraph tangents at b_hat * CUTS
TOL = 5e-4                    # stop: relative time gain of a step below this
MAX_LPS = 30
GOLDEN_STEPS = 30
GAUSS_ORDER = 12
NEWTON_STEPS = 12
NEWTON_TOL = 1e-9             # relative residual of the time law inversion
PEAK_POINTS = 16              # dense plan-peak points per interior interval and per ramp
PEAK_MARGIN = 1e-6            # the plan's worst peak goes to cap / (1 + PEAK_MARGIN): a constant-accel stretch
                              # makes the stream quotient EQUAL the plan's, and float64 differences of |q| ~ 1e4
                              # carry ~1e-8 relative rounding in the jerk quotient
DT_RANGE = (0.005, 0.1)       # tmove spec V1
N_MAX = 10000                 # tmove spec V1 / section 5

GLX, GLW = np.polynomial.legendre.leggauss(GAUSS_ORDER)


@dataclass
class Result:
    status: str                       # "ok" or the failure reason
    samples: np.ndarray = None        # (n, 8) positions at t = i * dt
    duration: float = None            # executed motion time incl. the 2 dt filter tail
    iterations: int = 0               # LPs solved (ok results; 0 on a failure)
    ratios: np.ndarray = None         # worst executed [v, a, j] / cap over joints
    tool_ratios: np.ndarray = None    # worst executed [v, a, j, w] / limit over the points
    binds: str = None                 # which executed peak is the largest
    finish_rounds: int = 0
    solve_ms: float = 0.0
    time_scale: float = None          # finishing k: puts the plan's worst peak at the cap
    law: dict = None                  # the time law (law_row): what the cache keeps to time a nearby path


class PlanFailure(Exception):
    pass


# ── geometry ──────────────────────────────────────────────────────────
class Path:
    """SplinePath arrays, evaluated for arrays of s."""

    def __init__(self, knots):
        sp = SplinePath([list(map(float, k)) for k in knots])
        self.S = np.array(sp.s, float)
        self.C = np.array([[list(c) for c in seg] for seg in sp.coeffs], float)   # (nseg, 8, 4)
        self.D = float(sp.total_len)
        self.nseg = self.C.shape[0]

    def seg(self, s):
        return np.clip(np.searchsorted(self.S, s, side="right") - 1, 0, self.nseg - 1)

    def ev(self, s, seg=None):
        s = np.clip(np.asarray(s, float), 0.0, self.D)
        seg = self.seg(s) if seg is None else seg
        u = (s - self.S[seg])[:, None]
        a, b, c, d = (self.C[seg, :, i] for i in range(4))
        return (a + u * (b + u * (c + u * d)), b + u * (2 * c + 3 * d * u), 2 * c + 6 * d * u, 6 * d)


def q_raw(P, s, seg):
    """The segment's own cubic at s (no clipping: a stencil may reach a
    little past the segment's ends, the cubic continues smoothly)."""
    u = (s - P.S[seg])[:, None]
    a, b, c, d = (P.C[seg, :, i] for i in range(4))
    return a + u * (b + u * (c + u * d))


def point_derivs(P, tool, s, seg=None):
    """-> p1, p2, p3 (n, npts, 3) d/ds of the world points, w1 (n, 3) the
    tool's angular rate per unit s (deg)."""
    s = np.asarray(s, float)
    seg = P.seg(np.clip(s, 0.0, P.D)) if seg is None else seg
    n = len(s)
    Q = np.concatenate([q_raw(P, s + k * DS, seg) for k in (-2, -1, 0, 1, 2)])
    T = tool["fk"](Q).reshape(5, n, 4, 4)
    R, t = T[:, :, :3, :3], T[:, :, :3, 3]
    X = np.einsum("knij,pj->knpi", R, tool["points"]) + t[:, :, None, :]
    m2, m1, z, p1_, p2_ = X
    p1 = (p1_ - m1) / (2 * DS)
    p2 = (p1_ - 2 * z + m1) / DS ** 2
    p3 = (p2_ - 2 * p1_ + 2 * m1 - m2) / (2 * DS ** 3)
    Wm = np.einsum("nij,nkj->nik", R[3] - R[1], R[2]) / (2 * DS)
    w1 = np.rad2deg(0.5 * np.stack([Wm[:, 2, 1] - Wm[:, 1, 2], Wm[:, 0, 2] - Wm[:, 2, 0], Wm[:, 1, 0] - Wm[:, 0, 1]], 1))
    return p1, p2, p3, w1


def tool_channels(P, tool, s, seg=None):
    """Scalar channels d . p_k for every (point, direction), and the
    exact point/angular velocity bound on b."""
    p1, p2, p3, w1 = point_derivs(P, tool, s, seg)
    D = tool["dirs"]
    ch = [np.einsum("npi,di->npd", x, D).reshape(len(s), -1) for x in (p1, p2, p3)]
    lim = tool["lim"]
    with np.errstate(divide="ignore"):
        vb = lim["V"] ** 2 / np.max(np.sum(p1 * p1, axis=2), axis=1)
        if lim.get("W"):
            vb = np.minimum(vb, lim["W"] ** 2 / np.sum(w1 * w1, axis=1))
        if tool.get("vcap") is not None:      # sandbox: TCP speed cap by path zone (approach / exit legs)
            tcp, fn = tool["vcap"]
            pt = point_derivs(P, {**tool, "points": np.asarray(tcp, float)[None]}, s, seg)[0][:, 0, :]
            vb = np.minimum(vb, fn(s) ** 2 / np.sum(pt * pt, axis=1))
    return ch[0], ch[1], ch[2], vb


# ── the problem on one chain ──────────────────────────────────────────
class Problem:
    def __init__(self, knots, caps, tool=None):
        self.knots = knots
        self.caps = caps
        self.P = P = Path(knots)
        self.D = P.D
        self.active = np.flatnonzero(np.ptp(knots, axis=0) > 0.0)       # sorted
        self.s = s = self._grid()
        self.N = N = len(s) - 1
        self.ds = np.diff(s)
        self.s1, self.e = s[1], self.D - s[N - 1]
        # collocation points: interior intervals 1..N-2 x FRACTIONS
        K, F = np.meshgrid(np.arange(1, N - 1), np.array(FRACTIONS), indexing="ij")
        self.pk, self.pf = K.ravel(), F.ravel()
        dsk = self.ds[self.pk]
        f = self.pf
        self.cb_a, self.cb_a2 = dsk * (2 * f - f * f), dsk * f * f       # b_p = b_k + cb_a al_k + cb_a2 al_k+1
        self.ca_a, self.ca_a2 = 1 - f, f                                 # al_p
        self.cm = 1.0 / dsk                                              # alpha' = (al_k+1 - al_k) cm
        _, q1, q2, q3 = P.ev(s[self.pk] + f * dsk, P.seg(s[self.pk] + 0.5 * dsk))
        a = self.active
        self.q1, self.q2, self.q3 = q1[:, a], q2[:, a], q3[:, a]
        self.V, self.A, self.J = caps[a, 0], caps[a, 1], caps[a, 2]
        self.nj = len(a)
        self.tool = tool
        self.vb_tool = None
        if tool is not None:
            c1, c2, c3, self.vb_tool = tool_channels(P, tool, s[self.pk] + f * dsk, P.seg(s[self.pk] + 0.5 * dsk))
            nch = c1.shape[1]
            self.q1, self.q2, self.q3 = np.hstack([self.q1, c1]), np.hstack([self.q2, c2]), np.hstack([self.q3, c3])
            cf = tool["cosf"]
            self.V = np.concatenate([self.V, np.full(nch, np.inf)])
            self.A = np.concatenate([self.A, np.full(nch, tool["lim"]["A"] * cf)])
            self.J = np.concatenate([self.J, np.full(nch, tool["lim"]["J"] * cf)])
        # objective weights at nodes: T ~ sum c_k b_k^-1/2
        c = np.zeros(N + 1)
        k = np.arange(1, N - 1)
        np.add.at(c, k, self.ds[k] / 2)
        np.add.at(c, k + 1, self.ds[k] / 2)
        c[1] += 3 * self.s1
        c[N - 1] += 3 * self.e
        self.c = c
        self._static()

    def _grid(self):
        """Every knot, each segment cut evenly to <= D / GRID_INTERVALS,
        then END_REFINE nodes inside the first and last interval."""
        P = self.P
        h = P.D / GRID_INTERVALS
        parts = [np.array([0.0])]
        for k in range(P.nseg):
            n = max(1, math.ceil((P.S[k + 1] - P.S[k]) / h))
            parts.append(P.S[k] + (P.S[k + 1] - P.S[k]) * np.arange(1, n + 1) / n)
        s = np.concatenate(parts)
        s[-1] = P.D
        x1, xe = s[1], P.D - s[-2]
        extra = np.array([x1 * f for f in END_REFINE] + [P.D - xe * f for f in END_REFINE])
        return np.sort(np.concatenate([s, extra]))

    def _ramp_alpha(self, s_end, at):
        """Largest |alpha| a constant-jerk ramp of length s_end can reach
        with |q'| sdddot <= RAMP_JERK_SHARE J (alpha^3 = 6 s j0^2)."""
        q1 = np.abs(self.P.ev(np.array(at))[1][:, self.active]).max(axis=0)
        moving = q1 > 0.0
        j0 = RAMP_JERK_SHARE * np.min(self.J[:self.nj][moving] / q1[moving])
        if self.tool is not None:           # at rest a point's jerk is p1 sdddot: exact |p1|
            p1 = point_derivs(self.P, self.tool, np.array(at, float))[0]
            pm = float(np.sqrt(np.sum(p1 * p1, axis=2)).max())
            if pm > 0.0:
                j0 = min(j0, RAMP_JERK_SHARE * self.tool["lim"]["J"] / pm)
        return (6.0 * s_end * j0 * j0) ** (1.0 / 3.0)

    def _static(self):
        N, nb = self.N, self.N + 1
        K = self.pk
        npt = len(K)
        rows, cols, vals, rhs = [], [], [], []

        def add(cb, ca, ca2, bound, keep):
            r0 = sum(len(x) for x in rhs)
            idx = np.flatnonzero(keep)
            rr = r0 + np.arange(len(idx))
            rows.extend([rr, rr, rr])
            cols.extend([K[idx], nb + K[idx], nb + K[idx] + 1])
            vals.extend([cb[idx], ca[idx], ca2[idx]])
            rhs.append(bound[idx])

        ones = np.ones(npt)
        with np.errstate(divide="ignore"):
            vb = np.min(np.where(self.q1 != 0.0, self.V ** 2 / self.q1 ** 2, np.inf), axis=1)
        if self.vb_tool is not None:
            vb = np.minimum(vb, self.vb_tool)
        add(ones, self.cb_a, self.cb_a2, vb, np.isfinite(vb))                      # velocity
        add(-ones, -self.cb_a, -self.cb_a2, np.zeros(npt), self.pf == 0.5)          # b >= 0 mid-interval
        for i in range(self.q1.shape[1]):                                          # acceleration
            q1, q2 = self.q1[:, i], self.q2[:, i]
            for sg in (1.0, -1.0):
                add(sg * q2, sg * (q2 * self.cb_a + q1 * self.ca_a), sg * (q2 * self.cb_a2 + q1 * self.ca_a2),
                    np.full(npt, self.A[i]), ones > 0)
        self.A_static = sparse.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
                                          shape=(sum(len(x) for x in rhs), nb * 2))
        self.b_static = np.concatenate(rhs)
        # equalities: trapezoid on interior intervals, the two ramps
        k = np.arange(1, N - 1)
        n = len(k)
        r = np.arange(n)
        er = [r, r, r, r, np.array([n, n]), np.array([n + 1, n + 1])]
        ec = [k + 1, k, nb + k, nb + k + 1, np.array([1, nb + 1]), np.array([N - 1, nb + N - 1])]
        ev = [np.ones(n), -np.ones(n), -self.ds[k], -self.ds[k],
              np.array([1.0, -1.5 * self.s1]), np.array([1.0, 1.5 * self.e])]
        self.A_eq = sparse.csr_matrix((np.concatenate(ev), (np.concatenate(er), np.concatenate(ec))), shape=(n + 2, nb * 2))
        self.b_eq = np.zeros(n + 2)
        amax_s = self._ramp_alpha(self.s1, [0.0, self.s1])
        amax_e = self._ramp_alpha(self.e, [self.s[N - 1], self.D])
        self.bounds = ([(0.0, 0.0)] + [(0.0, None)] * (N - 1) + [(0.0, 0.0)]
                       + [(0.0, 0.0), (0.0, amax_s)] + [(None, None)] * (N - 3) + [(-amax_e, 0.0), (0.0, 0.0)])

    # ── iterate quantities ────────────────────────────────────────────
    def b_points(self, x):
        nb = self.N + 1
        K = self.pk
        return x[K] + self.cb_a * x[nb + K] + self.cb_a2 * x[nb + K + 1]

    def time_model(self, b):
        """Trapezoid-in-1/sqrt(b) time of node values (the line-search objective)."""
        N, ds = self.N, self.ds
        r = np.sqrt(b)
        k = np.arange(1, N - 1)
        with np.errstate(divide="ignore"):
            return float(3 * self.s1 / r[1] + 3 * self.e / r[N - 1] + np.sum(2 * ds[k] / (r[k] + r[k + 1])))

    def lp(self, b_nodes, b_pts, where):
        """One conservative LP, linearized at node values b_nodes and
        collocation values b_pts (all > 0). -> x = [b, alpha]."""
        N, nb, K = self.N, self.N + 1, self.pk
        npt, nz = len(K), N - 1
        nv = 2 * nb + nz
        rows, cols, vals, rhs = [], [], [], []
        r0 = 0
        for i in range(self.q1.shape[1]):          # jerk tangents
            q1, q2, q3, J = self.q1[:, i], self.q2[:, i], self.q3[:, i], self.J[i]
            lin = 0.5 * J * b_pts ** -1.5
            for sg in (1.0, -1.0):
                rr = r0 + np.arange(npt)
                rows.extend([rr, rr, rr])
                cols.extend([K, nb + K, nb + K + 1])
                vals.extend([sg * q3 + lin,
                             sg * (q3 * self.cb_a + 3 * q2 * self.ca_a - q1 * self.cm) + lin * self.cb_a,
                             sg * (q3 * self.cb_a2 + 3 * q2 * self.ca_a2 + q1 * self.cm) + lin * self.cb_a2])
                rhs.append(1.5 * J * b_pts ** -0.5)
                r0 += npt
        nodes = np.arange(1, N)
        cn, bn = self.c[nodes], b_nodes[nodes]
        for f in CUTS:                             # z_k >= c_k (1.5 b0^-1/2 - 0.5 b0^-3/2 b_k)
            b0 = f * bn
            rr = r0 + np.arange(nz)
            rows.extend([rr, rr])
            cols.extend([nodes, 2 * nb + np.arange(nz)])
            vals.extend([-0.5 * cn * b0 ** -1.5, -np.ones(nz)])
            rhs.append(-1.5 * cn * b0 ** -0.5)
            r0 += nz
        dyn = sparse.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(r0, nv))
        pad = sparse.csr_matrix((self.A_static.shape[0], nz))
        A_ub = sparse.vstack([sparse.hstack([self.A_static, pad]), dyn]).tocsr()
        A_eq = sparse.hstack([self.A_eq, sparse.csr_matrix((self.A_eq.shape[0], nz))]).tocsr()
        b_ub = np.concatenate([self.b_static] + rhs)
        # column scaling: b ~ bref, alpha ~ bref / D, z ~ T / nz
        bref = float(bn.max())
        tref = float(np.sum(cn / np.sqrt(bn)))
        scl = np.concatenate([np.full(nb, bref), np.full(nb, bref / self.D), np.full(nz, tref / nz)])
        Sd = sparse.diags(scl)
        bounds = [(None if lo is None else lo / sc, None if hi is None else hi / sc)
                  for (lo, hi), sc in zip(self.bounds + [(0.0, None)] * nz, scl)]
        res = linprog(np.concatenate([np.zeros(2 * nb), np.ones(nz)]) * scl,
                      A_ub=(A_ub @ Sd).tocsr(), b_ub=b_ub, A_eq=(A_eq @ Sd).tocsr(), b_eq=self.b_eq,
                      bounds=bounds, method="highs-ds")
        if res.status != 0:
            i = int(np.argmin(b_pts))
            at = self.s[K[i]] + self.pf[i] * self.ds[K[i]]
            raise PlanFailure(f"lp at {where} (linearization min sdot^2 {b_pts[i]:.3g} at s={at:.6g}): {res.message}")
        return res.x[:2 * nb] * scl[:2 * nb]


# ── start, iteration, time law ────────────────────────────────────────
START_SCALE = 0.5     # the start is this share of the v/a-only sdot^2
# The v/a start maximises the SUM of sdot^2, and that objective is blind
# to one node at exactly zero: at a nearly sharp corner (two joints that
# need opposite path accelerations) it may buy its neighbours a little
# speed by stopping the path there, though a slow pass is feasible. A
# stop inside the path is not a plan (the timing divides by sdot), so
# every interior node keeps at least this sdot^2 (path units^2/s^2; 1 =
# one deg or mm of path per second), or its speed bound if lower, or
# FLOOR_SHARE of the sdot^2 the path can reach that close to its end
# (2 a s): on a travel shorter than about a degree the nodes near the
# ends cannot reach 1 at all, and a floor above the reachable has no
# solution.
START_FLOOR = 1.0
FLOOR_SHARE = 0.01


def start_floor(prob, q1, ub):
    """The lower bound on sdot^2 at every node (START_FLOOR's rule)."""
    with np.errstate(divide="ignore"):
        acc = np.min(np.where(q1 != 0.0, prob.A[:q1.shape[1]] / np.abs(q1), np.inf))    # the path's slowest accel
    return np.minimum(np.minimum(START_FLOOR, ub),
                      FLOOR_SHARE * 2.0 * acc * np.minimum(prob.s, prob.s[-1] - prob.s))


def va_start(prob):
    """Velocity + acceleration only time-optimal profile on prob's grid,
    scaled by START_SCALE -> (b_nodes, b_pts)."""
    N, nb, ds = prob.N, prob.N + 1, prob.ds
    _, q1, q2, _ = prob.P.ev(prob.s)
    q1, q2 = q1[:, prob.active], q2[:, prob.active]
    vbt = None
    if prob.tool is not None:
        c1, c2, _, vbt = tool_channels(prob.P, prob.tool, prob.s)
        q1, q2 = np.hstack([q1, c1]), np.hstack([q2, c2])
    with np.errstate(divide="ignore"):
        ub = np.min(np.where(q1 != 0.0, prob.V ** 2 / q1 ** 2, np.inf), axis=1)
    if vbt is not None:
        ub = np.minimum(ub, vbt)
    rows, cols, vals, rhs = [], [], [], []
    r = 0
    for side in (-1, 0):                                   # interval before and after each node
        ks = np.arange(nb)
        ia = ks + side
        ok = (ia >= 0) & (ia <= N - 1)
        ks, ia = ks[ok], ia[ok]
        for i in range(q1.shape[1]):
            for sg in (1.0, -1.0):
                rr = r + np.arange(len(ks))
                rows += [rr, rr]
                cols += [ks, nb + ia]
                vals += [sg * q2[ks, i], sg * q1[ks, i]]
                rhs.append(np.full(len(ks), prob.A[i]))
                r += len(ks)
    A_ub = sparse.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(r, nb + N))
    k = np.arange(N)
    A_eq = sparse.csr_matrix((np.concatenate([np.ones(N), -np.ones(N), -2.0 * ds]),
                              (np.concatenate([k, k, k]), np.concatenate([k + 1, k, nb + k]))), shape=(N, nb + N))
    bounds = ([(0.0, 0.0)] + [(float(f), float(u) if np.isfinite(u) else None)
                               for f, u in zip(start_floor(prob, q1, ub)[1:N], ub[1:N])] + [(0.0, 0.0)]
              + [(None, None)] * N)
    res = linprog(np.concatenate([-np.ones(nb), np.zeros(N)]), A_ub=A_ub, b_ub=np.concatenate(rhs),
                  A_eq=A_eq, b_eq=np.zeros(N), bounds=bounds, method="highs")
    if res.status != 0:
        raise PlanFailure(f"lp for the v/a start: {res.message}")
    b = np.maximum(res.x[:nb], 0.0)
    if np.any(b[1:N] <= 0.0):
        raise PlanFailure(f"v/a start: zero path speed at interior node s={prob.s[1 + int(np.argmin(b[1:N]))]:.6g}")
    K, f = prob.pk, prob.pf
    return START_SCALE * b, START_SCALE * (b[K] + f * (b[K + 1] - b[K]))


def iterate(prob, start):
    """-> (iterates, lps): every iterate feasible at the collocation points."""
    nb = prob.N + 1
    x = prob.lp(*start, where="the v/a start")
    xs = [x]
    T = prob.time_model(x[:nb])
    lps = 1
    while lps < MAX_LPS:
        bp = prob.b_points(x)
        if np.any(x[1:prob.N] <= 0.0) or np.any(bp <= 0.0):
            raise PlanFailure(f"iterate {lps}: zero path speed inside the path")
        y = prob.lp(x[:nb], bp, where=f"iteration {lps}")
        lps += 1
        lo, hi = 0.0, 1.0
        g = (math.sqrt(5) - 1) / 2
        f = lambda lam: prob.time_model((x + lam * (y - x))[:nb])
        c1, c2 = hi - g * (hi - lo), lo + g * (hi - lo)
        f1, f2 = f(c1), f(c2)
        for _ in range(GOLDEN_STEPS):
            if f1 < f2:
                hi, c2, f2 = c2, c1, f1
                c1 = hi - g * (hi - lo)
                f1 = f(c1)
            else:
                lo, c1, f1 = c1, c2, f2
                c2 = lo + g * (hi - lo)
                f2 = f(c2)
        lam = 1.0 if f(1.0) <= f(0.5 * (lo + hi)) else 0.5 * (lo + hi)
        xn = x + lam * (y - x)
        Tn = prob.time_model(xn[:nb])
        if not Tn < T:
            break
        x, gain, T = xn, (T - Tn) / Tn, Tn
        xs.append(x)
        if gain < TOL:
            break
    return xs, lps


@dataclass
class TimeLaw:
    b: np.ndarray
    al: np.ndarray
    m: np.ndarray        # alpha' per interior interval
    Tn: np.ndarray       # node times
    j0: float
    je: float
    T: float


def time_law(prob, x, k):
    """Exact s(t) data of iterate x, uniformly time-scaled by k."""
    N, nb, ds = prob.N, prob.N + 1, prob.ds
    b, al = x[:nb] / k ** 2, x[nb:] / k ** 2
    t1 = 3 * prob.s1 / math.sqrt(b[1])
    te = 3 * prob.e / math.sqrt(b[N - 1])
    kk = np.arange(1, N - 1)
    m = (al[kk + 1] - al[kk]) / ds[kk]
    u = 0.5 * ds[kk][:, None] * (GLX[None, :] + 1)
    bu = b[kk][:, None] + 2 * al[kk][:, None] * u + m[:, None] * u * u
    if np.any(bu <= 0.0):
        bad = kk[int(np.argmin(bu.min(axis=1)))]
        raise PlanFailure(f"time law: path speed reaches zero inside interval s={prob.s[bad]:.6g}")
    tau = 0.5 * ds[kk] * np.sum(GLW[None, :] / np.sqrt(bu), axis=1)
    Tn = np.zeros(N + 1)
    Tn[1] = t1
    Tn[2:N] = t1 + np.cumsum(tau)
    Tn[N] = Tn[N - 1] + te
    return TimeLaw(b, al, m, Tn, 6 * prob.s1 / t1 ** 3, 6 * prob.e / te ** 3, float(Tn[N]))


def s_of_t(prob, law, t):
    N, s = prob.N, prob.s
    Tn = law.Tn
    out = np.empty_like(t)
    st = t <= Tn[1]
    out[st] = law.j0 * t[st] ** 3 / 6
    en = t >= Tn[N - 1]
    out[en] = prob.D - law.je * (law.T - t[en]) ** 3 / 6
    mid = ~(st | en)
    tm = t[mid]
    k = np.clip(np.searchsorted(Tn, tm, side="right") - 1, 1, N - 2)
    r = tm - Tn[k]
    bk, ak, mk, dk = law.b[k], law.al[k], law.m[k - 1], prob.ds[k]
    U = r / (Tn[k + 1] - Tn[k]) * dk
    for _ in range(NEWTON_STEPS):
        uu = 0.5 * U[:, None] * (GLX[None, :] + 1)
        I = 0.5 * U * np.sum(GLW[None, :] / np.sqrt(bk[:, None] + 2 * ak[:, None] * uu + mk[:, None] * uu * uu), axis=1)
        U = np.clip(U - (I - r) * np.sqrt(bk + 2 * ak * U + mk * U * U), 0.0, dk)
    uu = 0.5 * U[:, None] * (GLX[None, :] + 1)
    I = 0.5 * U * np.sum(GLW[None, :] / np.sqrt(bk[:, None] + 2 * ak[:, None] * uu + mk[:, None] * uu * uu), axis=1)
    resid = np.abs(I - r) / (Tn[k + 1] - Tn[k])
    if np.any(resid > NEWTON_TOL):
        raise PlanFailure(f"time law: inversion residual {resid.max():.3g}")
    out[mid] = s[k] + U
    return out


def samples(prob, law, dt):
    n = math.ceil(law.T / dt)
    if n + 1 > N_MAX:
        raise PlanFailure(f"stream too long: {n + 1} samples > {N_MAX} at dt={dt}")
    t = np.arange(n + 1) * dt
    q = prob.P.ev(s_of_t(prob, law, np.minimum(t, law.T)))[0]
    q[0], q[-1] = prob.knots[0], prob.knots[-1]       # wire contract: start pose and goal exactly
    return q


def plan_peaks(prob, law):
    """Worst continuous [v, a, j] / cap of the plan, chain rule, dense:
    PEAK_POINTS + 1 points on every interior interval (with that
    interval's own spline segment) and on each ramp."""
    P, N, s, ds, caps, act = prob.P, prob.N, prob.s, prob.ds, prob.caps, prob.active
    f = np.linspace(0.0, 1.0, PEAK_POINTS + 1)
    K, F = np.meshgrid(np.arange(1, N - 1), f, indexing="ij")
    K, F = K.ravel(), F.ravel()
    u = F * ds[K]
    m = law.m[K - 1]
    sd = np.sqrt(law.b[K] + 2 * law.al[K] * u + m * u * u)
    parts = [(s[K] + u, P.seg(s[K] + 0.5 * ds[K]), sd, law.al[K] + m * u, sd * m)]
    t = f * law.Tn[1]                                   # start ramp, time from rest
    parts.append((law.j0 * t ** 3 / 6, None, law.j0 * t * t / 2, law.j0 * t, np.full_like(t, law.j0)))
    t = f * (law.T - law.Tn[N - 1])                     # end ramp, time to rest
    parts.append((prob.D - law.je * t ** 3 / 6, None, law.je * t * t / 2, -law.je * t, np.full_like(t, law.je)))
    peak = np.zeros((len(act), 3))
    tpk = np.zeros(4)
    for sp, seg, sd_, sdd, sddd in parts:
        if prob.tool is not None:
            p1, p2, p3, w1 = point_derivs(P, prob.tool, sp, seg)
            a_, b_, c_ = sd_[:, None, None], sdd[:, None, None], sddd[:, None, None]
            nv = np.linalg.norm(p1 * a_, axis=2).max()
            na = np.linalg.norm(p2 * a_ ** 2 + p1 * b_, axis=2).max()
            nj = np.linalg.norm(p3 * a_ ** 3 + 3 * p2 * a_ * b_ + p1 * c_, axis=2).max()
            nw = (np.linalg.norm(w1, axis=1) * sd_).max()
            tpk = np.maximum(tpk, [nv, na, nj, nw])
        _, q1, q2, q3 = P.ev(sp, seg)
        q1, q2, q3 = q1[:, act], q2[:, act], q3[:, act]
        sd_, sdd, sddd = sd_[:, None], sdd[:, None], sddd[:, None]
        peak = np.maximum(peak, np.stack([np.abs(q1 * sd_).max(0), np.abs(q2 * sd_ ** 2 + q1 * sdd).max(0),
                                          np.abs(q3 * sd_ ** 3 + 3 * q2 * sd_ * sdd + q1 * sddd).max(0)], axis=1))
    r = (peak / caps[act]).max(axis=0)
    if prob.tool is not None:
        L = prob.tool["lim"]
        tr = np.array([tpk[0] / L["V"], tpk[1] / L["A"], tpk[2] / L["J"]])
        if L.get("W"):
            tr[0] = max(tr[0], tpk[3] / L["W"])
        r = np.maximum(r, tr)
    return r


def tool_executed(q, dt, tool):
    """Executed stream (uniform cubic B-spline of the samples, PAD rest
    copies) at dt/SUB -> worst [v, a, j, w] / limit over the points, and
    (point index, quantity) of the worst ratio."""
    Q = np.vstack([np.repeat(q[:1], validate.PAD, 0), q, np.repeat(q[-1:], validate.PAD, 0)])
    u = np.arange(SUB) / SUB
    B = np.stack([(1 - u) ** 3, 3 * u ** 3 - 6 * u ** 2 + 4, -3 * u ** 3 + 3 * u ** 2 + 3 * u + 1, u ** 3], 1) / 6.0
    Js = np.vstack([B @ Q[k:k + 4] for k in range(len(Q) - 3)] + [Q[-1:]])
    T = tool["fk"](Js)
    X = np.einsum("nij,pj->npi", T[:, :3, :3], tool["points"]) + T[:, None, :3, 3]
    hh = dt / SUB
    v = np.linalg.norm(X[2:] - X[:-2], axis=2) / (2 * hh)
    a = np.linalg.norm(X[2:] - 2 * X[1:-1] + X[:-2], axis=2) / hh ** 2
    j = np.linalg.norm(X[3:] - 3 * X[2:-1] + 3 * X[1:-2] - X[:-3], axis=2) / hh ** 3
    R = T[:, :3, :3]
    Wm = np.einsum("nij,nkj->nik", R[2:] - R[:-2], R[1:-1]) / (2 * hh)
    w = np.rad2deg(0.5 * np.linalg.norm(np.stack([Wm[:, 2, 1] - Wm[:, 1, 2], Wm[:, 0, 2] - Wm[:, 2, 0], Wm[:, 1, 0] - Wm[:, 0, 1]], 1), axis=1))
    L = tool["lim"]
    r = np.array([v.max() / L["V"], a.max() / L["A"], j.max() / L["J"], (w.max() / L["W"]) if L.get("W") else 0.0])
    which = int(np.argmax(r))
    pt = None
    if which < 3:
        pk = (v, a, j)[which].max(axis=0)
        pt = int(pk.argmax())
        if pk.min() >= pk.max() * (1 - 1e-3):
            pt = -1                       # every point within 0.1 %: the body translates
    return r, pt, "vajw"[which]


def finish(prob, x, dt):
    """-> (samples, worst stream ratios, k): iterate x time-scaled so the
    plan's worst peak is the cap, sampled, validated."""
    r = plan_peaks(prob, time_law(prob, x, 1.0)) * (1.0 + PEAK_MARGIN)
    k = max(r[0], math.sqrt(r[1]), r[2] ** (1.0 / 3.0))
    return fit(lambda kk: samples(prob, time_law(prob, x, kk), dt), k, prob.caps, prob.tool, dt)


def fit(sample, k, caps, tool, dt):
    """The finishing rounds: ``sample(k)`` -> the samples at time scale
    k; the executed stream is validated and k stretched by the worst
    ratio until every joint and the tool are inside their limits.
    -> (samples, worst joint ratios, k, tool ratios, binds, rounds)."""
    tr = np.zeros(4)
    info = (None, None)
    for rnd in range(FINISH_ROUNDS):
        q = sample(k)
        w = validate.executed_ratios(q, dt, caps).max(axis=0)
        if tool is not None:
            tr, pt, qty = tool_executed(q, dt, tool)
            info = (pt, qty)
        if max(w.max(), tr.max()) <= 1.0:
            break
        g = max(w[0], tr[0], tr[3], math.sqrt(max(w[1], tr[1])), max(w[2], tr[2]) ** (1.0 / 3.0))
        k *= max(g, 1.0) * (1.0 + PEAK_MARGIN)
    else:
        raise PlanFailure(f"validator: worst stream ratios joints {np.round(w, 6).tolist()} tool {np.round(tr, 6).tolist()} "
                          f"after {FINISH_ROUNDS} rounds (k {k:.6f})")
    if tool is not None and tr.max() >= w.max():
        pt, qty = info
        nm = "tool angular speed" if qty == "w" else ("every carried point (pure translation)" if pt == -1 else tool["names"][pt])
        binds = f"tool {qty} {tr.max():.4f} @ {nm}"
    else:
        rr = validate.executed_ratios(q, dt, caps)
        jj, qq = np.unravel_index(int(np.argmax(rr)), rr.shape)
        binds = f"joint {jj} {'vaj'[qq]} {w.max():.4f}"
    return q, w, k, tr, binds, rnd + 1


# ── a cached time law on a nearby path ────────────────────────────────
def law_row(prob, x, k):
    """The finished plan's time law s(t), as plain lists: what replay()
    needs to time another path of the same shape. Full precision — on
    the very path it was solved for, a replay is the solve's samples."""
    law = time_law(prob, x, k)
    return {"s": prob.s.tolist(), "D": float(prob.D), "b": law.b.tolist(), "al": law.al.tolist(), "m": law.m.tolist(),
            "Tn": law.Tn.tolist(), "j0": float(law.j0), "je": float(law.je), "T": float(law.T)}


class _Grid:
    """What s_of_t reads off a Problem: the s grid and the path length."""
    def __init__(self, s, D):
        self.s = np.asarray(s, float)
        self.N = len(self.s) - 1
        self.ds = np.diff(self.s)
        self.D = float(D)


def replay(knots, caps, dt, tool, row):
    """Time ``knots`` with a cached law (law_row) solved for a path
    within the cache tolerance of this one: the law runs over the path's
    length as a fraction, so the samples start and end exactly on these
    knots; then the finishing rounds (fit) validate the executed stream
    against both limit sets and stretch the time if a peak is over.
    The path's geometry is the request's, only the timing is reused —
    smove's chain cache does the same with its speed profile."""
    t0 = time.perf_counter()
    try:
        knots, caps = check_input(knots, caps, dt)
        P = Path(knots)
        g = _Grid(row["s"], row["D"])
        law = TimeLaw(np.asarray(row["b"], float), np.asarray(row["al"], float), np.asarray(row["m"], float),
                      np.asarray(row["Tn"], float), float(row["j0"]), float(row["je"]), float(row["T"]))
        scale = P.D / g.D

        def sample(k):
            n = math.ceil(k * law.T / dt)
            if n + 1 > N_MAX:
                raise PlanFailure(f"stream too long: {n + 1} samples > {N_MAX} at dt={dt}")
            t = np.arange(n + 1) * dt
            q = P.ev(s_of_t(g, law, np.minimum(t / k, law.T)) * scale)[0]
            q[0], q[-1] = knots[0], knots[-1]       # wire contract: start pose and goal exactly
            return q
        q, w, k, tr, binds, rounds = fit(sample, 1.0, caps, tool, dt)
    except PlanFailure as f:
        return Result(status=str(f), solve_ms=(time.perf_counter() - t0) * 1e3)
    return Result(status="ok", samples=q, duration=validate.executed_duration(len(q), dt), ratios=w,
                  solve_ms=(time.perf_counter() - t0) * 1e3, time_scale=k, tool_ratios=tr, binds=binds,
                  finish_rounds=rounds, law=row)


# ── entry point ───────────────────────────────────────────────────────
def check_input(knots, caps, dt):
    """-> (knots (n, 8), caps (8, 3)) as float arrays, or PlanFailure."""
    knots = np.asarray(knots, float)
    caps = np.asarray(caps, float)
    if knots.ndim != 2 or knots.shape[1] != N_JOINTS or knots.shape[0] < 2:
        raise PlanFailure(f"input: knots must be (n >= 2, {N_JOINTS}), got {knots.shape}")
    if caps.shape != (N_JOINTS, 3):
        raise PlanFailure(f"input: caps must be ({N_JOINTS}, 3), got {caps.shape}")
    if not (np.all(np.isfinite(knots)) and np.all(np.isfinite(caps))):
        raise PlanFailure("input: non-finite knot or cap")
    if not DT_RANGE[0] <= dt <= DT_RANGE[1]:
        raise PlanFailure(f"input: dt {dt} outside {DT_RANGE}")
    legs = np.linalg.norm(np.diff(knots, axis=0), axis=1)
    if np.any(legs == 0.0):
        raise PlanFailure(f"input: zero-length leg after knot {int(np.argmin(legs))}")
    moving = np.flatnonzero(np.ptp(knots, axis=0) > 0.0)
    if np.any(caps[moving] <= 0.0):
        raise PlanFailure(f"input: non-positive cap on moving joint {int(moving[np.any(caps[moving] <= 0.0, axis=1)][0])}")
    return knots, caps


def plan(knots, caps, dt=0.01, tool=None):
    t0 = time.perf_counter()
    lps = 0
    try:
        knots, caps = check_input(knots, caps, dt)
        prob = Problem(knots, caps, tool)
        xs, lps = iterate(prob, va_start(prob))
        q, w, k, tr, binds, rounds = finish(prob, xs[-1], dt)
        law = law_row(prob, xs[-1], k)
    except PlanFailure as f:
        return Result(status=str(f), iterations=lps, solve_ms=(time.perf_counter() - t0) * 1e3)
    return Result(status="ok", samples=q, duration=validate.executed_duration(len(q), dt), iterations=lps,
                  ratios=w, solve_ms=(time.perf_counter() - t0) * 1e3, time_scale=k,
                  tool_ratios=tr, binds=binds, finish_rounds=rounds, law=law)
