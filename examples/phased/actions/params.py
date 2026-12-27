"""Every tunable number of the protocol, in one place (project-guide §1
"Where a number lives"): dwells, motion settings that several actions
share, the scheduler's duration estimates. Read as ``P.<NAME>``; no
number is typed in an ``execute()``.

How ONE action does its station visit stays on that action, as a class
attribute (phase_2.py ``Load.PLACE_PRM``)."""

# ── Dwells (seconds) ─────────────────────────────────────────────────
SHAKE_S = 30    # one mechanical cycle — a real protocol shakes minutes

# ── Tube handling (the recipes' place / pick arguments) ──────────────
# Set down in the rack and on the balance: let go 4 mm above the seat,
# so the tube never jams against it.
TUBE_PLACE_PRM = dict(gravity_offset=4, soft_approach=True)
TUBE_PICK_PRM  = dict(soft_approach=True)

# ── The scheduler's duration estimates (seconds) ─────────────────────
T_BOOKEND = 5     # Start, Park
T_PICK    = 10
T_PLACE   = 10
T_WEIGH   = 3
T_CARRY   = 20    # a pick and a place in one action (the shaker's load and unload)
