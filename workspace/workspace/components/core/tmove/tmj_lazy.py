"""tmove planner with LAZY constraints — joint rows and exact tool limits.

Same problem and same answer as tmj_tool (SCP of LPs over b = sdot^2,
alpha = sddot on an s-grid, conservative jerk tangents, closed-form
finishing scale k, executed-stream validation). What changes is how
the constraints get into the LPs:

* tool accel / jerk are exact norms |vec| <= L (second-order cones),
  not 13 fixed directions x cosf. They enter as cuts u . vec <= L
  with u the unit vector of a violating vec: a necessary row, so the LP
  is never over-restricted.
* joint accel / jerk rows enter only where they are near their cap.
  Far-away rows (a tool-bound move has most joint rows at < 50 %) are
  checked after each LP and added only if the LP broke them.
* feasible-direction SCP: each step solves ONE LP at the current
  linearization, adds whatever rows/cuts its answer broke, then steps
  from the (exactly feasible) iterate toward the answer only as far as
  every constraint — joint and tool, exact — still holds. No inner
  re-solve rounds; iterates are always feasible at the collocation
  points, so the time model is never optimistic.

finish() is tmj_tool's: dense plan peaks + executed-stream validation
of joints and tool with exact norms, time-scaled by k.
"""
import math
import time

import os
import numpy as np
from scipy import sparse
from scipy.optimize import linprog

from . import tmj_tool as T
from .tmj_tool import PlanFailure, Result, point_derivs, CUTS, START_SCALE

TOL_ROW = 1e-3        # a row / norm within (1 + TOL_ROW) of its limit is accepted; finish() makes the plan exact
KEEP = 0.5            # a joint row is in the first LP when its ratio at the linearization point is above this
SEED_FRAMES = True    # tool: also seed +-tangent / +-normal / +-binormal of the worst point per collocation point
TOL_FD = 5e-4         # stop: relative time gain of a step below this and nothing new was added
BISECT = 20
ROW_SCALE = True
LP_METHOD = "highs-ds"  # scipy HiGHS method for the SCP LPs
LP_OPTS = {}            # extra scipy HiGHS options (bench)
LP_BACKEND = "scipy"    # "scipy" (today) | "highspy" (same HiGHS, direct, cold) | "highspy_warm" (basis reused across the SCP LPs)
HS_OPTS = {}            # extra highspy options (bench)
SEED_SET = "tnb"        # seed_frames directions: t = +-tangent, n = +-normal, b = +-binormal (jerk only)
HS_CRASH = False        # first LP: basis from the start point (tightest rows nonbasic) instead of a cold start
KB = 10_000_000         # row key blocks: static, joint jerk, tool accel cut, tool jerk cut, epigraph, equality
LP_TIME_LIMIT = 20.0  # s: a numerically stuck LP fails fast instead of grinding
FIRST_ROUNDS = 8      # the first LP is re-solved with the rows it broke until ...
FIRST_C = 0.8         # ... its answer needs at most this much scaling to be exactly feasible
STATS = {}


def hs_solve(prob, cost, A_ub, b_ub, A_eq, b_eq, bounds, rkeys, warm, where):
    """the same LP through highspy directly. warm: one Highs per plan; the column set is fixed, rows only
    grow (keep masks / cut pools), so the last basis maps by row key; new rows enter basic (their slack)."""
    import highspy
    _t0 = time.perf_counter()
    h = getattr(prob, "_hs", None)
    if h is None:
        h = highspy.Highs(); h.setOptionValue("output_flag", False); h.setOptionValue("time_limit", float(LP_TIME_LIMIT))
        for k_, v_ in HS_OPTS.items(): h.setOptionValue(k_, v_)
        prob._hs, prob._hs_basis = h, None
    A = sparse.vstack([A_ub, A_eq]).tocsr()
    inf = highspy.kHighsInf
    lp = highspy.HighsLp()
    lp.num_col_, lp.num_row_ = A.shape[1], A.shape[0]
    lp.col_cost_ = np.asarray(cost, float)
    lp.col_lower_ = np.array([-inf if lo is None else lo for lo, _ in bounds], float)
    lp.col_upper_ = np.array([inf if hi is None else hi for _, hi in bounds], float)
    lp.row_lower_ = np.concatenate([np.full(A_ub.shape[0], -inf), np.asarray(b_eq, float)])
    lp.row_upper_ = np.concatenate([np.asarray(b_ub, float), np.asarray(b_eq, float)])
    lp.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
    lp.a_matrix_.start_ = A.indptr.astype(np.int32); lp.a_matrix_.index_ = A.indices.astype(np.int32); lp.a_matrix_.value_ = A.data.astype(float)
    lp.a_matrix_.num_col_, lp.a_matrix_.num_row_ = A.shape[1], A.shape[0]
    _t = time.perf_counter(); STATS["hs_build"] = STATS.get("hs_build", 0.0) + _t - _t0; _t0 = _t
    h.passModel(lp)
    _t = time.perf_counter(); STATS["hs_pass"] = STATS.get("hs_pass", 0.0) + _t - _t0; _t0 = _t
    used_warm = False
    if warm and prob._hs_basis is not None:
        pk, prs, pcs = prob._hs_basis
        pos = np.searchsorted(pk, rkeys); pos = np.clip(pos, 0, len(pk) - 1)
        hit = pk[pos] == rkeys
        rs = np.full(len(rkeys), 1, np.int8)            # 1 = basic (new rows: slack basic)
        rs[hit] = prs[pos[hit]]
        if os.environ.get("HSDBG"):
            print("[hsdbg]", where, "rows", len(rkeys), "prev", len(pk), "hit", int(hit.sum()), "missing prev", len(pk) - int(hit.sum()),
                  "basic rows", int((rs == 1).sum()), "basic cols", int((pcs == 1).sum()), "dup keys", len(rkeys) - len(np.unique(rkeys)), flush=True)
        if (rs == 1).sum() + (pcs == 1).sum() == len(rkeys):   # structurally a basis (rows only added)
            B = highspy.HighsBasis()
            enum = [highspy.HighsBasisStatus.kLower, highspy.HighsBasisStatus.kBasic, highspy.HighsBasisStatus.kUpper,
                    highspy.HighsBasisStatus.kZero, highspy.HighsBasisStatus.kNonbasic]
            E = np.array(enum, dtype=object); B.col_status = E[pcs].tolist(); B.row_status = E[rs].tolist()
            B.valid = True
            h.setBasis(B); used_warm = True
    _t = time.perf_counter(); STATS["hs_basis_in"] = STATS.get("hs_basis_in", 0.0) + _t - _t0; _t0 = _t
    if warm and not used_warm and HS_CRASH and getattr(prob, "_x_crash", None) is not None:
        nub, n2 = A_ub.shape[0], len(prob._x_crash)
        ncol = A.shape[1]
        xl = np.zeros(ncol); xl[:n2] = prob._x_crash / prob._lp_scl[:n2]
        Zc = A_ub[:, n2:].tocoo()                                  # epigraph rows: one z entry each (coef < 0)
        ax = A_ub[:, :n2] @ xl[:n2]
        z = np.full(ncol - n2, -np.inf); np.maximum.at(z, Zc.col, (np.asarray(b_ub)[Zc.row] - ax[Zc.row]) / Zc.data)
        z[~np.isfinite(z)] = 0.0; xl[n2:] = z
        slack = np.asarray(b_ub, float) - A_ub @ xl
        clo, chi = np.asarray(lp.col_lower_, float), np.asarray(lp.col_upper_, float)
        fixed = chi - clo <= 1e-12
        cs = np.where(fixed, 0, 1).astype(np.int8)
        nbasic_c = int(cs.sum()); neq = A.shape[0] - nub
        need = nbasic_c - neq                                      # nonbasic inequality rows to complete the basis
        rs = np.ones(A.shape[0], np.int8); rs[nub:] = 0
        if need > 0:
            tight = np.argsort(slack)[:need]; rs[tight] = 2
        elif need < 0:
            rs[nub:nub - need] = 1
        enum = [highspy.HighsBasisStatus.kLower, highspy.HighsBasisStatus.kBasic, highspy.HighsBasisStatus.kUpper]
        B = highspy.HighsBasis(); B.col_status = [enum[c] for c in cs]; B.row_status = [enum[r] for r in rs]; B.valid = True
        st = h.setBasis(B)
        STATS["crash_lps"] = STATS.get("crash_lps", 0) + 1
    STATS["warm_lps"] = STATS.get("warm_lps", 0) + int(used_warm)
    h.run()
    _t = time.perf_counter(); STATS["hs_run"] = STATS.get("hs_run", 0.0) + _t - _t0; _t0 = _t

    ms = h.getModelStatus()
    if ms != highspy.HighsModelStatus.kOptimal:
        raise PlanFailure(f"lp at {where}: highspy {h.modelStatusToString(ms)}")
    x = np.array(h.getSolution().col_value)
    if warm:
        b = h.getBasis()
        o = np.argsort(rkeys)                                       # HighsBasisStatus ints: kLower 0 kBasic 1 kUpper 2 kZero 3 kNonbasic 4
        rs_ = np.fromiter(map(int, b.row_status), np.int8, len(b.row_status)); cs_ = np.fromiter(map(int, b.col_status), np.int8, len(b.col_status))
        prob._hs_basis = (rkeys[o], rs_[o], cs_)
    _t = time.perf_counter(); STATS["hs_basis_out"] = STATS.get("hs_basis_out", 0.0) + _t - _t0; _t0 = _t
    STATS["simplex_iters"] = STATS.get("simplex_iters", 0) + int(h.getInfo().simplex_iteration_count)
    STATS.setdefault("iters_per_lp", []).append((int(used_warm), int(h.getInfo().simplex_iteration_count), round(time.perf_counter() - _t0, 3)))
    return x


class LazyProblem(T.Problem):
    def __init__(self, knots, caps, tool=None):
        super().__init__(knots, caps, None)
        self.tool = tool
        npt = len(self.pk)
        if tool is not None:
            K, f = self.pk, self.pf
            sp, seg = self.s[K] + f * self.ds[K], self.P.seg(self.s[K] + 0.5 * self.ds[K])
            _, _, _, self.vb_tool = T.tool_channels(self.P, tool, sp, seg)       # exact point / angular speed bound on b
            self.P1, self.P2, self.P3, _ = point_derivs(self.P, tool, sp, seg)   # (npt, npts, 3)
            self.LA, self.LJ = np.full(npt, float(tool["lim"]["A"])), tool["lim"]["J"]
            if tool.get("acap") is not None:                                   # accel cap by path zone (a group's own accel)
                self.LA = np.minimum(self.LA, np.asarray(tool["acap"](sp), float))
            self._static()
        self.A_full, self.b_full = self.A_static, self.b_static
        self.nfix = self.A_full.shape[0] - 2 * self.nj * npt          # velocity + b >= 0 rows: always in
        self.keep_s = np.zeros(self.A_full.shape[0], bool)
        self.keep_s[:self.nfix] = True
        self.keep_j = np.zeros(2 * self.nj * npt, bool)                # joint jerk rows, order (joint, sign, point)
        self.acc, self.jrk = [], []                                     # tool cut pools
        self.nlp = 0

    # ── joint jerk rows: coefficients on b_K, al_K, al_K+1 and rhs, flat (joint, sign, point)
    def jerk_rows(self, b_pts):
        q1, q2, q3 = self.q1.T, self.q2.T, self.q3.T
        J = self.J[:, None]
        lin = 0.5 * J * b_pts ** -1.5
        sg = np.array([1.0, -1.0])[None, :, None]
        cB = sg * q3[:, None] + lin[:, None]
        cA = sg * (q3 * self.cb_a + 3 * q2 * self.ca_a - q1 * self.cm)[:, None] + (lin * self.cb_a)[:, None]
        cA2 = sg * (q3 * self.cb_a2 + 3 * q2 * self.ca_a2 + q1 * self.cm)[:, None] + (lin * self.cb_a2)[:, None]
        rhs = np.broadcast_to((1.5 * J * b_pts ** -0.5)[:, None], cB.shape)
        return cB.ravel(), cA.ravel(), cA2.ravel(), np.ascontiguousarray(rhs).ravel()

    def _jvals(self, x, jr):
        nb, K = self.N + 1, self.pk
        p = np.tile(np.arange(len(K)), 2 * self.nj)
        cB, cA, cA2, _ = jr
        return cB * x[K[p]] + cA * x[nb + K[p]] + cA2 * x[nb + K[p] + 1]

    # ── tool vectors at the collocation points
    def _vectors(self, x):
        nb, K = self.N + 1, self.pk
        b, al = x[:nb], x[nb:2 * nb]
        bp = b[K] + self.cb_a * al[K] + self.cb_a2 * al[K + 1]
        ap = self.ca_a * al[K] + self.ca_a2 * al[K + 1]
        dp = self.cm * (al[K + 1] - al[K])
        av = self.P2 * bp[:, None, None] + self.P1 * ap[:, None, None]
        jv = self.P3 * bp[:, None, None] + 3 * self.P2 * ap[:, None, None] + self.P1 * dp[:, None, None]
        return bp, av, jv

    def tool_ratios(self, x, b_lin):
        """Per (collocation point, hull point): |a| / A and |j| / tangent(J b^-1/2 at b_lin)."""
        bp, av, jv = self._vectors(x)
        ra = np.linalg.norm(av, axis=2) / self.LA[:, None]
        rhs = 1.5 * self.LJ * b_lin ** -0.5 - 0.5 * self.LJ * b_lin ** -1.5 * bp
        nj = np.linalg.norm(jv, axis=2)
        with np.errstate(divide="ignore", invalid="ignore"):
            rj = np.where(rhs[:, None] > 0, nj / rhs[:, None], np.where(nj > 0, np.inf, 0.0))
        return ra, rj, av, jv

    def _cut(self, pool, isj, p, pt, u):
        c1, c2 = float(u @ self.P1[p, pt]), float(u @ self.P2[p, pt])
        pool.append((p, c1, c2, float(u @ self.P3[p, pt])) if isj else (p, c1, c2))

    def tool_cuts(self, x, b_lin, force=False):
        """Cut the worst hull point at every collocation point that is over
        (force: at every collocation point). -> number of cuts added."""
        ra, rj, av, jv = self.tool_ratios(x, b_lin)
        new = 0
        for r, vec, pool, isj in ((ra, av, self.acc, False), (rj, jv, self.jrk, True)):
            top = r.argmax(axis=1)
            rt = r[np.arange(len(top)), top]
            sel = np.arange(len(top)) if force else np.flatnonzero(rt > 1 + TOL_ROW)
            for p in sel:
                pt = top[p]
                n = np.linalg.norm(vec[p, pt])
                if n > 0:
                    self._cut(pool, isj, p, pt, vec[p, pt] / n)
                    new += 1
        return new

    def seed_frames(self, x):
        """+-tangent, +-curvature normal (+-binormal for jerk) of the worst
        point per collocation point: an outer box of each norm ball."""
        _, av, jv = self._vectors(x)
        for vec, pool, isj in ((av, self.acc, False), (jv, self.jrk, True)):
            top = np.linalg.norm(vec, axis=2).argmax(axis=1)
            for p, pt in enumerate(top):
                t = self.P1[p, pt] / np.linalg.norm(self.P1[p, pt])
                n = self.P2[p, pt] - (self.P2[p, pt] @ t) * t
                nn = np.linalg.norm(n)
                us = [t, -t] if "t" in SEED_SET else []
                if nn > 1e-9 * np.linalg.norm(self.P2[p, pt]) + 1e-15:
                    n = n / nn
                    us += ([n, -n] if "n" in SEED_SET else []) + ([np.cross(t, n), -np.cross(t, n)] if isj and "b" in SEED_SET else [])
                for u in us:
                    self._cut(pool, isj, p, pt, u)

    # ── joint rows: which are in the LP
    def joint_rows_near(self, x, b_lin, thr):
        """Add the joint rows whose ratio at x (jerk: vs the tangent at b_lin) is above thr. -> count."""
        bs = self.b_full
        with np.errstate(divide="ignore", invalid="ignore"):
            rs = (self.A_full @ x[:self.A_full.shape[1]]) / np.where(bs > 0, bs, np.inf)
        add_s = (rs > thr) & ~self.keep_s
        jr = self.jerk_rows(b_lin)
        rj = self._jvals(x, jr) / jr[3]
        add_j = (rj > thr) & ~self.keep_j
        self.keep_s |= add_s
        self.keep_j |= add_j
        return int(add_s.sum() + add_j.sum())

    def lin_lambda(self, x, y, b_lin):
        """Largest lam in [0, 1] keeping every joint row (static and jerk
        tangents at b_lin) within TOL_ROW on x + lam (y - x)."""
        lam = 1.0
        A, bs = self.A_full, self.b_full
        n = A.shape[1]
        ax, ay = A @ x[:n] - bs, A @ y[:n] - bs
        tol = TOL_ROW * np.maximum(np.abs(bs), 1e-12)
        jr = self.jerk_rows(b_lin)
        jx, jy = self._jvals(x, jr) - jr[3], self._jvals(y, jr) - jr[3]
        tj = TOL_ROW * jr[3]
        for gx, gy, t in ((ax, ay, tol), (jx, jy, tj)):
            m = gy > t
            if np.any(m):
                d = gy[m] - gx[m]
                lam = min(lam, float(np.min(np.clip((t[m] - gx[m]) / d, 0.0, 1.0))))
        return lam

    # ── one LP
    def lp_once(self, b_nodes, b_pts, where):
        N, nb, K = self.N, self.N + 1, self.pk
        npt, nz = len(K), N - 1
        nv = 2 * nb + nz
        rows, cols, vals, rhs = [], [], [], []
        r0 = 0
        cB, cA, cA2, jr = self.jerk_rows(b_pts)                          # joint jerk tangents, kept rows only
        idx = np.flatnonzero(self.keep_j)
        keys = [KB * 1 + idx]
        if len(idx):
            p = idx % npt
            rr = np.arange(len(idx))
            rows += [rr, rr, rr]
            cols += [K[p], nb + K[p], nb + K[p] + 1]
            vals += [cB[idx], cA[idx], cA2[idx]]
            rhs.append(jr[idx])
            r0 = len(idx)
        if self.tool is not None:
            if self.acc:                                                  # tool accel cuts
                keys.append(KB * 2 + np.arange(len(self.acc)))
                p, c1, c2 = (np.array(v) for v in zip(*self.acc))
                p = p.astype(int)
                rr = r0 + np.arange(len(p))
                rows += [rr, rr, rr]
                cols += [K[p], nb + K[p], nb + K[p] + 1]
                vals += [c2, c2 * self.cb_a[p] + c1 * self.ca_a[p], c2 * self.cb_a2[p] + c1 * self.ca_a2[p]]
                rhs.append(self.LA[p])
                r0 += len(p)
            if self.jrk:                                                  # tool jerk cuts (tangent at b_pts)
                keys.append(KB * 3 + np.arange(len(self.jrk)))
                p, c1, c2, c3 = (np.array(v) for v in zip(*self.jrk))
                p = p.astype(int)
                lin = 0.5 * self.LJ * b_pts[p] ** -1.5
                rr = r0 + np.arange(len(p))
                rows += [rr, rr, rr]
                cols += [K[p], nb + K[p], nb + K[p] + 1]
                vals += [c3 + lin,
                         c3 * self.cb_a[p] + 3 * c2 * self.ca_a[p] - c1 * self.cm[p] + lin * self.cb_a[p],
                         c3 * self.cb_a2[p] + 3 * c2 * self.ca_a2[p] + c1 * self.cm[p] + lin * self.cb_a2[p]]
                rhs.append(1.5 * self.LJ * b_pts[p] ** -0.5)
                r0 += len(p)
        nodes = np.arange(1, N)
        cn, bn = self.c[nodes], b_nodes[nodes]
        for fi, f in enumerate(CUTS):                                     # epigraph of the time
            keys.append(KB * 4 + fi * 100_000 + np.arange(nz))      # nz < 100k, 12 levels < KB
            b0 = f * bn
            rr = r0 + np.arange(nz)
            rows += [rr, rr]
            cols += [nodes, 2 * nb + np.arange(nz)]
            vals += [-0.5 * cn * b0 ** -1.5, -np.ones(nz)]
            rhs.append(-1.5 * cn * b0 ** -0.5)
            r0 += nz
        dyn = sparse.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(r0, nv))
        As = self.A_full[self.keep_s]
        A_ub = sparse.vstack([sparse.hstack([As, sparse.csr_matrix((As.shape[0], nz))]), dyn]).tocsr()
        A_eq = sparse.hstack([self.A_eq, sparse.csr_matrix((self.A_eq.shape[0], nz))]).tocsr()
        b_ub = np.concatenate([self.b_full[self.keep_s]] + rhs)
        bref = float(bn.max())
        tref = float(np.sum(cn / np.sqrt(bn)))
        scl = np.concatenate([np.full(nb, bref), np.full(nb, bref / self.D), np.full(nz, tref / nz)])
        Sd = sparse.diags(scl)
        bounds = [(None if lo is None else lo / sc, None if hi is None else hi / sc)
                  for (lo, hi), sc in zip(self.bounds + [(0.0, None)] * nz, scl)]
        A_ub = (A_ub @ Sd).tocsr()
        if ROW_SCALE:                       # every row to unit max coefficient (cuts / tangents span ~1e11 on tiny moves)
            rmax = np.maximum(abs(A_ub).max(axis=1).toarray().ravel(), 1e-300)
            A_ub = sparse.diags(1.0 / rmax) @ A_ub
            b_ub = b_ub / rmax
        cost = np.concatenate([np.zeros(2 * nb), np.ones(nz)]) * scl
        A_eq_s = (A_eq @ Sd).tocsr()
        STATS["rows_last"] = A_ub.shape[0]
        STATS.setdefault("lp_shapes", []).append((A_ub.shape[0], A_ub.shape[1], int(A_ub.nnz)))
        self.nlp += 1
        if LP_BACKEND == "scipy":
            res = linprog(cost, A_ub=A_ub, b_ub=b_ub, A_eq=A_eq_s, b_eq=self.b_eq,
                          bounds=bounds, method=LP_METHOD, options={"time_limit": LP_TIME_LIMIT, **LP_OPTS})
            if res.status != 0:
                raise PlanFailure(f"lp at {where}: {res.message}")
            return res.x[:2 * nb] * scl[:2 * nb]
        self._lp_scl = scl
        rkeys = np.concatenate([KB * 0 + np.flatnonzero(self.keep_s)] + keys + [KB * 5 + np.arange(A_eq_s.shape[0])])
        x = hs_solve(self, cost, A_ub, b_ub, A_eq_s, self.b_eq, bounds, rkeys, warm=(LP_BACKEND == "highspy_warm"), where=where)
        return x[:2 * nb] * scl[:2 * nb]

    # ── exact feasibility of x itself (true jerk: tangent at its own b)
    def exact_worst(self, x):
        """-> (worst linear-type ratio (v, a: scale ~c), worst jerk ratio (~c^1.5))."""
        bs = self.b_full
        with np.errstate(divide="ignore", invalid="ignore"):
            rs = (self.A_full @ x[:self.A_full.shape[1]]) / np.where(bs > 0, bs, np.inf)
        bp = self.b_points(x)
        jr = self.jerk_rows(bp)
        rj = (self._jvals(x, jr) - 0.5 * self.J.repeat(2 * len(self.pk)) * bp[np.tile(np.arange(len(self.pk)), 2 * self.nj)] ** -0.5) \
            / (self.J.repeat(2 * len(self.pk)) * bp[np.tile(np.arange(len(self.pk)), 2 * self.nj)] ** -0.5)
        lin, jer = float(np.max(rs)), float(np.max(rj))
        if self.tool is not None:
            ra, rt, _, _ = self.tool_ratios(x, bp)
            lin, jer = max(lin, float(ra.max())), max(jer, float(rt.max()))
        return lin, jer


def start_alpha(prob, b):
    """Node alpha for a b-only profile (the mean of the two interval slopes)."""
    ali = np.diff(b) / (2 * prob.ds)
    return np.concatenate([[0.0], 0.5 * (ali[:-1] + ali[1:]), [0.0]])


def va_start(prob):
    """tmj_tool.va_start: v/a-only time-optimal, x START_SCALE; joints +
    exact tool speed (the tool accel is left to the cuts)."""
    N, nb, ds = prob.N, prob.N + 1, prob.ds
    _, q1, q2, _ = prob.P.ev(prob.s)
    q1, q2 = q1[:, prob.active], q2[:, prob.active]
    with np.errstate(divide="ignore"):
        ub = np.min(np.where(q1 != 0.0, prob.V ** 2 / q1 ** 2, np.inf), axis=1)
    if prob.tool is not None:
        ub = np.minimum(ub, T.tool_channels(prob.P, prob.tool, prob.s)[3])
    rows, cols, vals, rhs = [], [], [], []
    r = 0
    for side in (-1, 0):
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
    bounds = ([(0.0, 0.0)] + [(0.0, float(u) if np.isfinite(u) else None) for u in ub[1:N]] + [(0.0, 0.0)]
              + [(None, None)] * N)
    res = linprog(np.concatenate([-np.ones(nb), np.zeros(N)]), A_ub=A_ub, b_ub=np.concatenate(rhs),
                  A_eq=A_eq, b_eq=np.zeros(N), bounds=bounds, method="highs")
    prob.nlp += 1
    if res.status != 0:
        raise PlanFailure(f"lp for the v/a start: {res.message}")
    b = np.maximum(res.x[:nb], 0.0)
    if np.any(b[1:N] <= 0.0):
        raise PlanFailure(f"v/a start: zero path speed at interior node s={prob.s[1 + int(np.argmin(b[1:N]))]:.6g}")
    K, f = prob.pk, prob.pf
    return START_SCALE * b, START_SCALE * (b[K] + f * (b[K + 1] - b[K]))


def golden(f, hi, steps):
    lo, g = 0.0, (math.sqrt(5) - 1) / 2
    c1, c2 = hi - g * (hi - lo), lo + g * (hi - lo)
    f1, f2 = f(c1), f(c2)
    for _ in range(steps):
        if f1 < f2:
            hi, c2, f2 = c2, c1, f1
            c1 = hi - g * (hi - lo)
            f1 = f(c1)
        else:
            lo, c1, f1 = c1, c2, f2
            c2 = lo + g * (hi - lo)
            f2 = f(c2)
    return 0.5 * (lo + hi)


def iterate(prob, start):
    nb = prob.N + 1
    log = STATS.setdefault("log", [])
    b_nodes, b_pts = start
    xs0 = np.concatenate([b_nodes, start_alpha(prob, b_nodes)]) / START_SCALE    # the v/a optimum itself
    prob.joint_rows_near(xs0, b_pts / START_SCALE, KEEP)
    if prob.tool is not None:
        prob.tool_cuts(xs0, b_pts / START_SCALE, force=True)
        if SEED_FRAMES:
            prob.seed_frames(xs0)
    prob._x_crash = xs0                                                    # highspy_warm + HS_CRASH: the first LP's basis
    # first LP: re-solve (cheap, lazy rows) until its answer needs little scaling
    for rnd in range(FIRST_ROUNDS):
        y = prob.lp_once(b_nodes, b_pts, "the v/a start")
        # onto the exact limits: v, a and tool a scale with c, jerk with c^1.5
        lin, jer = prob.exact_worst(y)
        c = min(1.0, 1.0 / max(lin, 1e-300), max(jer, 1e-300) ** (-2.0 / 3.0))
        new = prob.joint_rows_near(y, b_pts, 1 + TOL_ROW)
        if prob.tool is not None:
            new += prob.tool_cuts(y, b_pts)
        log.append(("first", rnd, round(c, 4), new, STATS["rows_last"]))
        if c >= FIRST_C or new == 0:
            break
    x = c * y
    Tc = prob.time_model(x[:nb])
    lps = 1
    log.append(("start", round(c, 4), round(Tc, 4), STATS["rows_last"]))
    while lps < T.MAX_LPS:
        bp = prob.b_points(x)
        if np.any(x[1:prob.N] <= 0.0) or np.any(bp <= 0.0):
            raise PlanFailure(f"iterate {lps}: zero path speed inside the path")
        prob.joint_rows_near(x, bp, KEEP)
        y = prob.lp_once(x[:nb], bp, f"iteration {lps}")
        lps += 1
        lam_lin = prob.lin_lambda(x, y, bp)
        new = prob.joint_rows_near(y, bp, 1 + TOL_ROW)                   # rows y broke
        hi = lam_lin
        if prob.tool is not None:
            new += prob.tool_cuts(y, bp)
            def ok(lam):
                ra, rj, _, _ = prob.tool_ratios(x + lam * (y - x), bp)
                return max(ra.max(), rj.max()) <= 1 + TOL_ROW
            if not ok(hi):
                lo = 0.0
                for _ in range(BISECT):
                    mid = 0.5 * (lo + hi)
                    lo, hi = (mid, hi) if ok(mid) else (lo, mid)
                hi = lo
        lmax = hi
        f = lambda lam: prob.time_model((x + lam * (y - x))[:nb])
        lam = golden(f, lmax, T.GOLDEN_STEPS) if lmax > 0 else 0.0
        lam = lmax if f(lmax) <= f(lam) else lam
        xn = x + lam * (y - x)
        Tn = prob.time_model(xn[:nb])
        gain = 0.0
        if Tn < Tc:
            gain = (Tc - Tn) / Tn
            x, Tc = xn, Tn
        log.append((lps, new, round(lmax, 3), round(lam, 3), round(Tc, 4), STATS["rows_last"]))
        if new == 0 and gain < TOL_FD:
            break
    return x, lps


def plan(knots, caps, dt=0.01, tool=None):
    t0 = time.perf_counter()
    lps = 0
    STATS.clear()
    try:
        knots, caps = T.check_input(knots, caps, dt)
        prob = LazyProblem(knots, caps, tool)
        t1 = time.perf_counter()
        start = va_start(prob)
        t2 = time.perf_counter()
        x, lps = iterate(prob, start)
        t3 = time.perf_counter()
        q, w, k, tr, binds, rounds = T.finish(prob, x, dt)
        t4 = time.perf_counter()
        STATS.update(setup=round(t1 - t0, 3), start=round(t2 - t1, 3), iterate=round(t3 - t2, 3), finish=round(t4 - t3, 3),
                     lp_solves=prob.nlp, joint_rows=int(prob.keep_s[prob.nfix:].sum() + prob.keep_j.sum()),
                     joint_rows_all=int(len(prob.keep_s) - prob.nfix + len(prob.keep_j)),
                     cuts=(len(prob.acc), len(prob.jrk)), k=round(k, 5))
    except PlanFailure as f:
        return Result(status=str(f), iterations=lps, solve_ms=(time.perf_counter() - t0) * 1e3)
    return Result(status="ok", samples=q, duration=T.validate.executed_duration(len(q), dt), iterations=lps,
                  ratios=w, solve_ms=(time.perf_counter() - t0) * 1e3, time_scale=k,
                  tool_ratios=tr if tool is not None else np.zeros(4), binds=binds, finish_rounds=rounds)
