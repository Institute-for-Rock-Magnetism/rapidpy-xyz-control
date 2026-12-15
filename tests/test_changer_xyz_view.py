import unittest

from PySide6 import QtCore, QtTest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from xyz_fakes import GuiRig

Qt = QtCore.Qt
QTest = QtTest.QTest


class ChangerViewTests(GuiRig, unittest.TestCase):
    def test_slot_and_empty_hole_use_profile_counts(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["xy"])
        self.app.processEvents()
        tray = w.tray
        for number in (46, 1, 100):
            QTest.mouseClick(tray, Qt.LeftButton, pos=tray.centers[number].toPoint())
            x, y = self.cfg.motor_station.xy_positions[str(number)]
            self.assertEqual(w.ghost, {"x": x, "y": y})
        self.assertFalse(self.moves)
        w.controls["xy"].move_button.click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(1, x), (4, y)])
        QTest.mouseDClick(tray, Qt.LeftButton, pos=tray.centers[46].toPoint())
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves[-2:], [(1, 0), (4, 0)])

    def test_free_drag_needs_confirmation_and_right_click_cancels(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["xy"])
        self.app.processEvents()
        tray = w.tray
        p = tray.point({"x": 700, "y": -600}).toPoint()
        for _ in range(2):
            QTest.mousePress(tray, Qt.LeftButton, pos=tray.point(self.c.positions).toPoint())
            QTest.mouseMove(tray, p)
            QTest.mouseRelease(tray, Qt.LeftButton, pos=p)
            self.assertAlmostEqual(w.ghost["x"], 700, delta=20)
            self.assertAlmostEqual(w.ghost["y"], -600, delta=20)
            self.assertIn("Confirm", w.controls["xy"].move_button.text())
            self.assertFalse(self.moves)
            if not _:
                QTest.mouseClick(tray, Qt.RightButton, pos=p)
                self.assertFalse(w.ghost)
        target = w.ghost.copy()
        w.controls["xy"].move_button.click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(1, target["x"]), (4, target["y"])])

