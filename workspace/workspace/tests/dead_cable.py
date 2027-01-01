"""Every device with its REAL driver on a dead link: each operation raises
DeviceDown and leaves the device down (device-guide §5). No hardware.

    cd ~/Downloads/workspace/workspace && python3 -m workspace.tests.dead_cable

Two kinds of dead: ``silent`` (the port is there, nothing answers) and
``broken`` (the port fails, as with a pulled USB cable). A new device:
one line in DEVICES.
"""
import os, socket, subprocess, sys, threading, time
import serial

KIND = sys.argv[1] if len(sys.argv) > 1 else None
if KIND is None:                        # both kinds, each in its own process
    runs = [subprocess.Popen([sys.executable, "-m", "workspace.tests.dead_cable", k]) for k in ("silent", "broken")]
    bad = [r.wait() for r in runs]
    print("FAILED" if any(bad) else "ALL PASSED")
    sys.exit(any(bad))


class DeadPort:
    """serial.Serial on a dead link."""
    is_open, in_waiting, out_waiting, timeout, port, baudrate = True, 0, 0, 0.1, "/dev/dead", 9600
    def __init__(self, *a, **k): pass
    def _fail(self):
        if KIND == "broken": raise serial.SerialException("device disconnected")
    def write(self, data): self._fail(); return len(data)
    def read(self, n=1): self._fail(); time.sleep(0.01); return b""
    def readline(self, *a): return self.read()
    def read_until(self, *a, **k): return self.read()
    def flush(self): self._fail()
    def reset_input_buffer(self): self._fail()
    def reset_output_buffer(self): pass
    def open(self): self.is_open = True
    def close(self): self.is_open = False


serial.Serial = DeadPort
from workspace.devices import DeviceDown
from workspace.devices.serial_line import SerialLine
from workspace.components.barcode_reader.ds457_driver import ALL_SYMBOLOGIES, DS457
from workspace.components.barcode_reader.ds457_station import DS457Station
from workspace.components.multi_meter.bk879b_driver import BK879B
from workspace.components.multi_meter.bk879b_station import BK879BStation
from workspace.components.ph_meter.ezo_ph_driver import AtlasPH
from workspace.components.ph_meter.ezo_ph_station import EzoPHStation
from workspace.components.pipettor.keyto_driver import Keyto
from workspace.components.pipettor.keyto_station import KeytoStation
from workspace.components.printer.cab_driver import Cab
from workspace.components.printer.cab_station import CabStation
from workspace.components.pump.psd4_driver import PSD4
from workspace.components.pump.pump_station import PumpStation
from workspace.components.scale.spx222_driver import SPX222
from workspace.components.scale.spx222_station import SPX222Station

# a balance / printer that takes the connection and never says a word
server = socket.socket(); server.bind(("127.0.0.1", 0)); server.listen(50)
TCP, held = server.getsockname()[1], []
threading.Thread(target=lambda: [held.append(server.accept()) for _ in iter(int, 1)], daemon=True).start()

def on_port(driver):
    driver.ser = DeadPort(); return driver
def on_line(driver):                    # the pump's port is a shared line
    driver._line = SerialLine.acquire(driver.port, baudrate=9600)
    driver.ser = driver._line.ser; return driver
def on_tcp(driver):
    sock = socket.create_connection(("127.0.0.1", TCP)); sock.settimeout(0.3)
    if KIND == "broken": sock.close()
    driver.sock = sock; return driver

# station, its driver on the dead link, the operations. Left out on purpose:
# the multimeter's go_local (the meter never answers it).
DEVICES = [
    (lambda: KeytoStation(port="/dev/dead", simulation=False), lambda: on_port(Keyto(port="/dev/dead")),
     dict(initialize=(), aspirate=(10,), dispense=(10,), eject_tip=(), has_tip=())),
    (lambda: PumpStation(port="/dev/dead", simulation=False), lambda: on_line(PSD4(port="/dev/dead", timeout=0.2)),
     dict(initialize=(), set_speed=(50,), valve_to=(1,), move_to_steps=(10,), status=())),
    (lambda: EzoPHStation(port="/dev/dead", simulation=False), lambda: on_port(AtlasPH(port="/dev/dead", timeout=0.2)),
     dict(read=(), read_stable=(), slope=(), calibrate=(7.0,))),
    (lambda: BK879BStation(port="/dev/dead", simulation=False), lambda: on_port(BK879B(port="/dev/dead")),
     dict(read=(), read_capacitance=(), read_resistance=())),
    (lambda: SPX222Station(ip="127.0.0.1", port=TCP, simulation=False), lambda: on_tcp(SPX222("127.0.0.1", TCP)),
     dict(zero=(), weigh=(), weigh_stable=(1.0,))),
    (lambda: CabStation(ip="127.0.0.1", port=TCP, simulation=False),
     lambda: Cab("127.0.0.1", 9 if KIND == "broken" else TCP, timeout_s=0.3, ready_timeout_s=1, print_timeout_s=1),
     dict(print_label=("X",), dry_run_spin=(), wait_ready=())),
    (lambda: DS457Station(port="/dev/dead", simulation=False), lambda: on_port(DS457(port="/dev/dead")),
     dict(detect=(ALL_SYMBOLOGIES, 1.0))),
]

FAILS, DONE = [], []
def check(make, driver, ops):
    for op, args in ops.items():
        station = make(); station._set_state("ok", "")
        owner = station.backend if hasattr(station, "backend") else station
        owner._driver = driver()
        try: got = f"returned {getattr(station, op)(*args)!r}"
        except DeviceDown: got = "" if station.state == "down" and "not connected" not in station.msg else f"DeviceDown, but {station.state}: {station.msg}"
        except Exception as ex: got = f"raised {ex!r}"
        print("FAIL" if got else "PASS", KIND, type(station).__name__, op, got or f"({station.msg})", flush=True)
        if got: FAILS.append(op)
        DONE.append(op)

threads = [threading.Thread(target=check, args=d, daemon=True) for d in DEVICES]
for t in threads: t.start()
for t in threads: t.join(60)
missing = sum(len(ops) for _, _, ops in DEVICES) - len(DONE)
if missing: print("FAIL", KIND, missing, "operations never finished", flush=True)
os._exit(bool(FAILS or missing))
