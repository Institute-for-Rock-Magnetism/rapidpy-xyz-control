"""In-memory four-axis station. Never construct a serial client."""
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from PySide6 import QtTest, QtWidgets

from rapidpy_common.config import AppConfig
from rapidpy_common.hardware import HardwareError, MotorControllerConfig, MotorTelemetry, MoveResult
from rapidpy_common.hardware_safety import HardwareSafetyStore
from rapidpy_common.sample_tray import tray_logical_position
from xyz_control.app import MainWindow
from xyz_control.controller import XYZController
from xyz_control import settings


def profile():
    cfg = AppConfig()
    m = cfg.motor_station
    m.calibration_source = "fake"
    m.use_xy_table = True
    m.xy_home = [-3, -2]
    m.hole_slot = 46
    for i in range(1, 101):
        col, row = tray_logical_position(i)
        m.xy_positions[str(i)] = [round(1000 * (4.02 - row)), round(1000 * (col - 5.5))]
    m.ports = dict(changer_x="COM31", changer_y="COM32", updown="COM33", turning="COM34")
    m.addresses = {key: 16 + i for i, key in enumerate(m.ports)}
    m.controller = asdict(MotorControllerConfig(slot_max=100, turning_motor_full_rotation=-8000))
    m.lift_counts_per_cm = 100
    m.lift_min_counts = -3600
    m.lift_floor_counts = -3500
    cfg.motion.meas_pos, cfg.motion.zero_pos = -3000, -1000
    cfg.motion.sample_bottom, cfg.motion.sample_top = -500, -400
    cfg.af_demag.enabled = True
    cfg.af_demag.coil_position = -2000
    return cfg


class Motor:
    def __init__(self, rig):
        self.rig = rig
        self.is_connected = False
        self.edge = 0

    def connect(self, port, *, baudrate):
        self.port = port
        self.is_connected = True
        self.rig.connections.append((port, baudrate))

    open_for_stop = connect

    def set_position_observer(self, callback):
        self.observe = callback

    def disconnect(self):
        self.is_connected = False

    def read_registers(self, axis, registers):
        assert registers == (1, 7)
        return self.rig.raw[axis.motor_id], self.rig.velocity

    def read_telemetry(self, axis):
        position = self.rig.raw[axis.motor_id]
        return MotorTelemetry(time.monotonic(), axis.name, position, position, 0, 0, 0, 0)

    def read_position(self, axis):
        return self.rig.raw[axis.motor_id]

    def check_internal_status(self, axis, bit):
        if axis.motor_id == 3:
            assert bit == 4
            return int(self.rig.top)
        return int(bit != self.edge)

    def set_torques(self, axis, *percent, check_reply=True):
        self.rig.__dict__.setdefault("torques", []).append((axis.motor_id, percent))
        return "# 10 0095"

    def stop_immediately(self, axis):
        self.rig.halts.append(axis.motor_id)
        if self.rig.failed_port == self.port:
            raise OSError("stop failure")

    def halt(self, axis):
        self.rig.__dict__.setdefault("hlt", []).append(axis.motor_id)
        if self.rig.failed_port == self.port:
            raise OSError("halt failure")

    def enable_driver(self, axis):
        self.rig.__dict__.setdefault("enabled", []).append(axis.motor_id)

    def stop(self, axis):
        self.rig.stops.append(axis.motor_id)

    def home_to_top(self, axis):
        self.rig.top = True
        self.zero_target_pos(axis)
        return MoveResult(0, 0, True)

    def zero_target_pos(self, axis):
        self.rig.raw[axis.motor_id] = 0

    relabel_turning_zero = zero_target_pos

    def move_motor(self, axis, target, speed, *, wait_for_stop, **options):
        assert self.rig.store.pending()["plan"]["owner_app"] == "xyz_control"
        # XY switch searches are dispatched without waiting, as VB6 HomeToCenter does.
        # XY moves are dispatched without waiting, as VB6 does.
        assert self.is_connected and (wait_for_stop or axis.motor_id in (1, 4)) and speed > 0
        self.rig.moves.append((axis.motor_id, target))
        self.rig.__dict__.setdefault("speeds", []).append((axis.motor_id, speed))
        self.rig.__dict__.setdefault("waits", []).append((axis.motor_id, wait_for_stop))
        if options.get("relative_mode"):
            if getattr(self.rig, "stalled", None) == axis.motor_id:
                return MoveResult(target, self.rig.raw[axis.motor_id], True, reply="* 10")
            self.edge = 3 - options["stop_enable"]
        if self.rig.block:
            self.observe(axis, 0, target // 2)
            self.rig.block.set()
            deadline = time.monotonic() + 4
            while not self._motion_cancel_check() and time.monotonic() < deadline:
                time.sleep(.005)
            raise RuntimeError("cancelled")
        if axis.motor_id == 3:
            self.rig.top = target == 0
        if getattr(self.rig, "short", None) == axis.motor_id:
            target -= getattr(self.rig, "short_by", 200)
        self.rig.raw[axis.motor_id] = target
        self.observe(axis, 0, target)
        return MoveResult(target, target, True)

    def _check_motion_cancel(self, axis=None):
        check = getattr(self, "_motion_cancel_check", None)
        if check is not None and check():
            raise HardwareError("Motor motion cancelled or its operation deadline expired.")

    def _notify_position(self, axis, position):
        self.rig.__dict__.setdefault("notified", []).append((axis.motor_id, position))
        self.observe(axis, 0, position)

    def wait_for_motor_stop(self, axis):
        self.rig.__dict__.setdefault("waited", []).append(axis.motor_id)


class Rig:
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = HardwareSafetyStore(self.root / "safety.json")
        self.path = self.root / "config.json"
        self.enterContext(patch.dict("os.environ", RAPID_CONFIG=str(self.path),
                                     RAPID_STATION_DATA_DIR=str(self.root)))
        self.cfg = profile()
        self.cfg.save()
        self.enterContext(patch.object(settings, "XYZ_PATH", self.root / "xyz.json"))
        self.enterContext(patch.object(settings, "XY_PATH", self.root / "xy.json"))
        self.enterContext(patch.object(settings, "UPDOWN_PATH", self.root / "updown.json"))
        self.enterContext(patch("serial.Serial", side_effect=AssertionError("Unexpected serial client")))
        self.comports = self.enterContext(patch("serial.tools.list_ports.comports", return_value=[]))
        self.ini = self.root / "changer.ini"
        self.ini.write_text("""[MotorPrograms]
MotorIDChanger=16
MotorIDChangerY=17
MotorIDUpDown=18
MotorIDTurning=19
[SteppingMotor]
TurningMotorFullRotation=-8000
UpDownMotor1cm=100
SampleBottom=-500
SampleTop=-400
ZeroPos=-1000
MeasPos=-3000
[XYTable]
XYHomeX=-3
XYHomeY=-2
XY1X=5
XY1Y=6
[COMPorts]
COMPortTurning=99
COMPortChanger=98
[Private]
Secret=must-never-copy
""")
        self.legacy = dict(x_port="COM31", y_port="COM32", updown_port="COM33",
                           settings_path=str(self.ini), calibrations=[
                               dict(hole=int(k), x=x, y=y) for k, (x, y) in self.cfg.motor_station.xy_positions.items()])
        settings.XY_PATH.write_text(json.dumps(self.legacy))
        self.lift = dict(min_raw_count=-3499, max_raw_count=0, pickup_raw=-500, dropoff_raw=-410,
                         target_raw=-3000, susceptibility_meter_raw=20000, z_velocity_raw=1922000,
                         jog_step_raw=250, sample_height_cm=2.45)
        settings.UPDOWN_PATH.write_text(json.dumps(self.lift))
        self.raw = {i: 0 for i in range(1, 5)}
        self.moves, self.connections, self.halts, self.stops = [], [], [], []
        self.top, self.velocity, self.block, self.failed_port = True, 0, None, None
        self.now = 10.
        self.c = self.create()
        self.assertFalse(self.c.problem, self.c.problem)
        if self.enable_turn:
            self.c.save_ports(dict(self.c.settings.ports, turn="COM34"), self.c.settings.addresses)

    enable_turn = True

    def create(self):
        controller = XYZController(store=self.store, client_factory=lambda: Motor(self), clock=lambda: self.now)
        self.addCleanup(controller.telemetry.shutdown)
        return controller

    def ready(self):
        self.c.connect()
        self.c.arm()
        self.c.home("z")
        self.c.home("xy", confirmed=True)
        if "turn" in self.c.station.axes:
            self.c.home("turn", confirmed=True)
        self.moves.clear()


class GuiRig(Rig):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def wait(self, predicate):
        end = time.monotonic() + 20  # four motors that never stop take 8 s to report
        while not predicate() and time.monotonic() < end:
            QtTest.QTest.qWait(10)
        self.assertTrue(predicate())

    def window(self):
        w = MainWindow(self.c, layout_path=self.root / "layout.json")
        w.timer.stop()
        w.ask_home_all = lambda missing: False  # never a real modal dialog in tests
        w.resize(1240, 810)
        w.show()
        self.app.processEvents()
        self.addCleanup(self.dispose, w)
        return w

    def dispose(self, window):
        window.close()
        self.wait(lambda: not window.isVisible())
        window.deleteLater()
        self.app.processEvents()

