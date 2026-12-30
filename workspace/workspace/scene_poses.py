"""Where every solid of the scene stands in the world — the one owner.

The viewer poses the scene 60 times a second and the planner poses it before
every check, on one tree that may hold thousands of solids. Both ask here.

THE RULE. The attach graph (each solid's ``parent`` and ``local["T"]``) is the
truth, and ``update()`` reads all of it, every time. Nothing announces that it
moved something, so nothing can forget to: a recipe, a component, a project's
own code may attach a solid from any thread, and the next pass sees it. What
makes that cheap is HOW it is read:

- attaching never edits a transform, it puts a new one in its place, so
  "the same object as last time" means "unchanged";
- the world transforms are recomputed for every solid, but as arrays, one
  matrix product per level of the tree instead of one per solid.

``solid._world_T`` stays the published result (the core and the tests read
it). ``dorna2`` empties it when it attaches a solid; ``update()`` puts back
whatever is not the transform it published.

Callers hold ``Workspace._scene_lock``.
"""
from operator import is_not

import numpy as np


def abc_of(R):
    """``dorna2.pose.rmat_to_abc`` for many rotations at once: (k, 3, 3) ->
    (k, 3), axis times angle in degrees. Same steps, same conventions."""
    U, _, Vt = np.linalg.svd(R)
    U[np.linalg.det(U @ Vt) < 0, :, -1] *= -1
    R = U @ Vt
    theta = np.arccos(np.clip((np.trace(R, axis1=1, axis2=2) - 1.0) / 2.0, -1.0, 1.0))
    axis = np.stack([R[:, 2, 1] - R[:, 1, 2], R[:, 0, 2] - R[:, 2, 0], R[:, 1, 0] - R[:, 0, 1]], axis=1)
    half = np.abs(theta - np.pi) < 1e-6
    if half.any():      # 180 deg: the axis is the largest column of (R + I) / 2
        S = (R[half] + R[half].transpose(0, 2, 1)) / 4.0 + np.eye(3) / 2.0
        axis[half] = S[np.arange(len(S)), :, np.argmax(np.einsum("kii->ki", S), axis=1)]
    n = np.linalg.norm(axis, axis=1)
    still = (theta < 1e-12) | (n < 1e-12)
    n[still] = 1.0
    out = axis / n[:, None] * np.degrees(theta)[:, None]
    out[still] = 0.0
    return out


def rmat_of(abc):
    """``dorna2.pose.abc_to_rmat`` for many at once: (k, 3) -> (k, 3, 3)."""
    deg = np.linalg.norm(abc, axis=1)
    still = deg < 1e-12
    u = abc / np.where(still, 1.0, deg)[:, None]
    ct, st = np.cos(np.radians(deg)), np.sin(np.radians(deg))
    x, y, z = u.T
    K = np.zeros((len(abc), 3, 3))
    K[:, 0, 1], K[:, 0, 2], K[:, 1, 2] = -z, y, -x
    K[:, 1, 0], K[:, 2, 0], K[:, 2, 1] = z, -y, x
    R = ct[:, None, None] * np.eye(3) + (1.0 - ct)[:, None, None] * (u[:, :, None] * u[:, None, :]) + st[:, None, None] * K
    R[still] = np.eye(3)
    return R


def poses_in(frames, local):
    """Where ``local`` poses stand, each in its own frame: k 4x4 and k
    [x, y, z, a, b, c] -> k lists [x, y, z, a, b, c]."""
    frames, local = np.asarray(frames, dtype=float), np.asarray(local, dtype=float)
    R, p = frames[:, :3, :3], frames[:, :3, 3]
    xyz = p + (R @ local[:, :3, None])[:, :, 0]
    return np.concatenate([xyz, abc_of(R @ rmat_of(local[:, 3:]))], axis=1).tolist()


class ScenePoses:
    def __init__(self, components):
        self._components = components       # the workspace's live dict
        self._names, self._comps, self._movers = [], [], []
        self._solids, self._parents = [], []
        self._local, self._world = [], []   # per row: the transforms last read / published
        self._levels = []                   # [(rows, their parents' rows)], from the roots down
        self._L = self._W = np.empty((0, 4, 4))
        self.keys = []                      # per row: "component_solid", the viewer's name
        self._pose = []                     # per row: [x, y, z, a, b, c]
        self._pose_old = np.empty(0, bool)  # per row: _pose is behind _W
        self._rev = np.empty(0, int)        # per row: the pass that last moved it
        self.rev = 0                        # this pass

    # ── one pass ──────────────────────────────────────────────────────
    def update(self):
        """Read the attach graph and bring every world transform up to date."""
        names, comps = list(self._components), list(self._components.values())
        members = names != self._names or any(map(is_not, comps, self._comps))
        if members:
            self._movers = [c for c in comps if hasattr(c, "update_pose")]
        for c in self._movers:              # robot, rail, shaker: attach at the live joints
            c.update_pose()

        solids = [s for c in comps for s in c.assembly.values()]
        parents = [s.parent["parent_solid"] for s in solids]
        local = [s.local["T"] for s in solids]
        self.rev += 1

        if members or len(solids) != len(self._solids) or any(map(is_not, solids, self._solids)):
            self._set_members(names, comps, solids)
            self._set_tree(parents)
        elif any(map(is_not, parents, self._parents)):
            self._set_tree(parents)

        new = [i for i, moved in enumerate(map(is_not, local, self._local)) if moved]
        if new:
            self._L[new] = [local[i] for i in new]
        self._local = local

        W = self._W.copy()                  # an adrift row keeps the place it had
        for rows, above in self._levels:
            W[rows] = self._L[rows] if above is None else W[above] @ self._L[rows]
        moved = (W != self._W).any(axis=(1, 2))
        self._W = W
        self._rev[moved] = self.rev
        self._pose_old |= moved
        for i in np.flatnonzero(moved):
            self._world[i] = W[i].copy()    # its own array: a view would keep all of W alive
        for s, T in zip(solids, self._world):
            if s._world_T is not T:
                s._world_T = T

    def changed(self, since=0):
        """``{key: [x, y, z, a, b, c]}`` of the solids that moved after pass
        ``since`` (0: every solid), as of the last ``update()``."""
        rows = np.flatnonzero(self._rev > since)
        old = rows[self._pose_old[rows]]
        if len(old):
            xyzabc = np.concatenate([self._W[old, :3, 3], abc_of(self._W[old, :3, :3])], axis=1)
            for i, p in zip(old, xyzabc.tolist()):
                self._pose[i] = p
            self._pose_old[old] = False
        return {self.keys[i]: self._pose[i] for i in rows}

    # ── the tree's shape: only when a solid comes, goes or changes parent ──
    def _set_members(self, names, comps, solids):
        """A row per solid; a solid that was here keeps what is known of it."""
        was = {id(s): i for i, s in enumerate(self._solids)}
        kept = [was.get(id(s), -1) for s in solids]
        here = [i for i, k in enumerate(kept) if k >= 0]
        from_ = [kept[i] for i in here]
        n = len(solids)
        L = np.array([s.local["T"] for s in solids], dtype=float).reshape(n, 4, 4)
        W, rev = L.copy(), np.full(n, self.rev)
        W[here], rev[here] = self._W[from_], self._rev[from_]
        old = np.ones(n, bool)
        old[here] = self._pose_old[from_]
        self._world = [W[i].copy() if k < 0 else self._world[k] for i, k in enumerate(kept)]
        self._pose = [None if k < 0 else self._pose[k] for k in kept]
        self._local = [s.local["T"] for s in solids]
        self._L, self._W, self._rev, self._pose_old = L, W, rev, old
        self._names, self._comps, self._solids = names, comps, solids
        self.keys = [f"{name}_{solid}" for name, c in zip(names, comps) for solid in c.assembly]

    def _set_tree(self, parents):
        """The rows level by level, so that a parent is always done first.
        A solid under one that is not in the scene (its rack was removed)
        is in no level: it stays where it was."""
        self._parents = parents
        row = {id(s): i for i, s in enumerate(self._solids)}
        kids, level = {}, []
        for i, p in enumerate(parents):
            if p is None:
                level.append(i)
            elif id(p) in row:
                kids.setdefault(row[id(p)], []).append(i)
        self._levels = [(np.array(level, int), None)]
        while level:
            above = [i for i in level for _ in kids.get(i, ())]
            level = [k for i in level for k in kids.get(i, ())]
            if level:
                self._levels.append((np.array(level, int), np.array(above, int)))
