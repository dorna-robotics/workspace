"""SP20 65 mm pipettor, using the SP28's device and tool interfaces.

Mesh: static/CAD/pipettor_sp20_65mm.glb (+ .glb.bin), exported from Fusion
"Pipettor_SDP20" (mount face at z=0, tip toward +z; tool changer hidden).
Measured in millimetres:
housing bounds (-31.75, -21.5, 0) to (21.5, 21.5, 130.5);
tip axis (10.75, 0), shoulder z=183.8, end z=195.2.
"""

from copy import deepcopy

from workspace.components.factory import register
from workspace.components.pipettor.pipettor_sp28_40mm import PipettorSP2840mm


@register("pipettor_sp20_65mm")
class PipettorSP2065mm(PipettorSP2840mm):
    # register() preserves an inherited type attribute, so override it here.
    _registered_type = "pipettor_sp20_65mm"

    DEFAULTS = deepcopy(PipettorSP2840mm.DEFAULTS)
    DEFAULTS["anchors"] = {
        "body": {
            "center": [0, 0, 0, 0, 0, 0],
            "tcp": [10.75, 0, 183.8, 0, 0, 0],
            "tip": [10.75, 0, 195.2, 0, 0, 0],
        }
    }
    DEFAULTS["collision_box"] = {
        "body": [
            # Housing, including its side projection.
            {"pose": [-5.125, 0, 65.25, 0, 0, 0],
             "scale": [53.25, 43, 130.5]},
            # Slender tip from the housing's end to the distal face.
            {"pose": [10.75, 0, 162.85, 0, 0, 0],
             "scale": [8, 8, 64.7]},
        ]
    }
