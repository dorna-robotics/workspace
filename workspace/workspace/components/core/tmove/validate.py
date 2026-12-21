"""Executor model and stream validator for tmove PVT samples.

Independent of the planner: it sees only the samples, dt and the caps.

Executor model: the firmware linearly interpolates the samples (tmove
spec section 4) and passes the result through two causal moving
averages, each dt wide (the simplest spec section 8 follower: it only
lags and rounds, never leads, never exceeds the sample-implied speed).
Linear interpolation is a sum of hat functions (B-spline order 1);
each dt-wide box convolution raises the order by one, so the executed
motion is exactly the uniform cubic B-spline of the samples, delayed
by dt. Its derivatives follow from the samples alone:

    velocity : quadratic B-spline of first differences / dt
               -> |v| <= max |d1| / dt  (bound, reached on constant runs)
    accel    : piecewise-linear interpolation of second differences / dt^2
               -> max |a| = max |d2| / dt^2  (exact)
    jerk     : piecewise-constant third differences / dt^3
               -> max |j| = max |d3| / dt^3  (exact)

The robot rests before the first and after the last sample, so the
stream is padded with PAD copies of each end sample; PAD = 3 covers the
cubic B-spline support. The motion settles 2 dt after the last sample.
"""
import numpy as np

PAD = 3


def executed_ratios(samples, dt, caps):
    """samples (n, 8), dt (s), caps (8, 3) of [v, a, j].
    -> (8, 3) per-joint peak / cap of the executed motion. A joint that
    never moves has ratio 0 whatever its cap."""
    q = np.asarray(samples, float)
    caps = np.asarray(caps, float)
    Q = np.vstack([np.repeat(q[:1], PAD, axis=0), q, np.repeat(q[-1:], PAD, axis=0)])
    peaks = np.stack([np.abs(np.diff(Q, n, axis=0)).max(axis=0) / dt ** n for n in (1, 2, 3)], axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(peaks == 0.0, 0.0, peaks / caps)


def executed_duration(n_samples, dt):
    """Motion time from start to settle: the stream's span plus the
    filter's 2 dt tail."""
    return (n_samples - 1 + 2) * dt
