"""tmove: a planned path played as ONE pre-timed joint trajectory.

    shape.corner_rule   the path: the fold's corner polyline, every sharp
                        corner replaced by one degree-5 curve inside the
                        corner's blend radius
    tool.carried        the points the tool limits are held on (the
                        outline of everything riding the flange)
    tmj_lazy.plan       the timing: jerk-limited, time-optimal, inside the
                        per-joint v/a/j caps AND the tool v/a/j limits on
                        every carried point, validated on the executed
                        stream (tmj_tool.py, validate.py)
    follower.curve      what the controller executes from the samples
                        (firmware >= 311) — the simulator plays the same

Wire format (firmware >= 311), one message per move:
    {"cmd": "tmove", "id": .., "dt": 0.01, "stop_t": 0.3,
     "samples": [[j0..j7], ...]}

This file imports nothing: core.py takes follower (numpy only) at import
time and the planner (scipy) on the first tmove.
"""
