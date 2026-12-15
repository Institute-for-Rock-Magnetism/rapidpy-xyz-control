"""Exercise the production per-query scheduler on in-memory serial transports."""
from concurrent.futures import ThreadPoolExecutor
import csv
import json
from threading import Event
import time
import unittest
from unittest.mock import patch

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[1:3]]

from rapidpy_common import layout_store
from rapidpy_common.hardware import MotorTelemetry, MoveResult
from test_xyz_motor_diagnostics import _Wire
from xyz_control.graphs import UNSUPPORTED, export_csv
from xyz_control.telemetry import Reading, Telemetry
from xyz_fakes import GuiRig, Rig


class SlowWire(_Wire):
    delay = .05
    fail = False
    unsupported = False
    gate = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.started = Event()
        self.requests = []

    def read_until(self, terminator):
        body = self.writes[-1].decode().strip().split(" ", 1)[1]
        if body in ("12 0 1 6 7", "12 9"):
            self.requests.append((time.monotonic(), body))
            self.started.set()
            if self.gate is not None:
                self.gate.wait(2)
            time.sleep(self.delay)
            if body == "12 9":
                if self.fail:
                    raise OSError("torque timeout")
                if self.unsupported:
                    return b"! 10 000C 0004\r"
        return super().read_until(terminator)


class SamplerTests(Rig, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("rapidpy_common.hardware.serial.Serial", side_effect=SlowWire))
        self.c.motors.client_factory = self.c._client
        self.c.connect()
        self.wires = [client._serial for client in self.c.motors.clients.values()]
        self.x = self.wires[0]
        self.history = self.c.telemetry

    def until(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(condition())

    def rows(self):
        return self.history.snapshot(self.c.station.axes)

    def test_parallel_read_only_rate_unsupported_and_bounded(self):
        for wire in self.wires:
            wire.writes.clear()
        self.x.unsupported = True
        self.until(lambda: all(len(rows) >= 11 for rows in self.rows().values()))
        self.history.shutdown()
        data = self.rows()
        for wire in self.wires:
            self.assertTrue(wire.writes)
            for line in wire.writes:
                self.assertIn(line.decode().strip().split(" ", 1)[1], ("12 0 1 6 7", "12 9"))
        starts = [wire.requests[0][0] for wire in self.wires]
        self.assertLess(max(starts) - min(starts), .15)
        rates = {name: round(10 / (rows[10].timestamp - rows[0].timestamp), 2)
                 for name, rows in data.items()}
        print("Fake 50 ms/RRG, samples/s", rates)
        self.assertGreaterEqual(min(rates.values()), 5)
        self.assertEqual(sum(body == "12 9" for _, body in self.x.requests), 1)
        sample = data["x"][-1].sample
        self.assertIsNone(sample.actual_torque)
        self.assertEqual((sample.actual_position, sample.velocity_1, sample.velocity_2), (9, -2, 3))
        self.assertEqual(data["z"][0].sample.actual_torque, -6)
        self.assertEqual(self.c.positions["x"], 0)
        small = Telemetry(capacity=3)
        for i in range(10):
            small.record("x", Reading(i, "COM31"))
        frozen = small.snapshot(["x"])
        small.record("x", Reading(611, "COM31"))
        self.assertEqual([v.timestamp for v in frozen["x"]], [7, 8, 9])
        self.assertEqual(len(small.snapshot(["x"])["x"]), 1)

    def test_stop_preempts_second_register_and_other_ports_do_not_wait(self):
        self.x.gate = Event()
        self.x.delay = 0
        with ThreadPoolExecutor(1) as pool:
            try:
                self.assertTrue(self.x.started.wait(2))
                job = pool.submit(self.c.stop)
                self.until(lambda: all(any(line.endswith(b" 3 -1\r\n") for line in w.writes)
                                       for w in self.wires[1:]))
                self.assertFalse(job.done())
                self.assertTrue(self.c._stopping.is_set())
                before = [len(w.requests) for w in self.wires]
                time.sleep(.12)
                self.assertEqual(before, [len(w.requests) for w in self.wires])
                released = time.perf_counter()
            finally:
                self.x.gate.set()
            job.result(timeout=.5)
            latency = time.perf_counter() - released
            print("STOP ALL after fake read released, ms", round(latency * 1000, 2))
            self.assertLess(latency, .25)
        lines = [line.decode().strip().split(" ", 1)[1] for line in self.x.writes]
        self.assertEqual(lines[lines.index("12 0 1 6 7") + 1], "3 -1")
        self.until(lambda: len(self.x.requests) > 1)

    def test_direct_halt_has_priority_while_first_query_holds_lock(self):
        self.x.gate = Event()
        client, axis = self.c._bound("x")
        with ThreadPoolExecutor(1) as pool:
            try:
                self.assertTrue(self.x.started.wait(2))
                job = pool.submit(client.halt, axis)
                self.until(lambda: client._foreground > 0)
            finally:
                self.x.gate.set()
            job.result(timeout=.5)
        commands = [line.decode().strip().split(" ", 1)[1] for line in self.x.writes]
        self.assertEqual(commands[commands.index("12 0 1 6 7") + 1], "2")

    def test_pause_close_recovery_and_disconnect(self):
        def quiet():
            before = [len(w.requests) for w in self.wires]
            time.sleep(.18)
            self.assertEqual(before, [len(w.requests) for w in self.wires])

        self.history.closing.set()
        quiet()
        self.history.closing.clear()
        self.until(lambda: all(w.started.is_set() for w in self.wires))
        with patch.object(type(self.c.motors).__base__, "recover",
                   side_effect=lambda _: quiet()):
            self.c.motors.recover({"profile": {}})
        self.c.request_stop()
        quiet()
        self.c.stop()
        self.c.disconnect()
        quiet()
        self.assertFalse(self.c.connected)

    def test_transport_failure_is_a_gap_and_retries_without_caching_unsupported(self):
        self.x.fail = True
        self.c.arm()
        self.until(lambda: bool(self.rows()["x"]))
        self.assertIn("torque timeout", self.rows()["x"][0].gap)
        self.x.fail = False
        self.until(lambda: len(self.rows()["x"]) >= 2)
        self.assertGreaterEqual(self.x.requests[2][0] - self.x.requests[1][0], .25)
        self.assertEqual(self.rows()["x"][-1].sample.actual_torque, -6)
        self.assertTrue(self.c.armed)
        self.assertFalse(self.c.fault)
        self.assertIsNone(self.store.pending())

    def test_error_during_move_keeps_observer_command_and_journal_intact(self):
        self.c.arm()
        self.c.home("turn", confirmed=True)
        client, axis = self.c._bound("turn")
        wire = client._serial
        actual = 0
        original = wire.read_until

        def reply(terminator):
            if wire.writes[-1].strip().endswith(b" 12 1 7"):
                return f"# 10 000C 0000 {actual:04X} 0000 0000\r".encode()
            return original(terminator)

        def move(axis, target, speed, **kwargs):
            nonlocal actual
            start = time.monotonic()
            wire.fail = True
            client._notify_position(axis, 10)
            self.until(lambda: any(r.timestamp >= start and r.gap for r in self.rows()["turn"]))
            self.assertEqual(self.c.positions["turn"], 10)
            self.assertIsNotNone(self.store.pending())
            self.assertTrue(self.c.armed)
            wire.fail = False
            actual = target
            return MoveResult(target, target, True)

        with patch.object(wire, "read_until", reply), patch.object(client, "move_motor", move):
            self.c.move({"turn": 20})
        events = [row.event for row in self.rows()["turn"] if row.event]
        self.assertEqual(events, ["Home start", "Home stop", "Move start", "Move stop"])
        self.assertEqual(self.c.positions["turn"], 20)
        self.assertTrue(self.c.armed)
        self.assertFalse(self.c.fault)
        self.assertIsNone(self.store.pending())


class WorkspaceTests(GuiRig, unittest.TestCase):
    def test_tabs_shared_console_layout_reset_and_restore(self):
        w = self.window()
        self.assertEqual([w.tab_bar.tabText(i) for i in range(w.tabs.count())],
                         ["Overview", "XY stage", "Z lift", "Rotator"])
        keys = ({"console", "all"}, {"tray", "console", "x", "y"},
                {"lift", "console", "z"}, {"compass", "controls", "console", "turn"})
        self.assertFalse(w.console_button.isChecked())
        self.assertTrue(all(space.cards["console"].isHidden() for space in w.workspaces.values()))
        w.console_button.click()
        w.home_trace.emit("Z COM33 lift torque 20%")
        w.home_trace.emit("X COM31 TX @16 135")
        self.app.processEvents()
        for i, (key, space) in enumerate(w.workspaces.items()):
            w.tabs.setCurrentIndex(i)
            self.app.processEvents()
            self.assertIs(w.workspace, space)
            self.assertEqual(set(space.cards), keys[i])
            log = w.consoles[key].edit
            self.assertTrue(log.isVisible())
            self.assertIs(log.document(), w.console.edit.document())
            self.assertIn("lift torque", log.toPlainText())
            self.assertIn("X COM31 TX", log.toPlainText())
            space.move_card("console", "right", 0, True)
            space.set_split("columns", .46 + .01 * i)
            space.toggle("console")
        xy = w.workspaces["xy"]
        xy.begin_drag("y")
        self.assertIn(("left", 1, True), xy.overlay.targets)
        xy.overlay.hide()
        xy.set_split("left", .65)
        original = xy.snapshot()
        w.reset_button.click()
        self.assertEqual(w.workspace.slots, w.workspace.default_slots)
        self.assertEqual(xy.snapshot(), original)
        w.workspace.move_card("compass", "right", 0, True)
        w.workspace.toggle("compass")
        self.assertEqual(w.workspace.slots["right"][0], "compass")
        w.console.clear_button.click()
        self.assertTrue(all(not c.edit.toPlainText() for c in w.consoles.values()))
        states = {k: space.snapshot() for k, space in w.workspaces.items()}
        w.close()
        second = self.window()
        self.assertTrue(second.console_button.isChecked())
        self.assertTrue(second.consoles["turn"].isVisible())
        self.assertEqual(second.tabs.currentIndex(), 3)
        self.assertEqual({k: space.snapshot() for k, space in second.workspaces.items()}, states)

    def test_console_hidden_again_and_old_tabbed_layout_resets(self):
        w = self.window()
        w.console_button.click()
        space = w.workspaces["overview"]
        self.app.processEvents()
        self.assertTrue(space.dividers["columns"].isVisible())
        w.console_button.click()
        self.app.processEvents()
        # Axis readouts live in the All motors card, which spans the tab once the console hides.
        self.assertEqual(space.cards["all"].width(), space.width())
        self.assertFalse(space.dividers["columns"].isVisible())
        self.assertFalse(any("Console" in label for _, label in space.move_targets("all")))
        w.tabs.setCurrentIndex(3)
        w.close()
        second = self.window()
        self.assertFalse(second.console_button.isChecked())
        self.assertTrue(all(space.cards["console"].isHidden() for space in second.workspaces.values()))
        second.close()
        path = self.root / "layout.json"
        record = json.loads(path.read_text())["layout"]
        record.update(version=3, console_visible=True)
        layout_store.save_layout(path, record)
        restored = self.window()
        self.assertEqual(restored.tabs.currentIndex(), 0)
        self.assertFalse(restored.console_button.isChecked())
        self.assertEqual(restored.workspace.slots, restored.workspace.default_slots)

    def test_old_and_invalid_layout_and_disabled_tab(self):
        s = self.c.settings
        self.c.save_ports(dict(s.ports, turn=""), s.addresses)
        path = self.root / "layout.json"
        layout_store.save_layout(path, dict(version=2, slots=dict(left=["twins"], right=["controls", "console"]),
            splits=dict(columns=.6, left=.5, right=.5), collapsed=dict(twins=False, controls=False, console=False),
            side_collapsed=False, geometry=[10, 10, 700, 600], maximized=True))
        w = self.window()
        self.assertEqual(w.tabs.currentIndex(), 0)
        self.assertFalse(w.isMaximized())
        w.tabs.setCurrentIndex(3)
        self.assertIn("Not configured — set in Ports", w.control_pages["turn"].currentWidget().text())
        self.assertFalse(w.turn_zero.isVisible())
        self.assertFalse(w.consoles["turn"].isVisible())
        w.console_button.click()
        self.assertTrue(w.consoles["turn"].isVisible())
        self.assertTrue(w.stop_button.isVisible())
        w.close()
        layout = json.loads(path.read_text())["layout"]
        layout["workspaces"]["xy"]["splits"]["left"] = -1
        layout_store.save_layout(path, layout)
        self.assertIsNone(layout_store.load_tabbed_layout(path, w.workspaces))

    def test_snapshot_only_redraw_pause_scroll_gaps_and_csv(self):
        w = self.window()
        w.tabs.setCurrentIndex(1)
        graph = w.graphs["x"]
        now = time.monotonic()
        def add(age, **kwargs):
            w.controller.telemetry.record("x", Reading(now - age, "COM31", **kwargs))
        add(50, sample=MotorTelemetry(now-50, "X", 0, 1, 2, 3, 4, 5))
        add(10, event="Home start")
        add(9, gap="read error")
        add(5, sample=MotorTelemetry(now-5, "X", 100, 98, 2, 6, -3, None))
        with patch.object(self.c, "_bound", side_effect=AssertionError("GUI accessed serial client")):
            graph.pause.click()
            graph.redraw()
            self.assertIn("read error", graph.note.text())
            self.assertEqual(graph.traces[0].message.toPlainText(), UNSUPPORTED)
            self.assertTrue(graph.traces[1].markers[2].xData.size)
            add(1, gap="after pause")
            graph.redraw()
            path = self.root / "export.csv"
            export_csv(path, graph.visible_rows)
            with path.open(newline="") as source:
                rows = list(csv.DictReader(source))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["event"], "Home start")
            self.assertEqual(rows[1]["gap"], "read error")
            self.assertEqual(list(rows[2].values()), [str(now-5), "x", "COM31", "X", "100", "98",
                                                       "2", "6", "-3", "", "", ""])
            graph.history.setValue(35)
            graph.redraw()
            self.assertEqual(len(graph.visible_rows["x"]), 1)
            graph.pause.click()
            graph.window_size.setCurrentIndex(2)
            graph.redraw()
            self.assertEqual(len(graph.visible_rows["x"]), 5)
        self.assertFalse(self.connections)
