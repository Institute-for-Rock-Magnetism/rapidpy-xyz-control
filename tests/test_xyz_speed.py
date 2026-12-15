"""Manual speed settings, with isolated XYZ snapshots and in-memory motors."""
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from PySide6 import QtCore, QtTest, QtWidgets

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from changer_xy_control.changer_xy_control.app import MainWindow as Changer
from rapidpy_common.hardware import HardwareError, MotorControllerConfig, MotorSerialClient
from updown_control.app import MainWindow as UpDown
from xyz_control import settings
from xyz_control.speed import speed_scales, velocity_raw_scale, xy_counts_per_cm
from xyz_fakes import GuiRig, Rig, profile


def station_motion():
    return dict(turning_motor_full_rotation=-8000, turning_motor_1rps=16_000_000,
                changer_speed=10_000_000, turner_speed=3_000_000, lift_speed_fast=35_000_000)


def legacy_math(window, methods, **values):
    # Bind the original methods without constructing either legacy GUI.
    obj = SimpleNamespace(**values)
    for name in methods:
        setattr(obj, name, getattr(window, name).__get__(obj))
    return obj


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.motion = MotorControllerConfig(**station_motion())
        self.cups = profile().motor_station.xy_positions
        self.scales = speed_scales(station_motion(), self.cups, 961)

    def test_lift_matches_updown(self):
        z = self.scales["z"]
        legacy = legacy_math(UpDown, ("_counts_per_cm", "_velocity_raw_scale",
                                      "_position_counts_per_second_to_raw_velocity",
                                      "_raw_velocity_to_position_counts_per_second",
                                      "_estimated_speed_cm_per_second", "_default_z_speed_raw"),
                             settings_profile=SimpleNamespace(motion_defaults=self.motion, updown_motor_1cm=961))
        self.assertEqual(velocity_raw_scale(station_motion()), 2000)
        self.assertEqual(velocity_raw_scale(dict(station_motion(), turning_motor_1rps=0)), 2000)
        self.assertEqual(z.to_raw(1), legacy._default_z_speed_raw())
        self.assertEqual(z.to_raw(1), 1_922_000)
        for raw in (96_100, 1_922_000, 10_234_567, z.cap):
            self.assertEqual(z.position_counts_per_second(raw), legacy._raw_velocity_to_position_counts_per_second(raw))
            self.assertAlmostEqual(z.physical(raw), legacy._estimated_speed_cm_per_second(raw))
            self.assertEqual(z.to_raw(z.physical(raw)), raw)

    def test_tray_matches_changer(self):
        xy = self.scales["xy"]
        legacy = legacy_math(Changer, ("_velocity_raw_scale", "_position_counts_per_second_to_raw_velocity",
                                       "_xy_pitch_counts", "_xy_counts_per_cm", "_xy_command_speed_for_cm_per_second"),
                             SLOT_MIN=1, motion_defaults=self.motion,
                             _calibration_map=lambda: {int(k): pair for k, pair in self.cups.items()})
        self.assertAlmostEqual(xy_counts_per_cm(self.cups), legacy._xy_counts_per_cm()[2])
        for speed in (.25, 1., 2.345, 9.):
            raw = legacy._xy_command_speed_for_cm_per_second(speed)
            self.assertEqual(xy.to_raw(speed), raw)
            self.assertAlmostEqual(xy.physical(raw), speed, places=5)
        fallback = speed_scales(station_motion(), {}, 0)
        self.assertTrue(fallback["xy"].reference_only)
        self.assertEqual(fallback["xy"].physical(xy.cap), 10.)
        with self.assertRaisesRegex(ValueError, "UpDownMotor1cm"):
            fallback["z"].check(1_000_000, [.05, 10])

    def test_turn_and_inward_rounding(self):
        turn = self.scales["turn"]
        self.assertEqual(turn.to_raw(90), 4_000_000)
        self.assertEqual(turn.physical(3_000_000), 67.5)
        self.assertEqual(turn.rev_per_second(3_000_000), .1875)
        self.assertEqual(turn.raw_bounds(turn.default_limits()), (44_445, 16_000_000))
        self.assertEqual(turn.raw_bounds([turn.physical(1), 360]), (1, 16_000_000))
        with self.assertRaisesRegex(ValueError, "no whole"):
            turn.raw_bounds([1, 1.000001])

    def test_caps_and_invalid_limits(self):
        for scale in self.scales.values():
            maximum = scale.physical(scale.cap)
            self.assertEqual(scale.raw_bounds([scale.physical(1), maximum]), (1, scale.cap))
            for pair in ([0, 1], [-1, 1], [1, 1], [2, 1], [1, maximum + .0001], [1, float("nan")],
                         [1, float("inf")], ["0", 2], None):
                with self.subTest(group=scale.group, pair=pair), self.assertRaises(ValueError):
                    scale.raw_bounds(pair)
        self.assertEqual(self.scales["z"].raw_bounds([.05, 10]), (96_100, 19_220_000))
        capped = speed_scales(dict(station_motion(), changer_speed=1_000_000, lift_speed_fast=1_922_000),
                              self.cups, 961)
        self.assertEqual(capped["z"].default_limits(), [.05, 1])
        self.assertEqual(capped["xy"].raw_bounds(capped["xy"].default_limits())[1], 1_000_000)


class ManualSpeedTests(Rig, unittest.TestCase):
    def test_first_launch_without_saved_velocity_uses_five_cm_per_second(self):
        settings.XYZ_PATH.unlink()
        settings.UPDOWN_PATH.write_text("{}")
        self.ini.write_text(self.ini.read_text().replace("UpDownMotor1cm=100",
                                                          "UpDownMotor1cm=961\nTurningMotor1rps=16000000"))
        self.assertEqual(self.create().settings.z_velocity_raw, 9_610_000)  # 5 cm/s at 961 counts/cm

    def test_snapshot_migration_and_persistence(self):
        data = json.loads(settings.XYZ_PATH.read_text())
        for key in ("speed_limits", "xy_velocity_raw", "turn_velocity_raw"):
            del data[key]
        data["controller"].update(station_motion())
        data["lift_counts_per_cm"] = 961
        settings.XYZ_PATH.write_text(json.dumps(data))
        c = self.create()
        self.assertEqual(c.settings.xy_velocity_raw, 10_000_000)
        self.assertEqual(c.settings.turn_velocity_raw, 3_000_000)
        self.assertEqual(c.settings.z_velocity_raw, self.lift["z_velocity_raw"])
        self.assertEqual(c.settings.speed_limits, dict(z=[.05, 10], xy=[.1, 10], turn=[1, 360]))
        # The fake pitch makes ChangerSpeed faster than 10 cm/s. Never silently clamp it.
        self.c = c
        self.ready()
        with self.assertRaisesRegex(HardwareError, "speed limits"):
            c.move(c.station.target(1))
        self.assertFalse(self.moves)
        c.save_speed("xy", 1_000_000)
        c.save_speed_limits({"z": [.2, 12.]})
        self.assertEqual(self.create().settings, c.settings)

    def test_invalid_edits_atomic_and_controller_refuses_unsafe_commands(self):
        c = self.c
        original = settings.XYZ_PATH.read_bytes()
        with self.assertRaises(ValueError):
            c.save_speed_limits({"z": [.2, 1.], "turn": [1, 361]})
        with self.assertRaises(ValueError):
            c.save_speed("turn", 0)
        self.assertEqual(original, settings.XYZ_PATH.read_bytes())
        self.ready()
        for group, name in (("xy", "x"), ("xy", "y"), ("turn", "turn"), ("z", "z")):
            scale = c.station.speeds[group]
            lo, hi = scale.raw_bounds(c.settings.speed_limits[group])
            for raw in (lo - 1, hi + 1, scale.cap + 1, True):
                c.settings = replace(c.settings, **{f"{group}_velocity_raw": raw})
                with self.assertRaisesRegex(HardwareError, "speed limits"):
                    c.jog(name, -1)
        self.assertFalse(self.moves)
        self.assertIsNone(self.store.pending())

    def test_configured_speeds_and_unmodified_homing(self):
        c = self.c
        motion = c.station.motion
        for group, speed in (("xy", 4_000_000), ("z", 1_200_000), ("turn", 3_000_000)):
            c.save_speed(group, speed)
        self.ready()
        self.assertEqual(self.speeds, [(i, motion.changer_speed) for i in (1, 4, 1, 4)])
        self.speeds.clear()
        c.move(c.station.target(17))
        c.jog("turn", 25)
        c.move({"z": -400})
        c.jog("z", 25)
        self.assertEqual(self.speeds, [(1, 4_000_000), (4, 4_000_000), (2, 3_000_000),
                                       (3, 1_200_000), (3, 1_200_000)])
        # Exercise the unchanged VB6 lift routine against a fake client at both depths.
        self.assertIs(motion, c.station.motion)
        for position, expected in ((-800, 8_500_000), (-200, 4_000_000)):
            client = Mock(config=motion)
            client.check_internal_status.side_effect = [0, 0, 1]
            client.read_position.side_effect = [position, position + 100, 0]
            client.move_motor.return_value.final_position = position + 100
            MotorSerialClient.home_to_top(client, c.station.axes["z"])
            self.assertEqual([call.kwargs["velocity"] for call in client.move_motor.call_args_list],
                             [expected, 2_500_000])

    def test_configured_retry_and_minimum(self):
        self.c.save_speed("xy", 4_000_000)
        self.ready()
        self.short = 1
        self.speeds.clear()
        with self.assertRaisesRegex(HardwareError, "slop"):
            self.c.jog("x", 500)
        self.assertEqual(self.speeds, [(1, 4_000_000), (1, 2_000_000)])

    def test_retry_below_minimum_is_refused(self):
        self.c.save_speed("xy", 4_000_000)
        self.c.save_speed_limits({"xy": [.5, 1.]})
        self.ready()
        self.short = 1
        self.speeds.clear()
        with self.assertRaisesRegex(HardwareError, "speed limits"):
            self.c.jog("x", 500)
        self.assertEqual(self.speeds, [(1, 4_000_000)])
        self.assertFalse(self.c.armed)


class SpeedEditorTests(GuiRig, unittest.TestCase):
    def setUp(self):
        super().setUp()
        s = self.c.settings
        replace(s, controller={**s.controller, **station_motion()}, lift_counts_per_cm=961,
                xy_velocity_raw=1_000_000, turn_velocity_raw=3_000_000,
                speed_limits=dict(z=[.05, 10.], xy=[.1, 10.], turn=[1, 360])).save()
        self.c = self.create()

    def test_live_both_directions_and_overview(self):
        w = self.window()
        for group, target, raw in (("z", 2., 3_844_000), ("turn", 90., 4_000_000), ("xy", 1., 596516)):
            w.tabs.setCurrentWidget(w.workspaces[group])
            row = w.controls[group].speed
            row.physical.setValue(target)
            self.assertEqual(row.raw.value(), raw)
            self.assertEqual(self.c.settings.velocity(group), raw)
            row.raw.selectAll()
            QtTest.QTest.keyClicks(row.raw, str(2 * raw))
            self.assertAlmostEqual(row.physical.value(), target * 2, places=5)
            QtTest.QTest.keyClick(row.raw, QtCore.Qt.Key_Return)
            self.assertEqual(self.c.settings.velocity(group), 2 * raw)
            for name in w.controls[group].names:
                self.assertIn(f"{2 * raw:,} raw", w.rows[name][-1].text())
                self.assertEqual(w.rows[name][-1].text().splitlines()[0], f"{target * 2:.1f} {row.scale.unit}")
            self.assertEqual(row.physical.decimals(), 1)
            self.assertIn(f"{target * 2:.1f} ", row.physical.text())
            self.assertIn(f"{2 * raw:,}", row.raw.text())
        self.assertEqual(self.c.settings, self.create().settings)
        self.assertFalse(self.connections)

    def test_rounded_maximum_saves_exact_cap_and_preserves_unedited_limits(self):
        scale = self.c.station.speeds["xy"]
        cap = 6.570636472061248
        scale = replace(scale, counts_per_unit=scale.cap / (cap * scale.raw_scale))
        self.c.station.speeds["xy"] = scale
        self.c.save_speed_limits({"xy": [.1, 5.]})
        w = self.window()
        w.limits_button.click()
        dialog = w.speed_dialog
        for fields in dialog.fields.values():
            for field in fields:
                self.assertIsInstance(field, QtWidgets.QDoubleSpinBox)
                self.assertEqual(field.decimals(), 1)
        self.assertEqual(dialog.layout().itemAtPosition(1, 3).widget().text(), "6.6")
        dialog.fields["xy"][1].setValue(6.6)
        dialog.save()
        maximum = scale.physical(scale.cap)
        self.assertEqual(self.c.settings.speed_limits["xy"], [.1, maximum])
        self.assertEqual(self.c.settings.speed_limits["z"], [.05, 10.])
        w.limits_button.click()
        self.assertEqual(w.speed_dialog.fields["xy"][1].text(), "6.6")
        w.speed_dialog.save()
        row = w.controls["xy"].speed
        self.assertIn("0.1–6.6 cm/s", row.allowed.text())
        row.physical.setValue(6.6)
        self.assertEqual(self.c.settings.velocity("xy"), scale.cap)
        self.assertEqual(self.c.settings.speed_limits["xy"][1], maximum)
        self.assertFalse(self.moves)

    def test_limits_dialog_rejects_then_blocks_and_recovers(self):
        w = self.window()
        w.limits_button.click()
        dialog = w.speed_dialog
        low, high = dialog.fields["z"]
        high.setValue(19)
        dialog.save()
        self.assertTrue(dialog.warning.isVisible())
        self.assertIn("35,000,000", dialog.warning.label.text())
        low.setValue(2)
        high.setValue(1)
        dialog.save()
        self.assertIn("minimum", dialog.warning.label.text())
        high.setValue(3)
        dialog.save()
        self.assertIsNone(w.speed_dialog)
        row = w.controls["z"].speed
        self.assertIn("outside", row.allowed.text())
        self.assertEqual(self.c.settings.z_velocity_raw, 1_922_000)
        row.physical.setValue(2.5)
        self.assertEqual(self.c.settings.z_velocity_raw, 4_805_000)
        self.assertEqual(row.raw.minimum(), 3_844_000)
        self.assertEqual(row.raw.maximum(), 5_766_000)
        self.assertFalse(self.moves)

    def test_partial_entry_and_background_poll(self):
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["z"])
        row = w.controls["z"].speed
        row.physical.selectAll()
        QtTest.QTest.keyClicks(row.physical, "2.5")
        self.assertEqual(row.raw.value(), 4_805_000)
        row.physical.selectAll()
        QtTest.QTest.keyClick(row.physical, QtCore.Qt.Key_Backspace)
        QtTest.QTest.keyClick(row.physical, QtCore.Qt.Key_Return)
        self.assertEqual(row.raw.value(), self.c.settings.z_velocity_raw)
        w._job = "Poll"
        row.raw.setValue(3_844_000)
        self.assertEqual(w._queued[0], "Save speed")
        self.assertEqual(self.c.settings.z_velocity_raw, 1_922_000)
        w._finished(None)
        self.wait(lambda: not w._busy())
        self.assertEqual(self.c.settings.z_velocity_raw, 3_844_000)
        self.assertEqual(row.physical.value(), 2.)
        self.assertFalse(self.moves)

    def test_xy_high_speed_cup_and_go_to(self):
        self.c.save_speed_limits({"xy": [.1, 14.]})
        self.c.save_speed("xy", 7_000_000)
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["xy"])
        w.preview(self.c.station.target(21), "Cup 21")
        w.commit()
        self.assertIn("cm/s", w.speed_dialog.text())
        w.speed_dialog.reject()
        self.assertFalse(self.moves)
        panel = w.controls["xy"]
        panel.destination.setValue(500)
        go = next(b for b in panel.commands.findChildren(QtWidgets.QPushButton) if b.text() == "Go to")
        go.click()
        w.speed_dialog.button(QtWidgets.QMessageBox.Yes).click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.speeds[-1], (1, 7_000_000))

    def test_high_speed_confirmation_for_jog_and_move_and_stop(self):
        self.c.save_speed_limits({"z": [.05, 12]})
        self.c.save_speed("z", 11 * 1_922_000)
        self.ready()
        w = self.window()
        box = QtWidgets.QMessageBox
        w._jog(w.controls["z"], -1)
        self.assertTrue(w.stop_button.isEnabled())
        self.assertFalse(w.speed_dialog.isModal())
        self.assertEqual(w.speed_dialog.defaultButton(), w.speed_dialog.button(box.No))
        w.speed_dialog.button(box.No).click()
        self.assertFalse(self.moves)
        w._move({"z": -200})
        w.speed_dialog.button(box.Yes).click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(3, -200)])
        self.assertEqual(self.speeds[-1], (3, 21_142_000))
        w._move({"z": 0})
        w.stop_button.click()
        self.wait(lambda: not w._busy())
        self.assertIsNone(w.speed_dialog)
        self.assertEqual(self.moves, [(3, -200)])
