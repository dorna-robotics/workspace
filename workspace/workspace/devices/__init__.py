"""Device integration — workspace-side glue plus producer infrastructure.

The producer-side primitives (``MQTTDeviceAdapter``, ``Device``
protocol, etc.) live in the standalone ``dorna_devices``
package so device services (vision Pi, future printer / syringe Pis)
can install them without dragging in the full workspace orchestrator.
This module re-exports those names for back-compat — existing code
doing ``from workspace.devices import MQTTDeviceAdapter`` keeps
working.

# TODO(dorna_devices migration): once every external caller has been
# moved to ``from dorna_devices import …`` (vision_service, Pi
# services, recipe code), drop the re-exports and require imports
# from ``dorna_devices`` directly. Tracked for the next minor release.

What stays workspace-internal (still defined here, not in
``dorna_devices``):

  * ``MQTTOrchestrator`` — subscribes to the bus, tracks state, wires
    into :class:`workspace.runtime.Runtime` (workspace-specific).
  * ``DeviceComponent`` / ``component_device_ids`` /
    ``component_device_claim`` — recipe component contract.
  * ``attach_device`` / ``attach_sim_stub`` / ``DeviceAttachment`` —
    workspace-side wiring helpers that combine the adapter and the
    conflict detection into a single canonical attach point.

See ``docs/device-guide.md`` for the integration playbook.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Optional

from workspace.devices.orchestrator import (
    DeviceEntry,
    MQTTOrchestrator,
)
from workspace.devices.component_contract import (
    DeviceComponent,
    component_device_ids,
    component_device_claim,
)
# Re-export from dorna_devices so existing call sites keep working.
# New code should import directly from dorna_devices.
from dorna_devices import (
    MQTTDeviceAdapter,
    DevicePublisherConflict,
    detect_publisher_conflict,
    make_publisher_id,
)

__all__ = [
    "MQTTOrchestrator",
    "DeviceEntry",
    "MQTTDeviceAdapter",
    "DeviceComponent",
    "component_device_ids",
    "component_device_claim",
    "attach_device",
    "attach_sim_stub",
    "DeviceAttachment",
    "DevicePublisherConflict",
    "DeviceDown",
    "DeviceIdInUse",
    "attached_device_ids",
    "make_publisher_id",
]


log = logging.getLogger(__name__)


class _StubDevice:
    """Minimal Device-shaped object for sim-only bus entries.

    Used when the workspace needs to publish a SIM placeholder for a
    device whose real publisher is a separate daemon that isn't running
    (e.g. an authored-sim camera — the camera daemon doesn't open the
    USB device, so nobody else is on the bus for that id).

    Always reports ``state="ok"``. ``recover``/``release`` are no-ops
    that succeed, so the operator clicking "Recover" on a sim row
    just confirms it's already fine. ``on_state_change`` is a no-op
    sink — sim devices don't transition.
    """

    def __init__(self, device_id: str):
        self.id = device_id
        self.state = "ok"
        # Leave msg blank — the SIM pill in the panel already tells
        # the operator this is a sim entry, and a duplicate "simulation"
        # text next to it is just visual noise.
        self.msg = ""

    def on_state_change(self, _cb) -> None:  # noqa: D401
        return None

    def recover(self) -> bool:
        return True

    def release(self) -> None:
        return None


class DeviceIdInUse(RuntimeError):
    """A second attach of a device id this process already publishes.

    The bus's conflict check compares publisher ids, which are
    per-process — two components in ONE process with the same device id
    pass it, both publish to the same retained topics, and the panel
    shows one row for two devices with nothing in the log. Two
    components sharing an id is always a bug: either the id names the
    wire instead of the device (a multi-drop line — put the address in
    the id) or the scene declares one device twice.
    """

    def __init__(self, device_id: str, kind: str):
        self.device_id, self.kind = device_id, kind
        super().__init__(
            f"device id {device_id!r} is already attached in this process — two "
            f"components share it. An id names ONE device: on a shared line put "
            f"the address in the id (device-guide §9), otherwise fix the scene.")


# Every device id this process has attached and not closed. The guard
# behind DeviceIdInUse; DeviceAttachment.close() releases the entry.
_ATTACHED: dict[str, "DeviceAttachment"] = {}
_ATTACHED_LOCK = threading.Lock()


def _claim_device_id(device_id: str, kind: str, attachment: "DeviceAttachment") -> None:
    with _ATTACHED_LOCK:
        live = _ATTACHED.get(device_id)
        if live is not None and not live.closed:
            raise DeviceIdInUse(device_id, kind)
        _ATTACHED[device_id] = attachment
        attachment.device_id = device_id


def _release_device_id(attachment: "DeviceAttachment") -> None:
    did = getattr(attachment, "device_id", None)
    if not did:
        return
    with _ATTACHED_LOCK:
        if _ATTACHED.get(did) is attachment:
            del _ATTACHED[did]


def attached_device_ids() -> list[str]:
    """Every device id this process currently publishes — diagnostics."""
    with _ATTACHED_LOCK:
        return sorted(d for d, a in _ATTACHED.items() if not a.closed)


class DeviceDown(ConnectionError):
    """A device was asked to work and it is not ``ok``: its link is lost,
    or it does not answer. Raised by every device's operations (device-
    guide §5), so it is never mistaken for a result: a reading that is no
    good (no barcode in view, a pH that did not settle) is returned.

    A station sets its state first, then raises: ``raise DeviceDown(self)``.
    Uncaught, it pauses the run and names the device."""

    def __init__(self, device):
        self.device = device
        super().__init__(f"{device.id} is {device.state} ({device.msg})")


class DeviceAttachment:
    """Handle returned by :func:`attach_device`: the device's MQTT adapter
    and its claim on the device id.

    Nothing here reconnects a device. A lost link is found by the operation
    that uses it, which sets the device ``down``; it comes back when
    ``recover()`` is called — the Recover button (device-guide §5).
    """

    def __init__(self, adapter: MQTTDeviceAdapter):
        self.adapter = adapter
        self.closed = False
        self.device_id: Optional[str] = None     # set by attach_device's claim

    @property
    def sim(self) -> bool:
        return self.adapter.sim

    def set_sim(self, sim: bool) -> None:
        """Toggle sim mode: republishes the info."""
        if bool(sim) != self.adapter.sim:
            self.adapter.set_sim(bool(sim))

    def close(self) -> None:
        """Release the id and stop the adapter. Safe twice."""
        self.closed = True
        _release_device_id(self)
        try:
            self.adapter.close()
        except Exception:
            pass


def attach_device(
    device: Any,
    *,
    kind: str,
    sim: bool,
    critical: bool = True,
    meta: Optional[dict[str, Any]] = None,
    broker_host: Optional[str] = None,
    broker_port: Optional[int] = None,
    detect_conflict: bool = True,
    conflict_timeout_s: float = 0.75,
) -> DeviceAttachment:
    """Canonical wiring entry point for a workspace-side device.

    Every device-owning component (Core, CameraPool, Pipettor, …) calls
    this exactly once per device. The helper encodes the contract:

      * **One publisher per device id.** Before publishing anything,
        the helper subscribes briefly to the device's retained topics
        and checks for an existing live publisher. If a different
        ``publisher_id`` is already on the bus with ``online: true``,
        it raises :class:`DevicePublisherConflict` and refuses to
        attach. This is the load-bearing guard against the "two
        publishers stomp on the same retained topic, last writer wins,
        panel shows green when reality is red" bug.
      * The MQTT adapter is wired regardless of ``sim`` (sim devices
        still publish — they're the rightful owner of their id and
        carry ``sim=true`` in info).
      * ``critical`` is published as authored. Sim devices simply
        never publish ``state=down``, so a critical sim device is a
        no-op.

    Args:
        device: Any ``Device``-shaped object (``id``, ``state``, ``msg``,
            ``on_state_change``, ``recover``, ``release``).
        kind: Short device family (``"robot"``, ``"camera"``, …).
        sim: Authored simulation intent. Failures must NOT flip this.
        critical: Whether a non-sim, non-reachable transition pauses
            the runtime. Published as-is.
        meta: Free-form info-payload dict (model, IP, USB port, …).
        broker_host / broker_port: MQTT broker overrides.
        detect_conflict: Run the publisher-conflict check before
            attaching. Defaults True; disable only for tests where you
            know there's no other publisher. Set the env var
            ``DEVICE_BUS_DETECT_CONFLICT=0`` to disable globally.
        conflict_timeout_s: How long to wait for retained payloads
            during the conflict check. 0.75s is empirically sufficient
            for a local broker and bounds the worst-case startup hit.

    Returns:
        A :class:`DeviceAttachment` owning the adapter.

    Raises:
        DevicePublisherConflict: Another live publisher already owns
            this device id on the bus.
    """
    # Determine the canonical device_id the adapter will use, so the
    # conflict check looks up the same retained topic the adapter will
    # publish to. Mirrors the normalization in MQTTDeviceAdapter.
    device_id = getattr(device, "id", None)
    if not device_id:
        raise ValueError("device.id must be a non-empty string before attach_device")
    device_id = str(device_id)
    if ":" not in device_id:
        device_id = f"{kind}:{device_id}"
    our_publisher_id = make_publisher_id(device_id)

    env_disable = os.environ.get("DEVICE_BUS_DETECT_CONFLICT", "1").strip().lower() in {
        "0", "false", "no", "off"
    }
    if detect_conflict and not env_disable:
        owner = detect_publisher_conflict(
            device_id,
            our_publisher_id,
            broker_host=broker_host,
            broker_port=broker_port,
            timeout_s=conflict_timeout_s,
        )
        if owner is not None:
            raise DevicePublisherConflict(device_id, owner, our_publisher_id)

    adapter = MQTTDeviceAdapter(
        device,
        kind=kind,
        critical=critical,
        sim=bool(sim),
        meta=meta,
        broker_host=broker_host,
        broker_port=broker_port,
    )
    attachment = DeviceAttachment(adapter)
    _claim_device_id(device_id, kind, attachment)
    return attachment


def attach_sim_stub(
    *,
    id: str,
    kind: str,
    critical: bool = True,
    meta: Optional[dict[str, Any]] = None,
    broker_host: Optional[str] = None,
    broker_port: Optional[int] = None,
) -> DeviceAttachment:
    """Publish a SIM placeholder for a device with no real publisher.

    Use when the authored-sim component does NOT own a real device
    object (the canonical case is a sim camera — the camera daemon
    isn't running for that USB device, so nobody else is on the bus
    for ``camera:<serial>``). This helper builds a minimal stub that
    satisfies the Device protocol, attaches it as ``sim=True``, and
    returns the same :class:`DeviceAttachment` handle you'd get from
    :func:`attach_device`.

    Cleaning up the returned attachment removes the stub from the bus
    (publishes ``online: false`` on the retained state topic).

    Note on conflicts: if the real publisher (e.g. camera daemon)
    starts publishing for the same id while this stub is live, the
    last writer wins on the retained ``info`` topic. Operators should
    not run both side-by-side; sim is meant to mean "I'm not running
    the daemon for this one."

    Args:
        id: Full ``<kind>:<natural-id>`` device id. Must match the id
            the real publisher would use, so the panel UI and any
            consumers see one consistent entry.
        kind / critical / meta: Same as :func:`attach_device`.
        broker_host / broker_port: MQTT broker overrides; default to
            env / localhost.
    """
    stub = _StubDevice(id)
    return attach_device(
        stub,
        kind=kind,
        sim=True,
        critical=critical,
        meta=meta,
        broker_host=broker_host,
        broker_port=broker_port,
    )
