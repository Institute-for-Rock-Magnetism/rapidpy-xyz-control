"""Offline migration, port editing, and cup gestures on an isolated XYZ station."""
from dataclasses import asdict
import json
from types import SimpleNamespace
import unittest

from PySide6 import QtCore, QtTest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from rapidpy_common.config import AppConfig
from rapidpy_common.twin.model import StationKind
from rapidpy_common.hardware import HardwareError
from xyz_control import settings
from xyz_control.station import rapid_map
from xyz_fakes import GuiRig, Rig

QTest = QtTest.QTest
Qt = QtCore.Qt


class ImportTests(Rig, unittest.TestCase):
    enable_turn = False

    def test_snapshot_and_no_reimport(self):
        s = self.c.settings
        self.assertEqual(s.ports, dict(x="COM31", y="COM32", z="COM33", turn=""))
        self.assertEqual(s.addresses, dict(x=16, y=17, z=18, turn=19))
        self.assertEqual(s.calibrations, self.cfg.motor_station.xy_positions)
        self.assertEqual(s.xy_home, [-3, -2])
        self.assertEqual(s.settings_path, str(self.ini))
        self.assertEqual(s.zero_raw, -1000)
        self.assertEqual(s.top_raw, 0)
        for name, value in self.lift.items():
            self.assertEqual(getattr(s, name), value)
        self.assertEqual(self.c.station.limits["turn"], (-8000, 8000))
        self.assertIn("100 saved cups", " ".join(self.c.import_notes))
        self.assertNotIn("must-never-copy", settings.XYZ_PATH.read_text() + str(self.c.import_notes))
        for path in (self.ini, settings.XY_PATH, settings.UPDOWN_PATH):
            path.write_text("invalid")
        reopened = self.create()
        self.assertEqual(reopened.settings, s)
        self.assertFalse(reopened.import_notes)
        settings.XYZ_PATH.write_text("{}")
        self.assertIsNone(self.create().station)
        self.assertEqual(settings.XYZ_PATH.read_text(), "{}")

    def test_nocomm_without_map_runs_three_axes(self):
        cfg = AppConfig()
        cfg.general.nocomm = True
        cfg.save()
        self.c = self.create()
        self.assertIsNone(rapid_map(self.c.rapid))
        self.assertIn("scale XYZ/INI", self.c.station.sources)
        self.ready()
        self.assertEqual(self.c.state, "Idle")
        self.assertEqual(self.connections, [(f"COM{i}", 57600) for i in range(31, 34)])
        self.c.move(self.c.station.target(1))
        self.c.move({"z": -3000})
        self.assertEqual(self.moves[-1], (3, -3000))
        with self.assertRaisesRegex(HardwareError, "not configured"):
            self.c.move({"turn": 2})
        self.c.disconnect()
        self.assertFalse(self.c.motors.bound)

    def test_missing_measurement_falls_back_and_profile_cannot_change_limits(self):
        data = asdict(self.c.settings)
        data["controller"]["meas_pos"] = 0
        settings.XYZ_PATH.write_text(json.dumps(data))
        self.cfg.motion.meas_pos = 0
        self.cfg.motor_station.lift_min_counts = -50000
        self.cfg.save()
        station = self.create().station
        self.assertIn("measurement XYZ/Up-Down", station.sources)
        squid = next(s for s in station.geometry.stations if s.kind == StationKind.SQUID)
        self.assertEqual(squid.center_raw, -3000)
        self.assertEqual(station.limits["z"], (-3499, 0))

    def test_no_legacy_files_never_seed_ports_from_rapid(self):
        for path in (settings.XYZ_PATH, settings.XY_PATH, settings.UPDOWN_PATH):
            path.unlink()
        c = self.create()
        self.assertFalse(c.station.axes)
        self.assertFalse(c.connected)
        with self.assertRaisesRegex(HardwareError, "Ports"):
            c.connect()
        self.assertFalse(self.connections)

    def test_missing_ini_keeps_updown_counts_without_inventing_a_lift_scale(self):
        settings.XYZ_PATH.unlink()
        self.ini.unlink()
        self.path.write_text("{}")
        c = self.create()
        self.assertFalse(c.problem, c.problem)
        self.assertEqual(c.settings.ports["turn"], "")
        self.assertIn("scale unavailable", c.station.sources)
        stops = {st.kind: st.center_raw for st in c.station.geometry.stations}
        self.assertEqual(stops[StationKind.LOAD], -410)
        self.assertEqual(stops[StationKind.SQUID], -3000)

    def test_y_only_table_reference_requires_lift_and_cannot_admit_descent(self):
        self.c.save_ports(dict(self.c.settings.ports, x=""), self.c.settings.addresses)
        self.c.connect()
        self.c.arm()
        with self.assertRaisesRegex(HardwareError, "clearance"):
            self.c.home("xy", confirmed=True)
        self.c.home("z")
        self.c.home("xy", confirmed=True)
        self.c.jog("y", -10)
        self.assertEqual(self.moves[-1], (4, -10))
        self.assertEqual(self.c.homed, {"z", "y"})
        with self.assertRaisesRegex(HardwareError, "XY homed"):
            self.c.move({"z": -500})
        self.c.disconnect()


class PortsAndTrayTests(GuiRig, unittest.TestCase):
    enable_turn = False

    def test_restart_waits_for_explicit_recovery_connection(self):
        m = self.c.motors
        self.store.begin("motion_diagnostic", m._plan("test", tuple(m.axes)), m._profile(m.axes))
        w = self.window()
        self.assertFalse(self.connections)
        self.assertFalse(w.safety.recover_button.isVisible())
        self.assertIn("recovery", w.connection.text())
        w.connection.click()
        self.wait(lambda: not w._busy())
        self.assertIsNone(self.store.pending())
        self.assertFalse(self.moves)
        self.assertEqual(len(self.connections), 3)
        self.assertFalse(self.c.connected)
        self.assertFalse(self.c.armed)

    def test_disabled_z_warning_and_no_port_roles_from_empty_profile(self):
        self.path.write_text("{}")
        s = self.c.settings
        self.c.save_ports(dict(s.ports, z=""), s.addresses)
        w = self.window()
        w.ports_button.click()
        self.assertFalse(w.ports.use_rapid.isVisible())
        w.ports.reject()
        self.assertFalse(w.cutaway.isEnabled())
        self.assertIn("Z is not configured", w.warning.label.text())
        self.assertFalse(self.connections)

    def test_refresh_revert_save_and_edit_lock(self):
        self.comports.return_value = [SimpleNamespace(device="COM41", description="adapter A")]
        w = self.window()
        self.assertFalse(self.comports.called)
        w.ports_button.click()
        d = w.ports
        self.assertFalse(w.connection.isEnabled())
        self.assertTrue(w.stop_button.isEnabled())
        self.assertEqual(d.combos["turn"].currentText(), "Disabled")
        x = d.combos["x"]
        x.setCurrentIndex(x.findData("COM41"))
        self.assertIn("adapter A", x.currentText())
        d.addresses["x"].setValue(21)
        d.refresh_button.click()
        self.assertEqual(x.currentData(), "COM41")
        d.revert_button.click()
        self.assertEqual(x.currentData(), "COM31")
        self.assertEqual(d.addresses["x"].value(), 16)
        x.setCurrentIndex(x.findData("COM41"))
        d.addresses["x"].setValue(21)
        d.save_button.click()
        self.assertIsNone(w.ports)
        self.assertFalse(self.connections)
        self.assertEqual(self.create().settings.ports["x"], "COM41")
        w.connection.click()
        self.wait(lambda: not w._busy())
        self.assertIn(("COM41", 57600), self.connections)
        self.assertEqual(self.c.motors.bound["x"].address, 21)
        self.assertFalse(w.ports_button.isEnabled())
        with self.assertRaisesRegex(HardwareError, "Disconnect"):
            self.c.save_ports(*rapid_map(self.cfg))
        w.connection.click()
        self.wait(lambda: not w._busy())
        self.assertTrue(w.ports_button.isEnabled())

    def test_mapper_and_duplicate_warnings_and_optional_map(self):
        self.cfg.general.nocomm = True
        self.cfg.squid.port = "COM42"
        self.cfg.save()
        self.comports.return_value = [SimpleNamespace(device="COM42", description="meter")]
        w = self.window()
        w.ports_button.click()
        d = w.ports
        self.assertTrue(d.use_rapid.isVisible())
        d.use_rapid.click()
        self.assertEqual(d.values(), rapid_map(self.cfg))
        self.assertFalse(self.c.settings.ports["turn"])
        for key in ("x", "y"):
            combo = d.combos[key]
            combo.setCurrentIndex(combo.findData("COM42"))
            d.addresses[key].setValue(16)
        self.assertIn("SQUID", d.warning.label.text())
        self.assertIn("share COM42", d.warning.label.text())
        self.assertFalse(d.save_button.isEnabled())
        d.use_rapid.click()
        d.save_button.click()
        self.assertEqual(self.c.settings.ports["turn"], "COM34")
        self.assertFalse(self.connections)

    def test_engraved_scene_ghost_and_interlocked_commit(self):
        from changer_xy_control.changer_xy_control.app import StageScene

        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["xy"])
        self.app.processEvents()
        tray = w.tray
        self.assertIsInstance(tray, StageScene)
        self.assertTrue(tray.hasMouseTracking())
        self.assertIn("100-cup", tray.accessibleName())
        self.assertFalse(w.turn_zero.isEnabled())
        self.assertEqual(w.rows["turn"][2].text(), "Not configured")
        self.assertEqual(w.controls["turn"].axis.findText("Turn"), -1)
        self.assertEqual(w.controls["z"].axis.currentText(), "Z")
        self.assertEqual(w.controls["z"].step.value(), 250)
        self.assertNotIn(20000, w.cutaway.stops)
        p = tray.centers[17].toPoint()
        QTest.mouseClick(tray, Qt.LeftButton, pos=p)
        self.assertEqual(w.ghost, self.c.station.target(17))
        self.assertEqual(tray._target_hole, 17)
        self.assertFalse(self.moves)
        QTest.mouseDClick(tray, Qt.LeftButton, pos=p)
        self.wait(lambda: not w._busy())
        x, y = self.c.station.table.xy_target(17)
        self.assertEqual(self.moves, [(1, x), (4, y)])
        self.assertEqual(tray._current_hole, 17)
        self.top = False
        self.c.poll()
        QTest.mouseDClick(tray, Qt.LeftButton, pos=tray.centers[3].toPoint())
        self.wait(lambda: not w._busy())
        self.assertEqual(len(self.moves), 2)
        self.assertIn("clearance", w.warning.label.text())

    def test_cross_is_centred_on_a_cup_the_stage_rests_in(self):
        self.ready()
        w = self.window()
        tray, table = w.tray, self.c.station.table
        reach = abs(self.c.station.motion.one_step) * .1
        x, y = table.xy_target(46)
        near = {"x": x - 1, "y": y + round(.9 * reach)}  # outside the 2% motion check
        self.assertEqual(self.c.station.observed_slot(near), 46)
        self.assertEqual(tray.point(near), tray.centers[46])
        far = {"x": x, "y": y + round(2 * reach)}
        self.assertIsNone(self.c.station.observed_slot(far))
        self.assertNotEqual(tray.point(far), tray.centers[46])

    def test_lift_drag_snaps_to_home_and_never_previews_above_it(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["z"])
        for _ in range(5):
            self.app.processEvents()
        cut, seen = w.cutaway, []
        cut.preview.connect(lambda target, label: seen.append((target["z"], label)))
        home = cut.point(0)
        for y in (home.y() - 40, home.y() + 12):  # above home, and just below it
            cut._select(y)
        cut.target = 0
        cut.nudge(1)
        self.assertEqual(seen, [(0, "Home")] * 3)
        self.assertEqual(w.controls["z"].destination.maximum(), 0)
        self.assertEqual(w.home_z.text(), "Home Z")

    def test_load_runs_the_corner_switch_search(self):
        self.ready()
        w = self.window()
        w.tabs.setCurrentWidget(w.workspaces["xy"])
        self.app.processEvents()
        p = w.tray._loading_cup_center().toPoint()
        QTest.mouseClick(w.tray, Qt.LeftButton, pos=p)
        self.assertEqual(w.ghost, self.c.load_counts)
        self.assertEqual(w.tray._special_target, w.tray.LOAD_TARGET)
        w.controls["xy"].move_button.click()
        self.wait(lambda: not w._busy())
        corner = self.c.station.motion.xy_corner_distance
        self.assertEqual(self.moves, [(1, corner), (4, corner)])
        self.assertNotIn("soft limits", w.warning.label.text())
