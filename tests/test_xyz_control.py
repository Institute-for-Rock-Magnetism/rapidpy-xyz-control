from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6 import QtCore, QtGui, QtTest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from rapidpy_common.twin.model import Axis
from rapidpy_common.hardware import HardwareError
from rapidpy_common.hardware_safety import HardwareSafetyError, HardwareSafetyStore
from rapidpy_common.layout_store import load_tabbed_layout
from xyz_control.controller import XYZController
from xyz_fakes import GuiRig, Rig
from rapidpy_common.tests.af_fakes import other_process

Qt = QtCore.Qt
QTest = QtTest.QTest


class ControllerTests(Rig, unittest.TestCase):
    def test_profile_and_motor_bindings(self):
        self.assertFalse(self.connections)
        self.c.connect()
        self.assertEqual(self.connections, [(f"COM{i}", 57600) for i in range(31, 35)])
        self.assertEqual(self.c.motors.bound["turn"].address, 19)
        self.assertEqual(self.c.station.limits["z"], (-3499, 0))
        self.assertFalse(self.c.armed)
        self.c.disconnect()
        self.assertFalse(self.c.motors.bound)

    def test_moves_beside_the_usb234_valves_with_the_station_safety_file(self):
        motors = XYZController().motors  # the store the installed app uses
        with motors.store.valves.operation_lease():
            with motors.store.operation_lease():
                pass
            with self.assertRaises(HardwareSafetyError), HardwareSafetyStore(motors.store.path).operation_lease():
                self.fail("Only XYZ Control may run beside the valves.")

    def test_duplicate_and_ambiguous_local_settings_fail_closed(self):
        import json
        from xyz_control.settings import XYZ_PATH
        original = XYZ_PATH.read_text()
        for change in ("duplicate", "ambiguous", "bad address"):
            saved = json.loads(original)
            if change == "duplicate":
                saved["ports"]["turn"] = saved["ports"]["z"]
                saved["addresses"]["turn"] = saved["addresses"]["z"]
            elif change == "ambiguous":
                saved["calibrations"]["1"] = saved["calibrations"]["46"]
            else:
                saved["addresses"]["x"] = 0
            XYZ_PATH.write_text(json.dumps(saved))
            with self.assertRaisesRegex(HardwareError, "Not configured"):
                self.create().connect()
        self.assertFalse(self.connections)

    def test_xy_requires_configured_z_even_before_reference(self):
        s = self.c.settings
        self.c.save_ports(dict(s.ports, z=""), s.addresses)
        self.c.connect()
        self.c.arm()
        for action in (lambda: self.c.home("xy", confirmed=True), lambda: self.c.jog("x", 1),
                       lambda: self.c.move(self.c.station.target(3))):
            with self.assertRaisesRegex(HardwareError, "Z is not configured"):
                action()
        with self.assertRaisesRegex(HardwareError, "not configured"):
            self.c.home("z")
        self.c.home("turn", confirmed=True)
        self.c.move({"turn": 20})
        self.assertEqual(self.moves, [(2, 20)])
        self.c.stop()
        self.assertCountEqual(self.halts, [1, 2, 4])
        self.c.disconnect()

    def test_disarmed_unhomed_and_stale(self):
        self.c.connect()
        with self.assertRaisesRegex(HardwareError, "armed"):
            self.c.home("z")
        self.c.arm()
        with self.assertRaisesRegex(HardwareError, "not homed"):
            self.c.move({"turn": 100})
        with self.assertRaisesRegex(HardwareError, "Confirm"):
            self.c.home("turn")
        self.now += 3
        self.assertEqual(self.c.state, "Stale reading")
        with self.assertRaisesRegex(HardwareError, "Stale"):
            self.c.home("z")
        self.assertFalse(self.moves)

    def test_lease_held_elsewhere(self):
        self.c.connect()
        self.c.arm()
        self.stops.clear()
        other = HardwareSafetyStore(self.store.path)
        with other.operation_lease(), self.assertRaises(HardwareSafetyError):
            self.c.home("z")
        self.assertFalse(self.stops)
        self.assertFalse(self.c.armed)
        self.assertFalse(self.moves)

    def test_foreign_journal_blocks_arming(self):
        self.c.connect()
        other = HardwareSafetyStore(self.store.path)
        other.begin("motion_diagnostic", {"owner_app": "rapid_main"}, {})
        self.assertEqual(self.c.pending().kind, "foreign")
        with self.assertRaisesRegex(HardwareSafetyError, "RAPID"):
            self.c.arm()
        self.assertIsNone(self.c.pending().state["record"])
        self.assertFalse(self.moves)

    def test_xy_homing_starts_x_and_y_together_like_vb6(self):
        self.c.connect()
        self.c.arm()
        self.c.home("z")
        self.waits = []
        self.c.home("xy", confirmed=True)
        xy = [(motor, wait) for motor, wait in self.waits if motor in (1, 4)]
        # Negative pass X, Y then positive pass X, Y; nothing waits for a stop.
        self.assertEqual([motor for motor, _ in xy], [1, 4, 1, 4])
        self.assertFalse(any(wait for _, wait in xy))
        self.assertEqual(self.c.homed >= {"x", "y"}, True)

    def test_xy_homing_keeps_polling_a_long_sweep_until_the_axis_stops(self):
        self.c.connect()
        self.c.arm()
        self.c.home("z")
        client, axis = self.c._bound("x")
        move_motor = client.move_motor
        read_registers = client.read_registers
        sweep = None
        durations = []

        def move(motor, distance, speed, **options):
            nonlocal sweep
            self.assertIsNone(sweep, "dispatched the next pass before X settled")
            start, edge = self.raw[axis.motor_id], client.edge
            result = move_motor(motor, distance, speed, **options)
            sweep = (self.now, start, client.edge, -4000 if distance < 0 else 120)
            self.raw[axis.motor_id], client.edge = start, edge
            return result

        def sleep(seconds):
            nonlocal sweep
            self.now += seconds
            if sweep is None:
                return
            start_time, start, target_edge, target = sweep
            elapsed = self.now - start_time
            self.raw[axis.motor_id] = start + round((target - start) * min(elapsed / 2.5, 1))
            if elapsed >= 2.25:
                client.edge = target_edge
            if elapsed >= 2.5:
                durations.append(elapsed)
                sweep = None

        def registers(motor, numbers):
            position, velocity = read_registers(motor, numbers)
            return position, 1 if sweep is not None else velocity

        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=sleep)
        with (patch("xyz_control.controller.time", clock), patch.object(client, "move_motor", move),
              patch.object(client, "read_registers", registers)):
            self.c.home("xy", confirmed=True)
        self.assertEqual(len(durations), 2)
        self.assertEqual(self.c.load_counts["x"], -4120)
        self.assertEqual(self.c.positions["x"], 0)
        self.assertTrue({"x", "y"} <= self.c.homed)

    def test_cup_move_starts_x_and_y_together_like_vb6(self):
        self.ready()
        self.waits, self.notified = [], []
        self.stops.clear()
        target = dict(zip(("x", "y"), self.c.station.table.xy_home))
        target = {"x": target["x"] + 500, "y": target["y"] - 400}
        self.c.move(target)
        self.assertEqual(self.waits, [(1, False), (4, False)])
        # Both axes are polled on every pass, so the twin follows X and Y together.
        polled = [motor for motor, _ in self.notified]
        self.assertEqual(polled[:2], [1, 4])
        # The joint wait stops each XY axis, then the journal verifies every axis.
        self.assertEqual(sorted(self.stops[:2]), [1, 4])
        self.assertEqual({k: self.c.positions[k] for k in target}, target)

    def test_cup_move_retries_at_half_speed_then_reports_slop(self):
        self.ready()
        self.short = 1  # X stops 200 counts short every time
        self.speeds = []
        target = {"x": self.c.positions["x"] + 1000, "y": self.c.positions["y"]}
        with self.assertRaisesRegex(HardwareError, "Unacceptable slop.*X at"):
            self.c.move(target)
        speeds = [speed for motor, speed in self.speeds if motor == 1]
        self.assertEqual(speeds[1], round(.5 * speeds[0]))

    def test_cup_move_accepts_the_short_settle_seen_on_the_bench(self):
        # Bench, cup 47: X from -4 to target 50 settled at 8, also after the
        # half-speed retry. VB6 never fails XY slop; RapidPy accepts 10% of OneStep.
        self.ready()
        self.short, self.short_by = 1, 42
        target = self.c.station.target(47)
        self.c.move(target)
        self.assertEqual(self.moves, [(1, target["x"]), (4, target["y"])] * 2)
        self.assertEqual(self.c.positions["x"], target["x"] - 42)
        self.assertEqual(self.c.station.observed_slot(self.c.positions), 47)
        self.c.move({"z": self.c.station.settings.target_raw})  # lowering is allowed over cup 47

    def test_lift_lowers_only_over_a_cup(self):
        self.ready()
        reach = self.c.station.align_reach()
        cup = self.c.station.target(46)
        for offset, allowed in ((round(.9 * reach), True), (round(1.5 * reach), False)):
            with self.subTest(offset=offset):
                self.c.move({"z": 0})
                self.c.move({"x": cup["x"] + offset, "y": cup["y"] - offset})
                if allowed:
                    self.c.move({"z": -100})
                else:
                    with self.assertRaisesRegex(HardwareError, "aligned over one calibrated hole"):
                        self.c.move({"z": -100})

    def test_load_is_a_vb6_switch_search_to_the_negative_corner(self):
        self.ready()
        self.c.move(self.c.station.target(12))
        self.moves.clear()
        client, _ = self.c._bound("x")
        move_motor = client.move_motor
        options = []

        def move(axis, target, speed, **kw):
            options.append((axis.motor_id, target, speed, kw.get("stop_enable"), kw.get("relative_mode")))
            return move_motor(axis, target, speed, **kw)

        with patch.object(client, "move_motor", move):
            self.c.move_to_load()
        corner, speed = self.c.station.motion.xy_corner_distance, self.c.station.motion.changer_speed
        self.assertEqual(self.moves, [(1, corner), (4, corner)])
        self.assertEqual(options, [(1, corner, speed, -1, True)])
        self.assertEqual(self.c.state, "Idle")

    def test_cup_move_refreshes_admission_after_a_long_x_retry(self):
        self.ready()
        self.short = 1
        client, _ = self.c._bound("x")
        move_motor = client.move_motor

        def move(axis, target, speed, **options):
            if options["wait_for_stop"]:
                self.now += 3
                self.short = None
            return move_motor(axis, target, speed, **options)

        target = {"x": self.c.positions["x"] + 1000, "y": self.c.positions["y"]}
        with patch.object(client, "move_motor", move):
            self.c.move(target)
        self.assertEqual(self.moves, [(1, target["x"]), (4, target["y"])] * 2)

    def test_stalled_xy_axis_fails_homing_with_the_motor_reply(self):
        self.c.connect()
        self.c.arm()
        self.c.home("z")
        self.stalled = 4  # Y acknowledges but never moves
        with patch("xyz_control.controller.XY_STALL_S", 0):
            with self.assertRaisesRegex(HardwareError, "Y did not move"):
                self.c.home("xy", confirmed=True)
        self.assertNotIn("y", self.c.homed)

    def test_xy_requires_both_top_switch_and_near_zero_even_for_home(self):
        self.ready()
        for self.top, self.raw[3] in ((False, 0), (True, -300)):
            self.c.poll()
            for action in (lambda: self.c.jog("y", 10), lambda: self.c.home("xy", confirmed=True)):
                with self.assertRaisesRegex(HardwareError, "clearance"):
                    action()
        self.assertFalse(self.moves)

    def test_clearance_lost_between_preview_and_journal_admission(self):
        self.ready()
        self.top = False
        with self.assertRaisesRegex(HardwareError, "clearance"):
            self.c.move({"x": 10})
        self.assertFalse(self.moves)
        self.assertFalse(self.c.armed)
        self.assertEqual(self.c.state, "Faulted")
        self.assertIsNone(self.store.pending())

    def test_descent_checks_alignment_and_all_targets_check_limits(self):
        self.ready()
        self.raw[1] = 400
        self.c.poll()
        with self.assertRaisesRegex(HardwareError, "hole"):
            self.c.jog("z", -2000)
        for axis, value in (("x", 99999), ("y", -99999), ("z", -3500), ("turn", 8001)):
            with self.assertRaisesRegex(HardwareError, "soft limits"):
                self.c.move({axis: value})
        self.assertFalse(self.moves)
        self.c.move(self.c.station.target(46))
        self.c.move({"z": -3000})
        self.assertEqual(self.moves[-1], (3, -3000))
        self.assertIsNone(self.store.pending())
        self.assertTrue(self.store.read()["record"]["safe_state_confirmed"])

    def test_connect_reenables_every_driver_and_stop_never_disables_one(self):
        # SilverMax HLT disables the driver: later moves are ACKed but never turn.
        self.c.connect()
        self.assertCountEqual(self.enabled, [1, 2, 3, 4])
        self.c.stop()
        self.assertCountEqual(self.halts, [1, 2, 3, 4])
        self.assertEqual(getattr(self, "hlt", []), [])

    def test_xyz_client_cancel_stops_without_halt(self):
        from xyz_control.telemetry import TelemetryClient
        client = TelemetryClient()
        with patch.object(client, "stop_immediately", return_value="* 10") as stop, \
                patch.object(client, "halt") as halt:
            client._motion_cancel_check = lambda: True
            with self.assertRaises(HardwareError):
                client._check_motion_cancel(self.c.station.axes["x"])
        stop.assert_called_once()
        halt.assert_not_called()

    def test_stop_always_attempts_every_controller(self):
        self.c.connect()
        self.failed_port = "COM31"
        with self.store.operation_lease(), self.assertRaisesRegex(HardwareSafetyError, "Halt unverified"):
            self.c.stop()
        self.assertCountEqual(self.halts, [1, 2, 3, 4])
        self.assertEqual(self.hlt, [1])  # HLT only as the fallback when STP fails
        self.assertFalse(self.c.armed)

    def test_jog_refuses_drift_before_dispatch(self):
        self.ready()
        self.raw[2] = 400
        with self.assertRaisesRegex(HardwareError, "changed before jog"):
            self.c.jog("turn", 10)
        self.assertFalse(self.moves)

    def test_changed_alignment_under_lease_blocks_descent(self):
        self.ready()
        self.raw[1] = 200
        with self.assertRaisesRegex(HardwareError, "calibrated hole"):
            self.c.move({"z": -1000})
        self.assertFalse(self.moves)

    def test_invalid_velocity_invalidates_reference(self):
        self.ready()
        self.velocity = 1
        with self.assertRaises(HardwareError):
            self.c.poll()
        self.assertFalse(self.c.homed)
        self.assertFalse(self.c.armed)


class TwinTests(GuiRig, unittest.TestCase):
    def test_live_tester_blocks_connections_and_motion(self):
        with other_process("adwin_comms") as (owner, _):
            self.store.begin("af_diagnostic", {"action": "manual_output"}, {})
            w = self.window()
            self.assertIn(f"(PID {owner['pid']})", w.safety.label.text())
            self.assertFalse(w.connection.isEnabled())
            self.assertFalse(w.arm.isEnabled())
            self.assertFalse(any(p.commands.isEnabled() for p in w.controls.values()))
            self.assertFalse(self.connections)

    def test_unconfigured_window(self):
        s = self.c.settings
        self.c.save_ports(dict.fromkeys(s.ports, ""), s.addresses)
        w = self.window()
        self.assertIn("Ports", w.warning.label.text())
        self.assertTrue(w.ports_button.isEnabled())
        self.assertFalse(w.connection.isEnabled())
        self.assertFalse(any(p.commands.isEnabled() for p in w.controls.values()))
        self.assertFalse(self.connections)

    def test_drag_snap_nudge_cancel_and_enter(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["z"])
        self.app.processEvents()
        side = w.cutaway
        for target in (-2000, 0, -3000):
            QTest.mousePress(side, Qt.LeftButton, pos=side.point(0).toPoint())
            p = side.point(target).toPoint() + QtCore.QPoint(0, 2)
            QTest.mouseMove(side, p)
            QTest.mouseRelease(side, Qt.LeftButton, pos=p)
            self.assertEqual(w.ghost, {"z": target})
        QTest.keyClick(side, Qt.Key_Up)
        self.assertEqual(w.ghost, {"z": -2999})
        wheel = QtGui.QWheelEvent(p, p, QtCore.QPoint(), QtCore.QPoint(0, -120),
                                  Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        self.app.sendEvent(side, wheel)
        self.assertEqual(w.ghost, {"z": -3000})
        QTest.keyClick(side, Qt.Key_Escape)
        self.assertFalse(w.ghost)
        QTest.mouseClick(side, Qt.LeftButton, pos=p)
        self.assertFalse(self.moves)
        QTest.keyClick(side, Qt.Key_Return)
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(3, -3000)])

    def test_live_readback_and_auto_track(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["z"])
        w.workspace.toggle("lift")
        self.raw[3], self.top = -1000, False
        w._poll()
        self.wait(lambda: not w._busy())
        self.assertFalse(w.workspace.collapsed["lift"])
        self.assertEqual(w.cutaway.actual, -1000)
        lift = next(view for view in w.presenter.view.axes if view.axis == Axis.LIFT)
        self.assertEqual(lift.position, -10.)
        w.track.setChecked(False)
        w.workspace.toggle("lift")
        self.raw[3] = -1100
        w._poll()
        self.wait(lambda: not w._busy())
        self.assertTrue(w.workspace.collapsed["lift"])
        self.assertEqual(w.rows["z"][0].text(), "-1100")

    def test_unverified_close_keeps_stop_and_recovery_available(self):
        self.c.connect()
        w = self.window()
        self.velocity = 1
        try:
            w.close()
            self.wait(lambda: not w._busy())
            self.assertTrue(w.isVisible())
            self.assertTrue(w.stop_button.isEnabled())
            self.assertTrue(self.c.motors.bound)
            self.assertEqual(self.c.pending().kind, "own")
            self.assertTrue(w.safety.recover_button.isVisible())
        finally:
            self.velocity = 0
        w.safety.recover_button.click()
        self.wait(lambda: not w._busy())
        self.assertIsNone(self.store.pending())

    def test_close_during_move_cancels_before_next_leg_and_verifies_all(self):
        self.ready()
        w = self.window()
        self.block = Event()
        w._move({"x": 500, "y": 600})
        self.wait(self.block.is_set)
        w.refresh()
        self.assertEqual(w.rows["x"][0].text(), "250")
        self.assertTrue(w.stop_button.isEnabled())
        self.assertEqual(self.c.state, "Moving")
        with self.assertRaises(HardwareError):
            self.c.poll()
        with self.assertRaises(HardwareSafetyError), self.store.operation_lease():
            self.fail("motion must own the lease")
        w.close()
        self.wait(lambda: not w.isVisible())
        self.assertCountEqual(self.halts, [1, 2, 3, 4])
        self.assertEqual(self.moves, [(1, 500)])
        self.assertFalse(self.c.motors.bound)
        with self.store.operation_lease():
            self.assertIsNone(self.store.pending())
        self.assertIsNotNone(load_tabbed_layout(w.layout_path, w.workspaces))


    def test_background_poll_never_disables_controls_and_clicks_wait_for_it(self):
        self.ready()
        w = self.window()
        w._job = "Poll"  # a poll is in flight
        w.refresh()
        self.assertTrue(w.arm.isEnabled())
        self.assertTrue(w.home_z.isEnabled())
        self.assertTrue(w.connection.isEnabled())
        w._home("z")  # clicked mid-poll: queued, not dropped
        self.assertEqual(w._queued[0], "Home Z")
        self.assertFalse(w.home_z.isEnabled())
        w._finished(None)  # the poll returns
        self.wait(lambda: not w._busy())
        self.assertIsNone(w._queued)
        self.assertIn("z", self.c.homed)

    def test_stop_drops_a_queued_click(self):
        self.ready()
        w = self.window()
        w._job = "Poll"
        w._home("z")
        w.stop()
        self.assertIsNone(w._queued)
        self.wait(lambda: not w._stopping)
        w._job = ""

    def test_connect_offers_home_all_when_switches_are_not_hit(self):
        self.top = False
        w = self.window()
        asked = []
        w.ask_home_all = lambda missing: asked.append(missing) or True
        w.connection.click()
        self.wait(lambda: self.c.homed == {"x", "y", "z", "turn"} - {"turn"})
        self.assertEqual(asked, [["z", "x", "y"]])
        self.assertTrue(self.c.armed)
        self.assertTrue(self.top)

    def test_header_home_all_works_from_any_tab(self):
        w = self.window()
        w.connection.click()
        self.wait(lambda: self.c.connected and not w._job)
        w.tabs.setCurrentIndex(w.tabs.count() - 1)
        w.refresh()
        self.assertTrue(w.home_all_button.isEnabled())
        asked = []
        w.ask_home_all = lambda missing: asked.append(missing) or True
        w.home_all_button.click()
        self.wait(lambda: {"x", "y", "z"} <= self.c.homed and not w._job)
        self.assertEqual(len(asked), 1)

    def test_declined_home_all_moves_nothing(self):
        self.top = False
        w = self.window()
        w.ask_home_all = lambda missing: False
        w.connection.click()
        self.wait(lambda: self.c.connected and not w._busy())
        QTest.qWait(50)
        self.assertFalse(self.c.homed)
        self.assertFalse(self.c.armed)
        self.assertFalse(self.moves)

    def test_no_offer_when_every_switch_is_hit(self):
        w = self.window()
        self.c._switches = lambda name: (1, 0)  # X and Y sitting on their home switches
        asked = []
        w.ask_home_all = lambda missing: asked.append(missing) or False
        w.connection.click()
        self.wait(lambda: self.c.connected and not w._busy())
        QTest.qWait(50)
        self.assertEqual(self.c.home_switches, {"z": True, "x": True, "y": True})
        self.assertFalse(asked)
