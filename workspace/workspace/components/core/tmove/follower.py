"""What the controller does with tmove samples (firmware >= 311).

The follower is the uniform cubic B-spline of the samples, indices
clamped at both ends: it starts on samples[0], ends on samples[-1],
takes (n + 1) * dt seconds, and never leaves the samples' range. The
planner validates its limits on this curve (validate.py), the simulator
plays it, and the collision gate samples it — checked = executed.
"""
import numpy as np


def duration(n_samples, dt):
    """Seconds from the start of the motion to rest."""
    return (int(n_samples) + 1) * float(dt)


def curve(samples, dt, step):
    """Positions every ``step`` seconds from the start of the motion,
    as an (m, joints) array. The last row is the end of the motion
    (samples[-1])."""
    P = np.asarray(samples, float)
    n = len(P)
    T = duration(n, dt)
    ts = np.minimum(np.arange(0.0, T + step, step), T)
    k = np.minimum(np.floor(ts / dt).astype(int), n)
    u = (ts / dt - k)[:, None]
    g = lambda i: P[np.clip(i, 0, n - 1)]
    return ((1 - u) ** 3 * g(k - 2) + (3 * u ** 3 - 6 * u ** 2 + 4) * g(k - 1)
            + (-3 * u ** 3 + 3 * u ** 2 + 3 * u + 1) * g(k) + u ** 3 * g(k + 1)) / 6.0
