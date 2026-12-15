"""Read-only, best-effort telemetry. No GUI, command lane or safety lease."""
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
import logging
from threading import Event, Lock, Thread, local
import time

from rapidpy_common.hardware import MotorSerialClient, MotorTelemetry


class Deferred(Exception):
    """The foreground owns the port or sampling has been suspended."""


class TelemetryClient(MotorSerialClient):
    """Give ordinary queries (including a direct halt) priority at every RRG."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._reader = local()
        self._priority = Lock()
        self._foreground = 0

    def sample(self, axis, allowed):
        self._reader.allowed = allowed
        try:
            return self.read_telemetry(axis, background=True)
        finally:
            self._reader.allowed = None

    def cancel_stop(self, axis):
        # HLT disables the SilverMax driver until EMD or a power cycle, so later
        # moves are ACKed but never turn the motor. VB6 sends HLT only from its
        # manual HALT! button; every automatic stop is STP.
        return self.stop_immediately(axis)

    def query_ascii(self, command):
        allowed = getattr(self._reader, "allowed", None)
        if allowed is None:
            # Advertise intent BEFORE waiting on the client's transaction lock.
            with self._priority:
                self._foreground += 1
            try:
                return super().query_ascii(command)
            finally:
                with self._priority:
                    self._foreground -= 1

        # No lock held between registers. Yield to position polls even when
        # waiting for a slot for the second query of the same sample.
        deadline = time.monotonic() + .16
        while allowed():
            with self._priority:
                acquired = not self._foreground and self._io_lock.acquire(blocking=False)
            if acquired:
                try:
                    if allowed():
                        return super().query_ascii(command)
                    raise Deferred
                finally:
                    self._io_lock.release()
            if time.monotonic() >= deadline:
                break
            time.sleep(.005)
        raise Deferred

    def _emit_trace(self, direction, payload, detail):
        # Homing evidence must contain only the command path's transactions.
        if getattr(self._reader, "allowed", None) is None:
            super()._emit_trace(direction, payload, detail)


@dataclass(frozen=True, slots=True)
class Reading:
    timestamp: float
    port: str
    sample: MotorTelemetry | None = None
    gap: str = ""
    event: str = ""


class Telemetry:
    """One daemon per physical port, round-robin on multi-drop connections."""

    def __init__(self, *, capacity=12500):
        self._lock = Lock()
        self._history = defaultdict(lambda: deque(maxlen=capacity))
        self._done = Event()
        self._gate = Lock()
        self._pauses = 0
        self.closing = Event()
        self.executing = Event()

    @contextmanager
    def paused(self):
        # Nested recovery, verification and closeout can overlap a STOP ALL.
        with self._gate:
            self._pauses += 1
        try:
            yield
        finally:
            with self._gate:
                self._pauses -= 1

    def clear(self):
        with self._lock:
            self._history.clear()

    def snapshot(self, names):
        with self._lock:
            return {name: tuple(self._history[name]) for name in names}

    def record(self, name, reading, session=None):
        with self._lock:
            if session is not None and session.is_set():
                return
            rows = self._history[name]
            rows.append(reading)
            while rows and rows[0].timestamp < reading.timestamp - 600:
                rows.popleft()

    def mark(self, axes, *, event="", gap="", timestamp=None):
        # Event annotations must not propagate a recorder failure to motion.
        try:
            now = time.monotonic() if timestamp is None else timestamp
            for name, axis in axes.items():
                self.record(name, Reading(now, axis.port, event=event, gap=gap))
        except Exception:
            logging.getLogger(__name__).exception("Cannot record motor telemetry marker")

    def shutdown(self):
        # Never join a sampler from a stop, closeout or command worker.
        self._done.set()

    def start(self, controller):
        self.shutdown()
        self._done = Event()
        ports = defaultdict(list)
        for name, axis in controller.motors.bound.items():
            ports[axis.port].append((name, axis))
        for port, axes in ports.items():
            client = controller.motors.clients[port]
            try:
                Thread(target=self._run, name=f"XYZ telemetry {port}", daemon=True,
                       args=(self._done, controller, client, axes)).start()
            except RuntimeError as exc:
                self.mark(dict(axes), gap=f"Sampler unavailable: {exc}")

    def _run(self, done, controller, client, axes):
        def allowed():
            return (not done.is_set() and not self.closing.is_set() and not self._pauses
                    and not controller._stopping.is_set() and controller.connected
                    and (not controller.active or (self.executing.is_set() and controller.armed)))

        # Leave the initial readback and immediate operator actions undisturbed.
        due = dict.fromkeys((name for name, _ in axes), time.monotonic() + .15)
        failures = defaultdict(int)
        while not done.is_set():
            if not allowed():
                done.wait(.04)
                continue
            for name, axis in axes:
                if not allowed() or time.monotonic() < due[name]:
                    continue
                start = time.monotonic()
                generation = controller._stop_number
                try:
                    if isinstance(client, TelemetryClient):
                        sample = client.sample(axis, lambda: generation == controller._stop_number and allowed())
                    else:  # In-memory motor implementations
                        sample = client.read_telemetry(axis)
                    row = Reading(sample.timestamp, axis.port, sample)
                except Deferred:
                    due[name] = start + .02
                    continue
                except Exception as exc:
                    failures[name] = min(failures[name] + 1, 5)
                    row = Reading(time.monotonic(), axis.port, gap=str(exc) or type(exc).__name__)
                    due[name] = row.timestamp + .25 * 2 ** (failures[name] - 1)
                else:
                    failures[name] = 0
                    due[name] = start + (.25 if name in controller.targets else .05)
                self.record(name, row, done)
            done.wait(max(.004, min(.04, min(due.values()) - time.monotonic())))
