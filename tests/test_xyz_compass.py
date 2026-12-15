"""Signed encoder math and the preview-only Rotator interaction."""
import math
import unittest

from PySide6 import QtCore, QtTest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from xyz_control.compass import position_to_angle, turn_target
from xyz_fakes import GuiRig

Qt = QtCore.Qt
QTest = QtTest.QTest


class TurnMathTests(unittest.TestCase):
    def test_vb6_absolute_counts_and_unwrapped_angles(self):
        for angle, negative_scale, positive_scale in (
            (0, 0, 0),
            (90, 2000, -2000),
            (-90, -2000, 2000),
            (270, 6000, -6000),
            (360, 8000, -8000),
            (-360, -8000, 8000),
            (450, 10000, -10000),
            (-810, -18000, 18000),
        ):
            for scale, expected in ((-8000, negative_scale), (8000, positive_scale)):
                with self.subTest(scale=scale, angle=angle):
                    self.assertEqual(turn_target(angle, scale), expected)
                    self.assertEqual(position_to_angle(expected, scale), angle)

    def test_vb6_int_floors_fractional_counts(self):
        for angle, negative_scale, positive_scale in (
            (.1, 2, -3), (-.1, -3, 2), (359.9, 7997, -7998), (-450.1, -10003, 10002),
        ):
            with self.subTest(angle=angle):
                self.assertEqual(turn_target(angle, -8000), negative_scale)
                self.assertEqual(turn_target(angle, 8000), positive_scale)


class CompassTests(GuiRig, unittest.TestCase):
    def rotator(self):
        w = self.window()
        w.resize(1260, 830)
        w.tabs.setCurrentWidget(w.workspaces["turn"])
        # The Escape shortcut is window-scoped: make sure no earlier test's window is active.
        w.show()
        w.activateWindow()
        QTest.qWaitForWindowActive(w)
        self.app.processEvents()
        return w

    def test_readouts_keep_turns_only_needle_wraps(self):
        self.ready()
        w = self.rotator()
        card = w.compass
        for counts, angle, needle, parts, fraction in (
            (2000, "90.0°", 90, "0 turns + 90.0°", "+0.25 turns"),
            (-2000, "-90.0°", 270, "0 turns − 90.0°", "-0.25 turns"),
            (10000, "450.0°", 90, "1 turn + 90.0°", "+1.25 turns"),
            (-18000, "-810.0°", 270, "−2 turns − 90.0°", "-2.25 turns"),
        ):
            with self.subTest(counts=counts):
                self.raw[2] = counts
                self.c.poll()
                w.refresh()
                self.assertEqual(card.angle.text(), angle)
                self.assertEqual(card.dial.angle, needle)
                self.assertEqual(card.rotation.text(), parts)
                self.assertEqual(card.fraction.text(), fraction)
                self.assertEqual(card.counts.text(), f"{counts} counts")

    def test_click_drag_shift_escape_and_explicit_move(self):
        self.ready()
        self.raw[2] = -2000
        self.c.poll()
        w = self.rotator()
        dial = w.compass.dial
        center = QtCore.QRectF(dial.rect()).center()
        left = (center - QtCore.QPointF(100, 0)).toPoint()
        right = (center + QtCore.QPointF(100, 0)).toPoint()
        lower = (center + QtCore.QPointF(0, 100)).toPoint()
        QTest.mouseClick(dial, Qt.LeftButton, pos=left)
        self.assertEqual(w.compass.input.value(), 270)
        self.assertEqual(w.ghost, {"turn": 6000})
        self.assertEqual(dial.sweep, 360)
        QTest.mouseClick(dial, Qt.LeftButton, pos=right)
        self.assertEqual(w.ghost, {"turn": 2000})
        panel = w.controls["turn"]
        self.assertIn("TURN 2000", panel.summary.text())
        self.assertTrue(panel.move_button.isEnabled())
        QTest.mousePress(dial, Qt.LeftButton, pos=right)
        QTest.mouseRelease(dial, Qt.LeftButton, pos=lower)
        self.assertEqual(w.ghost, {"turn": 4000})
        QTest.keyClick(w, Qt.Key_Escape)
        self.assertFalse(w.ghost)
        self.assertIsNone(dial.sweep)
        point = right + QtCore.QPoint(0, 4)
        delta = QtCore.QPointF(point) - center
        angle = round(math.degrees(math.atan2(delta.x(), -delta.y())), 1)
        QTest.mouseClick(dial, Qt.LeftButton, Qt.ShiftModifier, point)
        self.assertEqual(w.compass.input.value(), angle)
        self.assertEqual(w.ghost, {"turn": math.floor(8000 * angle / 360)})
        self.assertFalse(self.moves)
        self.assertFalse(w._busy())
        expected = w.ghost["turn"]
        panel.move_button.click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(2, expected)])
        self.assertFalse(w.ghost)

    def test_grab_needle_live_preview_and_escape_during_drag(self):
        self.ready()
        w = self.rotator()
        dial = w.compass.dial
        center = QtCore.QRectF(dial.rect()).center()
        w.compass.input.setValue(-90)
        w.compass.button.click()
        needle = (center - QtCore.QPointF(40, 0)).toPoint()
        QTest.mousePress(dial, Qt.LeftButton, pos=needle)
        self.assertEqual(w.ghost, {"turn": -2000})
        for dx, dy, angle in ((0, -100, 0), (100, 0, 90), (0, 100, 180)):
            point = (center + QtCore.QPointF(dx, dy)).toPoint()
            QTest.mouseMove(dial, point)
            self.assertTrue(dial.dragging)
            self.assertEqual(w.compass.input.value(), angle)
            self.assertEqual(w.ghost, {"turn": turn_target(angle, -8000)})
            self.assertEqual(dial.sweep, angle)
            self.assertFalse(self.moves)
        QTest.keyClick(dial, Qt.Key_Escape)
        QTest.mouseRelease(dial, Qt.LeftButton, pos=point)
        self.assertFalse(dial.dragging)
        self.assertFalse(w.ghost)
        self.assertIsNone(dial.sweep)
        QTest.mousePress(dial, Qt.LeftButton, pos=needle)
        QTest.mouseMove(dial, point)
        QTest.mouseRelease(dial, Qt.LeftButton, pos=point)
        self.assertFalse(self.moves)
        w.controls["turn"].move_button.click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(2, 4000)])

    def test_signed_spin_range_and_actual_multi_turn_travel(self):
        self.ready()
        w = self.rotator()
        card = w.compass
        self.assertEqual((card.input.minimum(), card.input.maximum()), (-360, 360))
        self.assertFalse(card.input.wrapping())
        for current, angle, target, sweep, sense in (
            (-8000, 360, 8000, 720, "CW"),
            (8000, -90, -2000, -450, "CCW"),
            (2000, -360, -8000, -450, "CCW"),
            (6000, 0, 0, -270, "CCW"),
            (0, -.1, -3, -.135, "CCW"),
        ):
            with self.subTest(current=current, angle=angle):
                self.raw[2] = current
                self.c.poll()
                w.refresh()
                card.input.setValue(angle)
                self.assertFalse(w.ghost)
                card.button.click()
                self.assertEqual(w.ghost, {"turn": target})
                self.assertAlmostEqual(card.dial.sweep, sweep)
                self.assertEqual(card.travel.text(), f"Travel   {abs(sweep):.1f}° {sense}")
        self.assertFalse(self.moves)

    def test_positive_calibration_reverses_count_bounds_and_travel(self):
        self.ready()
        self.c.station.motion.turning_motor_full_rotation = 8000
        self.c.station.limits["turn"] = (-6000, 2000)
        self.raw[2] = 2000
        self.c.poll()
        w = self.rotator()
        card = w.compass
        self.assertEqual((card.input.minimum(), card.input.maximum()), (-90, 270))
        self.assertEqual(card.angle.text(), "-90.0°")
        card.input.setValue(270)
        card.button.click()
        self.assertEqual(w.ghost, {"turn": -6000})
        self.assertEqual(card.dial.sweep, 360)
        self.assertFalse(self.moves)

    def test_soft_limit_refusal_clears_previous_target(self):
        self.ready()
        self.raw[2] = 2000
        self.c.poll()
        w = self.rotator()
        card = w.compass
        card.input.setValue(90)
        card.button.click()
        self.assertEqual(w.ghost, {"turn": 2000})
        # Exercise the independent count check beyond the spin box range.
        card.preview.emit(450)
        self.assertFalse(w.ghost)
        self.assertFalse(w.controls["turn"].move_button.isEnabled())
        self.assertEqual(w._notice, "TURN target outside soft limits [-8000, 8000].")
        self.assertIsNone(card.dial.sweep)
        self.assertFalse(self.moves)

    def test_disarmed_preview_and_measured_direction_across_zero(self):
        self.ready()
        self.c.disarm()
        w = self.rotator()
        card = w.compass
        card.input.setValue(90)
        card.button.click()
        self.assertEqual(w.ghost, {"turn": 2000})
        self.assertFalse(w.controls["turn"].move_button.isEnabled())
        w.commit()
        self.assertFalse(self.moves)
        w.cancel()
        self.c.active = "Moving"
        self.c.targets = {"turn": 2000}
        try:
            for position, direction in ((3, "Clockwise"), (-2, "Counterclockwise")):
                self.c.positions["turn"] = position
                w.refresh()
                self.assertEqual(card.status.text(), direction)
            self.now += 1
            w.refresh()
            self.assertFalse(card.direction)
        finally:
            self.c.active = ""
            self.c.targets = {}

    def test_reference_disconnect_and_reconfiguration(self):
        self.c.connect()
        w = self.rotator()
        card = w.compass
        self.assertEqual(card.status.text(), "Not zeroed")
        self.assertFalse(card.dial.isEnabled())
        self.assertIsNone(card.dial.angle)
        self.c.arm()
        self.c.home("turn", confirmed=True)
        self.raw[2] = 2000
        self.c.poll()
        w.refresh()
        self.assertEqual(card.angle.text(), "90.0°")
        self.c.disconnect()
        w.refresh()
        self.assertIn("Disconnected", card.status.text())
        self.assertFalse(card.button.isEnabled())
        self.assertTrue(card.dial.dimmed)
        self.assertEqual(card.angle.text(), "90.0°")
        self.assertEqual(card.counts.text(), "2000 counts")
        s = self.c.settings
        self.c.save_ports(dict(s.ports, turn=""), s.addresses)
        w._configured()
        w.refresh()
        self.assertEqual(card.status.text(), "Not configured — set in Ports")
        self.assertFalse(card.dial.isEnabled())
        self.assertIsNone(card.dial.angle)
