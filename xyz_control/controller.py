"""Single command lane, independent priority halt, and verified motor closeout."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import wraps
from threading import Event, Lock
import math
import time

from rapidpy_common.config import AppConfig
from rapidpy_common.twin import TwinFeed, TwinStore, geometry_from_config
from rapidpy_common.twin.model import AxisSample, ChangerReading, Mode, MotionPhase, Provenance, Source, ValueKind
from rapidpy_common.hardware import HardwareError, check_home_travel, motor_status_words
from rapidpy_common.hardware_safety import HardwareSafetyError
from rapidpy_common.startup_closeout import describe_pending
try:
    from dc_motor_control.motor_safety import MotorSafety
except ModuleNotFoundError as exc:
    if exc.name != "dc_motor_control.motor_safety":
        raise
    from dc_motor_control.dc_motor_control.motor_safety import MotorSafety

from .settings import load_settings
from .station import AXES, Station, count
from .telemetry import Telemetry, TelemetryClient

APP_ID = "xyz_control"
STALE_S = 2.0
XY = ("x", "y")
XY_SWITCH_BITS = {"x": (4, 5), "y": (5, 6)}
XY_SWITCH_TIMEOUT_S = 60.0
XY_STALL_S = 1.5


def _status_line(name, client, axis):
    words, internal = motor_status_words(client, axis)
    fields = [f"{name.upper()} {axis.port} @{axis.address}", words]
    if internal is not None:
        # frmDCMotors checks the lift active-high and both table inputs active-low.
        if name == "z":
            fields.append(f"top b4={'hit' if internal & (1 << 4) else 'released'}")
        elif name in XY:
            for label, bit in zip(("negative", "home"), XY_SWITCH_BITS[name]):
                fields.append(f"{label} b{bit}={'released' if internal & (1 << bit) else 'hit'}")
    try:
        sample = client.read_telemetry(axis)
    except Exception as exc:
        fields.append(f"telemetry unavailable ({exc})")
    else:
        fields.extend((f"position={sample.actual_position}", f"target={sample.target_position}",
                       f"velocity={sample.velocity_1}/{sample.velocity_2}",
                       f"position error={sample.position_error}",
                       f"torque={sample.actual_torque if sample.actual_torque is not None else 'n/a'}"))
    return "  ".join(fields)


def exclusive(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        if not self._lane.acquire(blocking=False):
            raise HardwareError("Wait for the active operation.")
        try:
            return method(self, *args, **kwargs)
        finally:
            self._lane.release()
    return run


class StationMotors(MotorSafety):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.telemetry = Telemetry()

    def _verify(self, names):
        with self.telemetry.paused():
            super()._verify(names)

    def verify_connections(self):
        self._verify(list(self.bound))

    def recover(self, state):
        # A disconnected restart must not silently substitute a journal port for
        # a changed station binding. MotorSafety also verifies owner and token.
        for name, entry in state["profile"].get("axes", {}).items():
            if name not in self.axes or entry.get("port") != self.axes[name].port:
                raise HardwareSafetyError("Restore the original station motor map before recovery.")
        with self.telemetry.paused():
            super().recover(state)


class XYZController:
    def __init__(self, *, path=None, store=None, client_factory=None, clock=time.monotonic):
        self.clock = clock
        self.profile_path = path
        self.rapid = AppConfig.load(path)
        self.settings = None
        self.import_notes = []
        self.station = None
        self.problem = ""
        try:
            self.settings, self.import_notes = load_settings()
            self.station = Station.from_config(self.settings, self.rapid)
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError) as exc:
            self.problem = f"Not configured. {exc} Check Ports and XYZ settings."
        axes = self.station.axes if self.station else {}
        if self.station and not axes:
            self.problem = "Not configured. Choose a motor in Ports and save."
        self.motors = StationMotors(APP_ID, axes, store=store, client_factory=client_factory or self._client)
        self.telemetry = self.motors.telemetry
        self._lane = Lock()
        self._cancel = Event()
        self._cancel.set()
        self._stopping = Event()
        self._arm_lock = Lock()
        self._stop_number = 0
        self.homed = set()
        self.home_switches = {}  # axis -> home switch hit, read once at connect
        self.positions = {}
        self.targets = {}
        self.load_counts = None
        self.top = False
        self.last_read = None
        self.active = ""
        self.home_trace = None
        self.fault = ""
        geometry = self.station.geometry if self.station else geometry_from_config(AppConfig(), revision=1)
        self.twin = TwinStore(geometry, Mode.LIVE)
        self._feed = TwinFeed(self.twin, epoch=self.twin.snapshot().epoch, source=Source.MOTOR,
                              source_session=APP_ID, provenance=Provenance.LIVE, now=clock)

    def _client(self):
        # TX and RX are serialized on this client. Match both port and address
        # so that shared ports and repeated addresses label the right axis.
        label = ""

        def trace(direction, payload, detail):
            nonlocal label
            if self.active != "Homing" or self.home_trace is None:
                return
            if direction == "TX":
                label = ""
                for name in self.targets:
                    motor, axis = self._bound(name)
                    if motor is client and payload.startswith(f"@{axis.address} "):
                        label = f"{name.upper()} {axis.port}"
                        break
            if label and direction in ("TX", "RX", "ERROR"):
                content = payload.rstrip() if direction != "ERROR" else f"{detail} {payload!r}"
                self.home_trace(f"{label} {direction} {content}")

        client = TelemetryClient(config=self.station.motion, trace=trace)
        return client

    @exclusive
    def save_ports(self, ports, addresses):
        if self.motors.bound or self.motors.is_holding() or self._stopping.is_set():
            raise HardwareError("Disconnect before editing ports.")
        if self.settings is None:
            raise HardwareError(self.problem)
        settings = replace(self.settings, ports=ports.copy(), addresses=addresses.copy())
        station = Station.from_config(settings, self.rapid)
        settings.save()
        self.settings, self.station = settings, station
        self.motors.axes = station.axes
        self.telemetry.clear()
        self.problem = "" if station.axes else "Not configured. Choose a motor in Ports and save."
        self._reset_display()

    def _save_speeds(self, settings):
        settings.save()
        self.settings = settings
        self.station = replace(self.station, settings=settings)

    @exclusive
    def save_speed(self, group, raw):
        self.station.speeds[group].check(raw, self.settings.speed_limits[group])
        self._save_speeds(replace(self.settings, **{f"{group}_velocity_raw": raw}))

    @exclusive
    def save_speed_limits(self, limits):
        updated = self.settings.speed_limits.copy()
        for group, pair in limits.items():
            self.station.speeds[group].raw_bounds(pair)
            updated[group] = list(pair)
        self._save_speeds(replace(self.settings, speed_limits=updated))

    def _check_speed(self, group, raw):
        try:
            self.station.speeds[group].check(raw, self.settings.speed_limits[group])
        except ValueError as exc:
            raise HardwareError(str(exc)) from exc

    @property
    def connected(self):
        bound = self.motors.bound.copy()
        clients = self.motors.clients.copy()
        return (bool(bound) and bound.keys() == self.motors.axes.keys()
                and all(a.port in clients and clients[a.port].is_connected for a in bound.values()))

    @property
    def armed(self):
        return not self._cancel.is_set()

    @property
    def stale(self):
        return self.last_read is None or self.clock() - self.last_read >= STALE_S

    @property
    def state(self):
        if self.problem:
            return "Not configured"
        if self._stopping.is_set():
            return "Stopping"
        if self.active:
            return self.active
        if self.fault:
            return "Faulted"
        if not self.connected:
            return "Disconnected"
        if self.stale:
            return "Stale reading"
        return "Idle" if self.homed == self.motors.axes.keys() else "Not homed"

    def pending(self):
        return describe_pending(APP_ID, self.motors.store)

    def _bound(self, name):
        axis = self.motors.bound[name]
        return self.motors.clients[axis.port], axis

    @exclusive
    def connect(self):
        if self.problem:
            raise HardwareError(self.problem)
        if self.motors.bound:
            raise HardwareError("Disconnect the existing motors first.")
        self._invalidate()
        try:
            for name, axis in self.station.axes.items():
                self.motors.connect(axis.port, (name,))
                client, _ = self._bound(name)
                client.set_position_observer(self._in_motion)
                if name == "z":
                    self._set_lift_torques()  # VB6: straight after the ACK delay
                self._enable_driver(name)
            self.motors.verify_connections()
            self._read()
            self.home_switches = self._home_switch_state()
        except Exception:
            self.motors.disconnect(self.motors.bound)
            raise
        self.fault = ""
        self.telemetry.start(self)

    def _enable_driver(self, name):
        """A HLT (an older STOP ALL, another app, or the HALT! button) leaves the
        driver disabled: moves are ACKed ('* 10') but the motor never turns, and
        only EMD or a power cycle restores it. Reconnecting re-enables it."""
        client, axis = self._bound(name)
        client.enable_driver(axis)
        if self.home_trace is not None:
            self.home_trace(f"{name.upper()} {axis.port} driver enabled (TTP 146, EMD 227)")

    def _set_lift_torques(self):
        """Mirror VB6 MotorCommConnect for the lift: right after the port opens (and
        the @255 173 416 ACK delay), SetTorques MotorUpDown with UpDownTorqueFactor
        (loaded with Int()) for all four limits, before the first position read.
        Like VB6 GetResponse, the reply is only reported; it never aborts Connect."""
        client, axis = self._bound("z")
        factor = math.floor(self.station.motion.updown_torque_factor)
        try:
            reply = client.set_torques(axis, factor, factor, factor, factor, check_reply=False)
            note = f"reply {reply.strip()!r}"
            if reply.lstrip().startswith("!"):
                note += " (refused)"
        except HardwareError as exc:
            note = f"no usable reply ({exc})"
        if self.home_trace is not None:
            self.home_trace(f"Z {axis.port} lift torque {factor}% (VB6 UpDownTorqueFactor): {note}")

    def _home_switch_state(self):
        """Which reference switches are hit now: Z top, and X/Y at their home switch."""
        state = {"z": self.top} if "z" in self.motors.axes else {}
        for name in XY:
            if name in self.motors.axes:
                try:
                    state[name] = self._switches(name) == (1, 0)
                except HardwareError:
                    state[name] = False
        return state

    def home_all(self):
        """Operator-confirmed startup reference: arm, Z to its top switch, then X and Y."""
        self.poll()
        if not self.armed:
            self.arm()
        if "z" in self.motors.axes:
            self.home("z")
        if set(XY) & self.motors.axes.keys():
            self.home("xy", confirmed=True)

    def _invalidate(self):
        self._cancel.set()
        self.last_read = None
        self.load_counts = None
        self.homed.clear()
        self.home_switches = {}
        self.targets = {}

    @exclusive
    def disconnect(self):
        self.telemetry.shutdown()
        self.telemetry.mark(self.motors.bound.copy(), gap="Disconnected")
        self._invalidate()
        self.motors.disconnect(self.motors.bound)
        self._reset_display()

    def _reset_display(self):
        self.positions = {}
        self.fault = ""
        self.top = False
        epoch = self.twin.reset(geometry=self.station.geometry, mode=Mode.LIVE)
        self._feed = TwinFeed(self.twin, epoch=epoch, source=Source.MOTOR, source_session=APP_ID,
                              provenance=Provenance.LIVE, now=self.clock)

    def _publish(self, name, position, phase):
        self._feed.emit("position", lambda stamp: AxisSample(
            stamp, AXES[name][3], position, phase=phase, homed=name in self.homed,
        ), kind=ValueKind.OBSERVED)
        if name in XY:
            slot = self.station.observed_slot(self.positions) if set(XY) <= self.homed else None
            self._feed.emit("result", lambda stamp: ChangerReading(
                stamp, observed_slot=slot, reference_verified=set(XY) <= self.homed,
                transfer_phase="unverified" if slot is None else "aligned",
            ), kind=ValueKind.OBSERVED)

    def _in_motion(self, axis, _timestamp, position):
        # Only the command's own position polls feed the display during motion.
        name = next(k for k, a in self.station.axes.items() if a.motor_id == axis.motor_id)
        self.positions = {**self.positions, name: position}
        self._publish(name, position, MotionPhase.MOVING)
        if name in XY and self.armed:
            # The common client calls this between complete position transactions.
            # Observer exceptions are swallowed there, so explicitly latch cancellation.
            try:
                client, lift = self._bound("z")
                self.top = client.check_internal_status(lift, 4) == 1
                self._clearance()
            except Exception as exc:
                self.fault = str(exc)
                self._invalidate()

    def _read(self):
        if not self.connected:
            raise HardwareError("Connect the configured motors.")
        start = self.clock()
        positions = {}
        for name in self.station.axes:
            client, axis = self._bound(name)
            position, velocity = client.read_registers(axis, (1, 7))
            if not count(position) or not count(velocity) or velocity != 0:
                raise HardwareError(f"{axis.name} is moving or its telemetry is invalid.")
            positions[name] = position
        switch = 0
        if "z" in positions:
            client, axis = self._bound("z")
            switch = client.check_internal_status(axis, 4)
            if type(switch) is not int or switch not in (0, 1):
                raise HardwareError("Invalid lift top switch.")
        if self.clock() - start >= STALE_S:
            raise HardwareError("Stale reading during motor scan.")
        self.positions, self.top, self.last_read = positions, switch == 1, start
        for name, position in positions.items():
            self._publish(name, position, MotionPhase.STOPPED)

    @exclusive
    def poll(self):
        try:
            self._read()
        except Exception as exc:
            self._invalidate()
            self.fault = str(exc)
            raise

    @exclusive
    def motor_status(self):
        """Read-only snapshot. Never refresh motion admission or clear a fault."""
        if not self.connected or self.active or self._stopping.is_set():
            raise HardwareError("Connect the motors and wait for the active operation.")
        lines = []
        number = self._stop_number
        with self.telemetry.paused(), self.motors.store.operation_lease():
            for name in self.station.axes:
                if self._stopping.is_set() or self._stop_number != number:
                    break
                lines.append(_status_line(name, *self._bound(name)))
        return lines

    @exclusive
    def arm(self):
        number = self._stop_number
        if not self.connected or self.stale or self.fault or self._stopping.is_set():
            raise HardwareError("Connect and verify fresh, stopped readbacks before arming.")
        with self.motors.store.operation_lease():
            status = self.pending()
            if status.kind != "none":
                raise HardwareSafetyError(status.message)
            with self._arm_lock:
                if number != self._stop_number or self._stopping.is_set() or self.stale:
                    raise HardwareError("Arming cancelled. Check stopped readbacks.")
                self._cancel.clear()

    def disarm(self):
        self._cancel.set()

    def request_stop(self):
        # Synchronous admission barrier, including a command waiting for its worker.
        with self._arm_lock:
            self._stop_number += 1
            self._stopping.set()
            self._invalidate()

    def stop(self):
        self.request_stop()
        requested = time.monotonic()

        def halt(item):
            name, axis = item
            # STP immediate keeps the driver enabled and holding (a disabled lift
            # driver lets the shaft turn freely). HLT only if STP is not ACKed.
            try:
                self.motors.clients[axis.port].stop_immediately(axis)
            except Exception as exc:
                try:
                    self.motors.clients[axis.port].halt(axis)
                except Exception as fallback:
                    return f"{name}: {exc} (fallback stop failed: {fallback})"
                return f"{name}: {exc}"
            return ""

        try:
            # Each port has its own request/reply lock. A dead port must not delay the others.
            with ThreadPoolExecutor(max_workers=4) as workers:
                errors = list(filter(None, workers.map(halt, list(self.motors.bound.items()))))
            if errors:
                self.fault = "Halt unverified. " + ", ".join(errors)
                raise HardwareSafetyError(self.fault)
        finally:
            self.telemetry.mark(self.motors.bound.copy(), gap="STOP ALL", event="Stop request", timestamp=requested)
            self._stopping.clear()

    def _require_motion_enabled(self):
        if not self.armed or self._stopping.is_set():
            raise HardwareError("Motion armed must be on.")
        if self.fault or not self.connected:
            raise HardwareError("Connect and verify motor status.")

    def _ready(self):
        self._require_motion_enabled()
        if self.stale:
            raise HardwareError("Stale reading. Wait for fresh motor positions.")

    def _clearance(self):
        if "z" not in self.motors.axes:
            raise HardwareError("Z is not configured. XY requires verified lift clearance. Enable Z in Ports.")
        if ("z" not in self.homed or not self.top
                or abs(self.positions["z"]) > min(150, abs(self.station.motion.sample_bottom) * .1)):
            raise HardwareError("XY requires a homed lift at clearance with the top switch active.")

    def _validate(self, targets):
        self._ready()
        if not targets or not (set(targets) <= set(XY) or set(targets) in ({"z"}, {"turn"})):
            raise HardwareError("Select XY, Z or turn separately.")
        if set(targets) - self.motors.axes.keys():
            raise HardwareError("Requested axis is not configured. Check Ports.")
        if set(targets) & set(XY):
            self._clearance()
        if set(targets) - self.homed:
            raise HardwareError("Requested axis is not homed.")
        for name, target in targets.items():
            self.check_target_limit(name, target)
        if "z" in targets and targets["z"] < 0:
            if not set(XY) <= self.homed or self.station.observed_slot(self.positions) is None:
                raise HardwareError("Below-top Z requires XY homed and aligned over one calibrated hole.")

    def check_target_limit(self, name, target):
        """Shared by previews and motion validation. Does not authorize motion."""
        low, high = self.station.limits[name]
        if not count(target) or not low <= target <= high:
            raise HardwareError(f"{name.upper()} target outside soft limits [{low}, {high}].")

    def _run(self, label, targets, operation, **parameters):
        self._ready()
        self.active = label
        self.targets = dict(targets)
        axes = {name: self.station.axes[name] for name in targets}
        action = "Home" if label == "Homing" else "Move"
        try:
            def checked():
                self._ready()
                self._read()  # second admission check under the journal's operation lease
                self._ready()
                self.telemetry.mark(axes, event=f"{action} start")
                self.telemetry.executing.set()
                try:
                    operation()
                finally:
                    # The journal context now stops and verifies every axis.
                    self.telemetry.executing.clear()
            self.motors.run_motion(label, tuple(self.station.axes), checked, self._cancel,
                                   targets=targets, **parameters)
        except Exception as exc:
            self.telemetry.mark(axes, event=f"{action} interrupted")
            if self.armed:
                self.fault = str(exc)
            self._invalidate()
            raise
        else:
            self.telemetry.mark(axes, event=f"{action} stop")
        finally:
            self.active = ""
            self.targets = {}

    @exclusive
    def move(self, targets):
        self._move(dict(targets))

    def _move(self, targets, *, jog_start=None):
        self._validate(targets)
        group = "xy" if set(targets) <= set(XY) else next(iter(targets))
        speed = self.settings.velocity(group)
        self._check_speed(group, speed)

        def execute():
            if jog_start is not None and self.positions[next(iter(targets))] != jog_start:
                raise HardwareError("Position changed before jog. Check the axis before retrying.")
            if set(targets) <= set(XY):
                self._move_xy(targets, speed)
                return
            for name, target in targets.items():
                self._validate(targets)
                client, axis = self._bound(name)
                result = client.move_motor(axis, target, speed, wait_for_stop=True)
                self._read()
                tolerance = 9 if name == "turn" else 150
                if not result.success or abs(self.positions[name] - target) > tolerance:
                    raise HardwareError(f"{axis.name} stopped short of target {target}.")
                if name == "z" and self.top and abs(self.positions["z"]) > 150:
                    raise HardwareError("Lift position disagrees with the top switch.")
        self._run("Moving", targets, execute)

    def _move_xy(self, targets, speed):
        """VB6 ChangerMotortoHole (XY table): MoveMotorAbsoluteXY X without waiting,
        then Y, so both travel together; if either ends more than 2% of OneStep
        off, repeat each at half the configured speed (waiting) if allowed."""
        motion = self.station.motion
        tolerance = abs(motion.one_step) * .02

        def off():
            self._read()
            self._clearance()
            return {name: target for name, target in targets.items()
                    if abs(self.positions[name] - target) > tolerance}

        self._validate(targets)
        dispatched = []
        for name, target in targets.items():
            client, axis = self._bound(name)
            self._ready()
            client.move_motor(axis, target, speed, wait_for_stop=False)
            dispatched.append((client, axis))
        self._await_xy_stop(dispatched)
        missed = off()
        if missed:
            retry = round(.5 * speed)
            self._check_speed("xy", retry)
            for name, target in targets.items():
                self._read()
                self._validate(targets)
                client, axis = self._bound(name)
                client.move_motor(axis, target, retry, wait_for_stop=True)
            off()
        # VB6 retries above 2% of OneStep but never fails an XY move (its check
        # compares unset variables). RapidPy still fails one that misses the cup.
        missed = {name: target for name, target in targets.items()
                  if abs(self.positions[name] - target) > self.station.align_reach()}
        if missed:
            detail = ", ".join(f"{name.upper()} at {self.positions[name]} (target {target})"
                               for name, target in missed.items())
            raise HardwareError(f"Unacceptable slop moving the XY table: {detail}.")

    def _await_xy_stop(self, dispatched, timeout_s=120.0):
        """VB6 WaitForMotorStop polls one axis but ChangerHole reads X and Y on
        every pass. Poll both together (each with the 5-count rule and a zero
        velocity) so the display and twin follow both axes as they travel."""
        history = {axis.motor_id: [2**7, -(2**7)] for _, axis in dispatched}
        pending = list(dispatched)
        deadline = time.monotonic() + timeout_s
        while pending:
            time.sleep(.05)
            for client, axis in list(pending):
                client._check_motion_cancel(axis)
                position, velocity = client.read_registers(axis, (1, 7))
                client._notify_position(axis, position)
                old1, old0 = history[axis.motor_id]
                if (old1 == old0 == position or (abs(old1 - old0) < 5 and abs(old0 - position) < 5)) \
                        and velocity == 0:
                    client.stop(axis)
                    pending.remove((client, axis))
                history[axis.motor_id] = [old0, position]
            if pending and time.monotonic() > deadline:
                names = ", ".join(axis.name for _, axis in pending)
                raise HardwareError(f"Timed out waiting for {names} to stop.")

    @exclusive
    def jog(self, name, delta):
        self._ready()
        if not count(delta) or name not in AXES:
            raise HardwareError("Invalid jog.")
        if name not in self.motors.axes:
            raise HardwareError("Requested axis is not configured. Check Ports.")
        start = self.positions[name]
        self._move({name: start + delta}, jog_start=start)

    def _switches(self, name):
        client, axis = self._bound(name)
        bits = XY_SWITCH_BITS[name]
        pair = tuple(client.check_internal_status(axis, bit) for bit in bits)
        if any(type(v) is not int for v in pair) or pair not in ((0, 1), (1, 0), (1, 1)):
            raise HardwareError(f"Contradictory or invalid {name.upper()} switches.")
        return pair

    def _home_xy(self, names):
        motion = self.station.motion
        self.load_counts = None
        # VB6 HomeToCenter: each pass dispatches every axis still off its switch
        # without waiting (MoveMotorXY ... False), then polls the switches every
        # 50 ms until all are set, so X and Y travel together. Negative switches
        # first (X bit 4 / Y bit 5), then positive (X bit 5 / Y bit 6).
        for phase, distance in enumerate((motion.xy_neg_homing_distance, motion.xy_pos_homing_distance)):
            self._seek_switches(names, phase, distance)
            if phase == 0:
                corner = self.positions.copy()
        # The old LOAD corner is a pair of switches, not XY home. Translate
        # this homing pass's measurements into the newly zeroed coordinates.
        offsets = {name: corner[name] - self.positions[name] for name in names}
        for name in names:
            self._ready()
            client, axis = self._bound(name)
            client.zero_target_pos(axis)
        self._read()
        self._clearance()
        for name, expected in zip(XY, self.station.table.xy_home):
            if name not in names:
                continue
            if (self._switches(name) != (1, 0)
                    or abs(self.positions[name] - expected) > abs(motion.one_step) * .02):
                raise HardwareError("XY switches or counts disagree with calibrated home.")
        if names == XY:
            self.load_counts = offsets

    def _seek_switches(self, names, phase, distance):
        """One VB6 switch pass: dispatch every axis still off its switch without
        waiting (MoveMotorXY ... False, stop on the switch input), then poll the
        switches together. Phase 0 is the negative/LOAD corner (X bit 4, Y bit 5),
        phase 1 the positive home switches (X bit 5, Y bit 6)."""
        motion = self.station.motion
        self._read()
        self._clearance()
        moving = {}
        for name in names:
            if self._switches(name)[phase] != 0:
                start = self.positions[name]
                if not count(start + distance):
                    raise HardwareError("XY switch travel would overflow.")
                client, axis = self._bound(name)
                self._ready()
                result = client.move_motor(axis, distance, motion.changer_speed, wait_for_stop=False,
                                           stop_enable=(-1 if name == "x" else -2) - phase,
                                           stop_condition=0, relative_mode=True)
                moving[name] = [start, start, time.monotonic(), result.reply]
        self._await_xy_switches(moving, phase)
        self._read()
        self._clearance()
        for name in names:
            if self._switches(name)[phase] != 0:
                raise HardwareError(f"{name.upper()} did not reach its reference switch.")

    @exclusive
    def move_to_load(self):
        """VB6 MoveToCorner (the Load button): X and Y run -3,000,000 counts at
        ChangerSpeed, each stopping on its negative switch. RapidPy keeps its lift
        clearance, arming and timeout checks, and needs the measured LOAD corner."""
        if self.load_counts is None or not set(XY) <= self.homed:
            raise HardwareError("Home XY to measure the LOAD switches first.")
        # Switch-bounded like homing, so the cup soft limits do not apply.
        self._clearance()
        self._run("Moving", self.load_counts,
                  lambda: self._seek_switches(XY, 0, self.station.motion.xy_corner_distance))

    def _await_xy_switches(self, moving, phase):
        """Poll the dispatched XY axes together until each stops at its switch.

        Fails (and the journal context halts every axis) on STOP or disarm, on
        losing the lift's top switch, after XY_SWITCH_TIMEOUT_S, or when an axis
        stops short of its switch for XY_STALL_S."""
        # Real time: these bound physical travel, independent of the display clock.
        deadline = time.monotonic() + XY_SWITCH_TIMEOUT_S
        switch_hit_at = {}
        while moving:
            time.sleep(.05)  # VB6 DelayTime 0.05
            # The last idle scan ages during a sweep. Check live feedback here.
            self._require_motion_enabled()
            client, axis = self._bound("z")
            if client.check_internal_status(axis, 4) != 1:
                raise HardwareError("Lift left its top switch during XY homing.")
            now = time.monotonic()
            if now >= deadline:
                raise HardwareError("Timed out during "
                                    f"{'negative' if phase == 0 else 'positive'}-limit XY homing pass.")
            for name in list(moving):
                client, axis = self._bound(name)
                switch_hit = self._switches(name)[phase] == 0
                position, velocity = client.read_registers(axis, (1, 7))
                client._notify_position(axis, position)  # live display and twin
                if switch_hit:
                    if velocity == 0:
                        del moving[name]
                        continue
                    switch_hit_at.setdefault(name, now)
                if name in switch_hit_at:
                    if now - switch_hit_at[name] >= XY_STALL_S:
                        raise HardwareError(f"{name.upper()} did not settle at its reference switch.")
                    continue
                start, last, since, reply = moving[name]
                if position != last:
                    moving[name] = [start, position, now, reply]
                elif now - since >= XY_STALL_S:
                    check_home_travel(client, axis, name.upper(), start, position, reply)
                    raise HardwareError(f"{name.upper()} stopped at {position} before its reference switch.")

    @exclusive
    def home(self, name, *, confirmed=False):
        self._ready()
        if name not in ("xy", "z", "turn"):
            raise HardwareError("Unknown reference.")
        names = tuple(k for k in XY if k in self.motors.axes) if name == "xy" else (name,)
        if not names or set(names) - self.motors.axes.keys():
            raise HardwareError("Requested axis is not configured. Check Ports.")
        if name == "xy":
            self._clearance()
        if name != "z" and confirmed is not True:
            raise HardwareError("Confirm the empty rod or physical turn reference first.")
        self.homed.difference_update(names)

        def reference():
            if name == "xy":
                self._home_xy(names)
            elif name == "z":
                client, axis = self._bound(name)
                result = client.home_to_top(axis)
                self._read()
                if not result.success or not self.top or abs(self.positions["z"]) > 150:
                    raise HardwareError("Lift home did not verify top switch and zero.")
            else:
                client, axis = self._bound(name)
                client.relabel_turning_zero(axis)
                self._read()
                if abs(self.positions["turn"]) >= 10:
                    raise HardwareError("Turn zero did not verify.")
        self._run("Homing", dict.fromkeys(names, 0), reference, confirmed=confirmed)
        with self._arm_lock:
            if self.armed:
                self.homed.update(names)

