"""Exercise XYZ's real command and trace paths against in-memory transports."""
from threading import Event
import unittest
from unittest.mock import patch

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from rapidpy_common.hardware import HardwareError
from rapidpy_common.tests.fakes import FakeSerial
from xyz_fakes import GuiRig


class _Wire(FakeSerial):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.internal = {"COM31": 0x30, "COM32": 0x20, "COM33": 0x10, "COM34": 0}[self.port]
        self.poll = b"# 10 0000 B012\r"
        self.release = None

    refuse_torque = False

    def read_until(self, terminator):
        command = self.writes[-1].decode().strip().split(" ", 1)[1]
        if command == "0":
            return self.poll
        if command == "20":
            return f"# 10 0014 {self.internal:04X}\r".encode()
        if command == "12 1 7":
            return b"# 10 000C 0000 0000 0000 0000\r"
        if command == "12 7":
            return b"# 10 000C 0000 0000\r"  # velocity register: stopped
        if command == "12 1":
            return b"# 10 000C 0000 0000\r"
        if command == "12 0 1 6 7":
            return b"# 10 000C 0000 000A 0000 0009 FFFF FFFF FFFE 0003\r"
        if command == "12 9":
            return b"# 10 000C FFFF FFFA\r"
        if command.startswith("149 ") and self.refuse_torque:
            return b"! 10 0095 0004\r"
        if command.startswith("134 "):
            if self.release is not None:
                self.release.wait(5)
            self.internal = 0x10
            return b"# 10 0086\r"
        if command.startswith("135 "):
            return b"# 10 0087\r"  # No change in position or switches.
        return super().read_until(terminator)


class MotorDiagnosticsTests(GuiRig, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("rapidpy_common.hardware.serial.Serial", side_effect=_Wire))
        self.c.motors.client_factory = self.c._client
        settings = self.c.settings
        self.c.save_ports(settings.ports, dict.fromkeys(settings.addresses, 16))

    def test_connect_sets_lift_torque_limits_like_vb6(self):
        self.c.connect()
        sent = {port: [w.decode().strip() for w in client._serial.writes]
                for port, client in self.c.motors.clients.items()}
        percent = self.c.station.motion.updown_torque_factor
        native = percent * round(.01 * self.c.station.motion.updown_max_torque)
        lift = self.c.station.axes["z"].port
        self.assertIn(f"@16 149 {native} {native} {native} {native}", sent[lift])
        for port, lines in sent.items():
            if port != lift:
                self.assertFalse(any(" 149 " in line for line in lines), port)

    def test_lift_torque_is_sent_before_the_first_lift_read_like_vb6(self):
        self.c.connect()
        lift = self.c.motors.clients[self.c.station.axes["z"].port]._serial
        lines = [w.decode().strip() for w in lift.writes]
        first_149 = next(i for i, line in enumerate(lines) if " 149 " in line)
        self.assertEqual(lines[:first_149], ["@255 173 416"])

    def test_refused_lift_torque_is_reported_but_connect_continues_like_vb6(self):
        notes = []
        self.c.home_trace = notes.append
        with patch.object(_Wire, "refuse_torque", True):
            self.c.connect()
        self.assertTrue(self.c.motors.bound)
        self.assertTrue(any("lift torque" in note and "refused" in note for note in notes), notes)

    def test_status_disarmed_reads_only_and_survives_one_failed_word(self):
        w = self.window()
        self.assertFalse(w.status_button.isEnabled())
        self.c.connect()
        w.refresh()
        self.assertTrue(w.status_button.isEnabled())
        wires = [client._serial for client in self.c.motors.clients.values()]
        for wire in wires:
            wire.writes.clear()
        wires[0].poll = b"! 10 0000 0004\r"
        original = self.store.read()
        self.now += 1
        w.status_button.click()
        self.wait(lambda: not w._busy())
        for wire in wires:
            self.assertEqual(wire.writes, [b"@16 0\r\n", b"@16 20\r\n",
                                           b"@16 12 0 1 6 7\r\n", b"@16 12 9\r\n"])
        lines = [line for line in w.console.edit.toPlainText().splitlines() if "polling status" in line]
        self.assertEqual(len(lines), 4)
        self.assertIn("X COM31 @16", lines[0])
        self.assertIn("! 10 0000 0004", lines[0])
        self.assertIn("negative b4=released", lines[0])
        self.assertIn("home b6=hit", lines[1])
        self.assertIn("polling status 0xB012; internal status 0x0010", lines[2])
        self.assertIn("top b4=hit", lines[2])
        self.assertIn("TURN COM34 @16", lines[3])
        for line in lines:
            for field in ("position=9", "target=10", "velocity=-2/3", "position error=-1", "torque=-6"):
                self.assertIn(field, line)
        self.assertFalse(self.c.armed)
        self.assertEqual(self.c.last_read, 10.)
        self.assertEqual(self.store.read(), original)
        self.assertNotIn(" TX ", w.console.edit.toPlainText())

    def test_live_z_trace_in_home_all_then_xy_stall_stops_search(self):
        self.c.connect()
        lift = self.c.motors.clients["COM33"]._serial
        lift.internal = 0
        lift.release = Event()
        w = self.window()
        w._start("Home all", self.c.home_all)
        log = w.console.edit.toPlainText
        try:
            self.wait(lambda: "Z COM33 TX @16 134 " in log())
            self.assertFalse(w.status_button.isEnabled())
            self.assertTrue(w.stop_button.isEnabled())
            self.assertNotIn("X COM31 TX", log())
            with self.assertRaisesRegex(HardwareError, "active operation"):
                self.c.motor_status()
        finally:
            lift.release.set()
        self.wait(lambda: not w._busy())
        self.assertIn("Z COM33 RX # 10 0086", log())
        self.assertIn("Z COM33 TX @16 145", log())
        self.assertIn("X COM31 TX @16 135 ", log())
        self.assertIn("X COM31 RX # 10 0087", log())
        self.assertIn("X did not move (start 0, end 0). Motor replied # 10 0087; "
                      "polling status 0xB012; internal status 0x0030.", log())
        self.assertIn("Y COM32 TX @16 135", log())  # VB6 HomeToCenter starts X and Y together
        self.assertFalse(self.c.armed)
        self.assertFalse(self.c.homed)
        self.assertTrue(w.status_button.isEnabled())
        self.assertIsNone(self.store.pending())
        before = log().count(" TX ")
        w.status_button.click()
        self.wait(lambda: not w._busy())
        self.assertEqual(log().count(" TX "), before)
        self.assertIn("X did not move", self.c.fault)
