from copy import deepcopy
from mergedeep import merge
from workspace.components.factory import register
from workspace.components.inspection.inspection import Inspection


@register("inspection_oak_w")
class InspectionOakW(Inspection):
    """Luxonis OAK-1 W (USB, Sony IMX378 12 MP, wide lens) on its bar
    clamp, looking down: the overhead camera. It hangs under a camera
    frame's bar — attached in the scene to the frame's ``mount`` anchor
    by its ``hole_0``; more cameras on one bar = the same anchor with an
    x ``offset``.

    Frame (mm), measured off inspection_oak_w.glb (the 4 ft frame's STEP,
    camera + clamp split out): origin = ``hole_0`` = the clamp's seat on
    the bar underside. The body (36 x 54.5 x 27.8) hangs below it:
    x -18.7..17.3, y -22.1..32.4, z -32.4..-4.6; the clamp wraps the bar
    up to z 30.4.

        hole_0   the clamp's seat on the bar (attach point)
        center   the body's centre
        lens     the lens, looking down: 180 deg about y, so its z axis
                 = -z and the image's x axis = -x (as the camera fit
                 finds it on the bench). The drawing value — where the
                 lens really is comes from the camera fit

    The driver type is the component's fact (the scene authors only
    server / serial_number): "oak", colour only (mode "bgr"), no stream
    dict = the full picture (4000 x 3000 JPEG, 30 fps); exposure and white balance stay
    on the camera's auto.
    """
    DEFAULTS = dict(
        anchors={"body": {"center": [-0.7, 5.15, -18.5, 0, 0, 0],
                          "lens": [0, 0, -28, 0, 180, 0],
                          "hole_0": [0, 0, 0, 0, 0, 0]}},
        collision_box={"body": [
            {"pose": [0, 2.5, -16.5, 0, 0, 0], "scale": [40, 56, 33], "padding_enabled": True},   # body + clamp below the bar
        ]},
        camera_cfg={"type": "oak", "mode": "bgr", "stream": None},
    )

    def __init__(self, name: str, cfg: dict, workspace, **kwargs):
        # prm
        prm = deepcopy(Inspection.DEFAULTS)  # default
        merge(prm, self.DEFAULTS)  # self
        merge(prm, cfg)  # cfg
        merge(prm, kwargs)  # kwargs

        # this camera only has hole_0 / center / lens — drop the base's extras (nothing is placed on it)
        for a in ("place", "hole_1", "hole_2", "hole_3"):
            prm["anchors"]["body"].pop(a, None)

        # type
        prm.setdefault("type", getattr(self.__class__, "_registered_type", prm.get("type")))

        # init
        super().__init__(name=name, workspace=workspace, **prm)
        self.slot = {"body": []}
