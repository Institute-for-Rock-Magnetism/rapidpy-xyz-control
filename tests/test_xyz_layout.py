"""Operator layout with the in-memory station and offscreen Qt."""
import unittest
from unittest.mock import patch

from PySide6 import QtCore, QtTest, QtWidgets

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from rapidpy_common.twin_cutaway import TwinCutawayWidget
from rapidpy_common.glass import apply_glassmorphism_theme
from rapidpy_common.widgets import TelemetryStrip
from xyz_fakes import GuiRig


class OperatorLayoutTests(GuiRig, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(cls.app.setStyleSheet, cls.app.styleSheet())
        cls.addClassCleanup(cls.app.setFont, cls.app.font())
        apply_glassmorphism_theme(cls.app)

    def test_overview_readouts_sit_beside_the_all_motors_traces(self):
        self.ready()
        w = self.window()
        w.resize(1260, 830)
        self.app.processEvents()
        space = w.workspaces["overview"]
        self.assertEqual(set(space.cards), {"console", "all"})
        self.assertEqual(space.cards["all"].width(), space.width())
        card = w.graphs["all"]
        for i, name in enumerate(("x", "y", "z", "turn")):
            actual = w.rows[name][0]
            self.assertTrue(card.traces[i].side.isAncestorOf(actual))
            self.assertLess(actual.mapTo(card, QtCore.QPoint()).x(), card.traces[i].plot.x())

    def test_header_and_embedded_controls(self):
        self.ready()
        w = self.window()
        w.resize(1260, 830)
        self.app.processEvents()
        strip = w.findChild(TelemetryStrip)
        self.assertGreaterEqual(w.stop_button.width(), 146)
        self.assertGreaterEqual(w.stop_button.height(), 42)
        for item in (w.tab_bar, w.clearance, w.slot, w.connection, w.arm, w.home_all_button):
            self.assertIs(item.parentWidget(), strip)
            self.assertTrue(item.isVisible())
            self.assertLess(item.geometry().right(), w.stop_button.x())
        for index, group, key, title, surface in (
                (1, "xy", "tray", "Tray", w.tray), (2, "z", "lift", "Z lift", w.cutaway)):
            QtTest.QTest.mouseClick(w.tab_bar, QtCore.Qt.LeftButton, pos=w.tab_bar.tabRect(index).center())
            self.app.processEvents()
            self.assertIs(w.workspace, w.workspaces[group])
            self.assertNotIn("controls", w.workspace.cards)
            card = w.workspace.cards[key]
            self.assertEqual(card.spec.title, title)
            self.assertEqual(card.height(), w.workspace.height())
            panel = w.controls[group]
            for widget in (surface, panel.speed, panel.axis, panel.step, panel.destination, panel.home,
                           panel.move_button, panel.cancel_button, panel.summary):
                self.assertTrue(card.isAncestorOf(widget))
                self.assertTrue(widget.isVisible())
                self.assertTrue(card.rect().contains(widget.mapTo(card, widget.rect().bottomRight())))
            self.assertGreater(surface.height(), 580)
            self.assertTrue(panel.commands.isEnabled())
            self.assertFalse(panel.move_button.isEnabled())
        self.assertTrue(card.isAncestorOf(panel.landmark))
        panel.landmark.setCurrentIndex(1)
        self.action(panel, "Preview landmark").click()
        self.assertEqual(w.ghost, {"z": panel.landmark.currentData()})
        panel.cancel_button.click()
        self.assertFalse(w.ghost)
        self.assertFalse(self.moves)

    @staticmethod
    def action(panel, text):
        return next(b for b in panel.commands.findChildren(QtWidgets.QPushButton) if b.text() == text)

    def test_embedded_xy_signals(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["xy"])
        panel = w.controls["xy"]
        panel.axis.setCurrentIndex(1)
        panel.step.setValue(500)
        self.action(panel, "Jog +").click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves, [(4, 500)])
        panel.destination.setValue(250)
        self.action(panel, "Go to").click()
        self.wait(lambda: not w._busy())
        self.assertEqual(self.moves[-1], (4, 250))
        w.preview(self.c.station.target(17), "Cup 17")
        panel.cancel_button.click()
        self.assertFalse(w.ghost)
        w.preview(self.c.station.target(17), "Cup 17")
        panel.move_button.click()
        self.wait(lambda: not w._busy())
        x, y = self.c.station.table.xy_target(17)
        self.assertEqual(self.moves[-2:], [(1, x), (4, y)])

    def check_popup(self, box):
        self.assertLessEqual(box.count(), 12)
        longest = max(box.fontMetrics().horizontalAdvance(box.itemText(i)) for i in range(box.count()))
        self.assertGreaterEqual(box.width(), longest + 32)
        box.showPopup()
        try:
            self.app.processEvents()
            view = box.view()
            self.assertTrue(view.isVisible())
            self.assertEqual(view.verticalScrollBar().maximum(), 0)
            self.assertGreaterEqual(view.viewport().width(), longest)
            for i in range(box.count()):
                rect = view.visualRect(box.model().index(i, 0))
                self.assertGreaterEqual(rect.top(), 0)
                self.assertLess(rect.bottom(), view.viewport().height())
        finally:
            box.hidePopup()

    def test_popups_include_last_choice_and_fit_longest(self):
        w = self.window()
        w.ports_button.click()
        for combo in w.ports.combos.values():
            self.check_popup(combo)
        w.ports.reject()
        self.ready()
        w.refresh()
        for group, space in w.workspaces.items():
            w.tabs.setCurrentWidget(space)
            self.app.processEvents()
            graph = w.graphs["all" if group == "overview" else "x" if group == "xy" else group]
            self.check_popup(graph.window_size)
            self.check_popup(graph.metric_combo if group == "overview" else w.controls[group].axis)
        w.tabs.setCurrentWidget(w.workspaces["z"])
        landmark = w.controls["z"].landmark
        while landmark.count() < 12:
            landmark.addItem(f"Long landmark name {landmark.count()} · -3000")
        self.app.processEvents()
        self.check_popup(landmark)

    def test_only_xyz_omits_both_vacuum_layers(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["z"])
        main = TwinCutawayWidget(w.presenter, parent=w)
        for widget, expected in ((w.cutaway, False), (main, True)):
            widget.static_cache.clear()
            with (patch.object(widget, "_paint_vacuum_assembly_static") as pump,
                  patch.object(widget, "_paint_vacuum_dynamic") as suction):
                widget.grab()
                self.assertEqual(pump.called, expected)
                self.assertEqual(suction.called, expected)
