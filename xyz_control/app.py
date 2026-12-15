"""RapidPy XYZ Control — manual motion with RAPID's two instrument views."""
import dataclasses
from pathlib import Path
import sys

from PySide6 import QtCore, QtGui, QtWidgets

from rapid_main.panels.twin_presenter import TwinPresenter
from rapidpy_common import gui_gc, layout_store
from rapidpy_common.glass import apply_glassmorphism_theme, install_glass_shell
from rapidpy_common.hardware import HardwareError
from rapidpy_common.paths import station_data_directory
from rapidpy_common.resources import asset_directory
from rapidpy_common.safety_ui import LifecycleRunner, SafetyBanner, lock_app_instance
from rapidpy_common.ui import apply_window_bounds_guard, set_app_icon
from rapidpy_common.widgets import ConsolePanel, ContentComboBox, GlassBanner, TelemetryStrip
from rapidpy_common.workspace import CardSpec, CardWorkspace

from .compass import Compass, turn_target
from .controller import APP_ID, XYZController
from .graphs import GraphCard
from .ports import PortsDialog
from .speed import HIGH_SPEED_CONFIRM_CM_PER_SEC
from .speed_controls import SpeedLimitsDialog, SpeedRow
from .station import AXES, conflicts
from .views import Cutaway, Tray

try:
    from dc_motor_control.motor_safety import MotorCloseoutGuard, MotorLifecycle
except ModuleNotFoundError as exc:
    if exc.name != "dc_motor_control.motor_safety":
        raise
    from dc_motor_control.dc_motor_control.motor_safety import MotorCloseoutGuard, MotorLifecycle

Qt = QtCore.Qt
TITLE = "RapidPy XYZ Control"


def button(text, callback, style=""):
    item = QtWidgets.QPushButton(text)
    item.setObjectName(style)
    item.clicked.connect(callback)
    return item


class MotionPanel(QtWidgets.QWidget):
    """Each axis group owns its edit fields, confirmation and preview."""

    def __init__(self, window, group):
        super().__init__()
        self.group = group
        self.names = ("x", "y") if group == "xy" else (group,)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 6)
        sidebar = group != "turn"
        layout.setSpacing(12 if sidebar else 4)
        if group == "xy":
            layout.addStretch()
        self.speed = SpeedRow(group)
        self.speed.changed.connect(lambda raw: window._save_speed(group, raw))
        layout.addWidget(self.speed)
        self.commands = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(self.commands)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(5)
        self.axis = ContentComboBox()
        self.axis.setAccessibleName("Jog or go-to axis")
        self.step = QtWidgets.QSpinBox()
        self.step.setRange(1, 2**31 - 1)
        self.step.setAccessibleName("Jog step in counts")
        self.destination = QtWidgets.QSpinBox()
        self.destination.setRange(-(2**31), 2**31 - 1)
        self.destination.setAccessibleName("Absolute target in counts")
        jog_minus = button("Jog −", lambda: window._jog(self, -1))
        jog_plus = button("Jog +", lambda: window._jog(self, 1))
        go = button("Go to", lambda: window._move({self.axis.currentData(): self.destination.value()}))
        title = {"xy": "Home XY", "z": "Home Z", "turn": "Set turn zero"}[group]
        self.home = button(title, lambda: window._home(group))
        if sidebar:
            grid.addWidget(QtWidgets.QLabel("Axis"), 0, 0)
            grid.addWidget(self.axis, 0, 1)
            grid.addWidget(QtWidgets.QLabel("Jog step · counts"), 1, 0, 1, 2)
            grid.addWidget(self.step, 2, 0, 1, 2)
            grid.addWidget(jog_minus, 3, 0)
            grid.addWidget(jog_plus, 3, 1)
            grid.addWidget(QtWidgets.QLabel("Target · counts"), 4, 0, 1, 2)
            grid.addWidget(self.destination, 5, 0, 1, 2)
            if group == "z":
                # Home Z leads the lift controls, full width.
                grid.addWidget(go, 6, 0, 1, 2)
                layout.addWidget(self.home)
            else:
                grid.addWidget(go, 6, 0)
                grid.addWidget(self.home, 6, 1)
            for col in (0, 1):
                grid.setColumnStretch(col, 1)
        else:
            grid.addWidget(self.axis, 0, 0)
            grid.addWidget(self.step, 0, 1)
            grid.addWidget(jog_minus, 0, 2)
            grid.addWidget(jog_plus, 0, 3)
            grid.addWidget(QtWidgets.QLabel("Target"), 1, 0)
            grid.addWidget(self.destination, 1, 1)
            grid.addWidget(go, 1, 2)
            grid.addWidget(self.home, 1, 3)
        if group == "z":
            self.landmark = ContentComboBox()
            self.landmark.setAccessibleName("Lift landmark")
            grid.addWidget(self.landmark, 7, 0, 1, 2)
            grid.addWidget(button("Preview landmark", lambda: window.preview(
                {"z": self.landmark.currentData()}, self.landmark.currentText())), 8, 0, 1, 2)
        for action in self.commands.findChildren(QtWidgets.QPushButton):
            action.setObjectName("compactBtn")
        layout.addWidget(self.commands)
        row = QtWidgets.QHBoxLayout()
        self.summary = QtWidgets.QLabel("No pending target")
        self.summary.setWordWrap(True)
        self.move_button = button("Move", window.commit, "accent")
        self.cancel_button = button("Cancel · Esc", window.cancel, "compactBtn")
        if sidebar:
            layout.addWidget(self.summary)
            row.addWidget(self.move_button, 1)
        else:
            row.addWidget(self.summary, 1)
            row.addWidget(self.move_button)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)
        layout.addStretch()

    def configure(self, controller, cutaway):
        self.axis.clear()
        for name in self.names:
            if name in controller.motors.axes:
                self.axis.addItem(name.title() if name == "turn" else name.upper(), name)
        if self.group == "xy":
            self.home.setText("Home " + "".join(self.axis.itemText(i) for i in range(self.axis.count())))
        self.step.setValue(controller.settings.jog_step_raw if self.group == "z" and controller.settings else 10)
        if self.group == "z" and controller.station and "z" in controller.station.limits:
            # Typed targets stop at home (the top switch) like drags do.
            self.destination.setRange(*controller.station.limits["z"])
        if self.group == "z":
            self.landmark.clear()
            for count, label in sorted(getattr(cutaway, "stops", {}).items(), reverse=True):
                self.landmark.addItem(f"{label}  ·  {count}", count)

    def update_enabled(self, enabled, polling, pending):
        self.commands.setEnabled(enabled or polling)
        for action in self.commands.findChildren(QtWidgets.QPushButton):
            action.setEnabled(enabled)
        self.move_button.setEnabled(enabled and pending)
        self.cancel_button.setEnabled(pending)


class VerifiedCloseout(MotorCloseoutGuard):
    """Keep Stop and recovery available when stationary proof is missing."""

    @QtCore.Slot(object)
    def _closeout_finished(self, result):
        if isinstance(result, Exception) or (not result.waiting and not result.can_close):
            self._closing = False
            message = str(result) if isinstance(result, Exception) else result.message
            self.cancelled.emit(message)
            return
        super()._closeout_finished(result)


class MainWindow(QtWidgets.QMainWindow):
    home_trace = QtCore.Signal(str)

    def __init__(self, controller=None, *, layout_path=None):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.controller = controller or XYZController()
        self.layout_path = layout_path or station_data_directory("xyz_control") / "layout.json"
        self.ghost = {}
        self.ghost_load = False
        self._job = ""
        self._queued = None  # one operator action waiting for the background poll
        self.ask_home_all = self._ask_home_all
        self._stopping = False
        self._notice = ""
        self._live_owner = False
        self._last = {}
        self._last_status = None
        self._last_revision = None
        self._worker = LifecycleRunner(self)
        self._worker.finished.connect(self._finished)
        self._halt = LifecycleRunner(self)
        self._halt.finished.connect(self._halted)
        self._lifecycle = MotorLifecycle(self.controller.motors, stop_workers=self._stop_workers)
        self.safety = SafetyBanner()
        self.safety.recover_requested.connect(self._recover)
        self._guard = VerifiedCloseout(self, self._lifecycle, banner=self.safety, log=self._log)
        self._guard.cancelled.connect(self._close_cancelled)
        self.warning = GlassBanner("warning")
        self.console = ConsolePanel()
        self.home_trace.connect(self._log, Qt.QueuedConnection)
        self.controller.home_trace = self.home_trace.emit
        self.presenter = TwinPresenter(self.controller.twin.reader, now=self.controller.clock, parent=self)
        self.ports = None
        self.speed_dialog = None
        self.tray = Tray(self.controller.station)
        self.tray.refused.connect(self._refused)
        self.cutaway = Cutaway(self.presenter, self.controller.station)
        for surface in (self.tray, self.cutaway):
            surface.preview.connect(self.preview)
            surface.commit.connect(self.commit)
            surface.cancel.connect(self.cancel)
        self._build_tabs()
        strip = TelemetryStrip()
        self.connection = button("Connect", self._connect)
        self.arm = QtWidgets.QCheckBox("Motion armed")
        self.arm.clicked.connect(self._arm)
        self.stop_button = button("STOP ALL", self.stop, "safetyStop")
        self.stop_button.setMinimumSize(146, 42)
        self.home_all_button = button("Home all", self._home_all_clicked)
        self.home_all_button.setToolTip("Z to its top switch, then X and Y together (VB6 order). Any tab.")
        self.clearance = strip.add_kpi("top", "Top switch")
        self.slot = strip.add_kpi("slot", "Slot")
        strip.layout().insertWidget(1, self.tab_bar)
        for widget in (self.connection, self.arm, self.home_all_button, self.stop_button):
            strip.add_safety_action(widget)
        self.header = install_glass_shell(
            self, self.tabs, title=TITLE, subtitle="Crosshair · actual     Gold ring · target",
            badge="Bench-untested", banner=[self.safety, self.warning], telemetry_strip=strip, margins=8)
        self.status_button = button("Motor status", lambda: self._start("Motor status", self.controller.motor_status),
                                    "compactBtn")
        self.header.trailing.addWidget(self.status_button)
        self.limits_button = button("Speed limits", self._speed_limits, "compactBtn")
        self.header.trailing.addWidget(self.limits_button)
        self.ports_button = button("Ports", self._ports, "compactBtn")
        self.header.trailing.addWidget(self.ports_button)
        self.console_button = button("Console", self._show_consoles, "compactBtn")
        self.console_button.setCheckable(True)
        self.header.trailing.addWidget(self.console_button)
        self.reset_button = button("Reset layout", lambda: self.workspace.reset(), "compactBtn")
        self.header.trailing.addWidget(self.reset_button)
        self.escape = QtGui.QShortcut(Qt.Key_Escape, self)
        self.escape.activated.connect(self.cancel)
        self._restore_layout()
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._poll)
        self.timer.start()
        self.display_timer = QtCore.QTimer(self)
        self.display_timer.setInterval(100)
        self.display_timer.timeout.connect(self.refresh)
        self.display_timer.start()
        self._log("Bench-untested. Confirm the station map and travel limits before connecting.", "warn")
        for line in self.controller.import_notes:
            self._log(line, "warn")
        self._configured()
        self._show_pending()
        self.refresh()

    def _build_tabs(self):
        self.tabs = QtWidgets.QStackedWidget()
        self.tab_bar = QtWidgets.QTabBar()
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setExpanding(False)
        self.tab_bar.currentChanged.connect(self.tabs.setCurrentIndex)
        self.tabs.currentChanged.connect(self.tab_bar.setCurrentIndex)
        for key, step in (("Ctrl+Tab", 1), ("Ctrl+Shift+Tab", -1)):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self)
            shortcut.activated.connect(lambda delta=step: self.tabs.setCurrentIndex(
                (self.tabs.currentIndex() + delta) % self.tabs.count()))
        self.workspaces = {}
        self.consoles = {}
        self.controls = {}
        self.graphs = {}
        self.control_pages = {}
        self.confirm_home = ""
        self.track_xy = QtWidgets.QCheckBox("Auto-track")
        self.track_xy.setChecked(True)
        self.track = QtWidgets.QCheckBox("Auto-track")
        self.track.setChecked(True)

        def graph(name, row=0):
            panel = GraphCard(self.controller.telemetry, name)
            self.graphs[name or "all"] = panel
            title = f"{name.title()} telemetry" if name else "All motors"
            return CardSpec(name or "all", title, panel, ("right", row), min_width=540 if name else 650,
                            min_height=255, header_actions=panel.header, scrollable=False)

        def console(key, side="left", row=1):
            view = self.console if key == "overview" else ConsolePanel()
            if view is not self.console:
                view.edit.setDocument(self.console.edit.document())
            self.consoles[key] = view
            return CardSpec("console", "Console", view, (side, row), min_height=103, min_width=412,
                            header_actions=view.header_actions(), scrollable=False)

        def controls(group):
            panel = self.controls[group] = MotionPanel(self, group)
            page = self.control_pages[group] = QtWidgets.QStackedWidget()
            page.addWidget(panel)
            message = QtWidgets.QLabel("Not configured — set in Ports")
            message.setObjectName("panelTitle")
            message.setAlignment(Qt.AlignCenter)
            page.addWidget(message)
            return page

        def instrument(group, surface):
            body = QtWidgets.QWidget()
            layout = QtWidgets.QHBoxLayout(body)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout.addWidget(surface, 1)
            panel = controls(group)
            panel.setMinimumWidth(230)
            layout.addWidget(panel)
            return body

        def add(key, title, cards, **splits):
            space = CardWorkspace(cards, default_splits=splits, collapsible_side=False)
            self.workspaces[key] = space
            self.tabs.addWidget(space)
            self.tab_bar.addTab(title)

        overview = graph(None)
        overview = dataclasses.replace(overview, title="All motors · encoder counts")
        self._axis_readouts(self.graphs["all"])
        # The console (hidden by default) is alone on the left, so the plot spans the tab.
        add("overview", "Overview", [console("overview", row=0), overview], columns=.3)
        add("xy", "XY stage", [
            CardSpec("tray", "Tray", instrument("xy", self.tray), ("left", 0),
                     min_width=530, min_height=490, header_actions=(self.track_xy,)),
            console("xy"), graph("x"), graph("y", 1),
        ], columns=.56, left=.76, right=.5)
        add("z", "Z lift", [
            CardSpec("lift", "Z lift", instrument("z", self.cutaway), ("left", 0),
                     min_width=530, min_height=450, header_actions=(self.track,)),
            graph("z"), console("z", "right"),
        ], columns=.54, right=.73)
        self.compass = Compass()
        self.compass.preview.connect(self._preview_turn)
        self.compass.input.valueChanged.connect(self._turn_edited)
        self.compass.dial.cancel.connect(self.cancel)
        add("turn", "Rotator", [
            CardSpec("compass", "Turn angle", self.compass, ("left", 0), min_width=455, min_height=310),
            CardSpec("controls", "Turn controls · encoder counts", controls("turn"), ("left", 1),
                     min_width=454, min_height=220),
            graph("turn"), console("turn", "right"),
        ], columns=.47, left=.63, right=.69)
        self.home_xy = self.controls["xy"].home
        self.home_z = self.controls["z"].home
        self.turn_zero = self.controls["turn"].home

    @property
    def workspace(self):
        return self.tabs.currentWidget()

    def _restore_layout(self):
        record = layout_store.load_tabbed_layout(self.layout_path, self.workspaces)
        if record:
            for key, space in self.workspaces.items():
                space.restore(record["workspaces"][key])
            self.tabs.setCurrentWidget(self.workspaces[record["selected"]])
        self.console_button.setChecked(bool(record and record.get("console_visible") is True))
        self._show_consoles(self.console_button.isChecked())
        layout_store.restore_window_geometry(self, record, (1260, 830))
        self.tabs.currentChanged.connect(self._tab_changed)

    def _show_consoles(self, visible):
        for space in self.workspaces.values():
            space.set_card_visible("console", visible)

    def _tab_changed(self, index):
        self.cancel()
        # Qt normally wraps a shared plain-text document to its widest
        # editor, even when that editor is on a hidden tab.
        console = self.workspace.specs["console"].body
        edit = console.edit
        document = edit.document()
        document.setDocumentLayout(QtWidgets.QPlainTextDocumentLayout(document))
        edit.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        edit.setLineWrapMode(QtWidgets.QPlainTextEdit.WidgetWidth)
        if console.autoscroll_button.isChecked():
            bar = edit.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _show_pending(self):
        status = self.controller.pending()
        self.safety.show_status(status)
        self._live_owner = status.kind == "live"
        self.reconnect_for_stop = status.kind == "own" and not self.controller.motors.bound
        if self.reconnect_for_stop:
            self.safety.recover_button.hide()
            self.safety.label.setText("Unfinished XYZ operation. Connect for recovery to verify a stop "
                                      "on the original ports. Motion will remain disarmed.")

    def _ports(self):
        if self._busy() or self.controller.motors.bound or self.ports is not None:
            return
        self.ports = PortsDialog(self.controller, self)
        self.ports.finished.connect(self._ports_finished)
        self.ports.show()
        self.refresh()

    def _ports_finished(self, result):
        self.ports.deleteLater()
        self.ports = None
        if result:
            self.cancel()
            self._notice = ""
            self.tray.configure(self.controller.station)
            self.cutaway.configure(self.controller.station)
            self._log("XYZ ports saved. Review the bindings before connecting.")
            self._configured()
        self.refresh()

    def _configured(self):
        axes = self.controller.motors.axes
        self.compass.configure(self.controller.station)
        self.xy_available = {"x", "y"} <= axes.keys()
        self.tray.setEnabled(self.xy_available)
        self.cutaway.setEnabled("z" in axes)
        for key, panel in self.controls.items():
            panel.configure(self.controller, self.cutaway)
            self.control_pages[key].setCurrentIndex(0 if panel.axis.count() else 1)
        self._sync_speeds()
        for graph in self.graphs.values():
            graph.configured = set(axes)
            graph.pause.setChecked(False)
        if self.controller.station:
            profile = self.controller.station
            self._log(profile.sources)
            self._log("  ·  ".join(f"{k.upper()} {a.port} @{a.address}" for k, a in profile.axes.items()))
            self._log("Limits  " + "  ·  ".join(f"{k.upper()} {lo}…{hi}" for k, (lo, hi) in profile.limits.items()))

    def _refused(self, message):
        self.cancel()
        self._notice = message
        self.refresh()

    def _axis_readouts(self, card):
        """Actual, target, reference and speed per axis, under each axis's All motors trace."""
        self.rows = {}
        for i, key in enumerate(AXES):
            box = QtWidgets.QWidget()
            grid = QtWidgets.QGridLayout(box)
            grid.setContentsMargins(0, 2, 0, 0)
            grid.setHorizontalSpacing(6)
            grid.setVerticalSpacing(0)
            cells = [QtWidgets.QLabel(value) for value in ("—", "—", "Not homed", "—")]
            for row, (name, cell) in enumerate(zip(("Actual", "Target"), cells)):
                tag = QtWidgets.QLabel(name)
                tag.setObjectName("tableHint")
                grid.addWidget(tag, row, 0)
                grid.addWidget(cell, row, 1)
            for row, cell in enumerate(cells[2:], 2):
                cell.setObjectName("tableHint")
                grid.addWidget(cell, row, 0, 1, 2)
            card.add_info(i, box)
            self.rows[key] = cells

    def _sync_speeds(self):
        c = self.controller
        for group, panel in self.controls.items():
            panel.speed.configure(c)
            for name in panel.names:
                text = "—"
                if name in c.motors.axes:
                    scale = c.station.speeds[group]
                    raw = c.settings.velocity(group)
                    try:
                        scale.check(raw, c.settings.speed_limits[group])
                        text = f"{scale.physical(raw):.1f} {scale.unit}"
                    except ValueError:
                        text = "Blocked"
                    text += f"\n{raw:,} raw"
                self.rows[name][-1].setText(text)

    def _save_speed(self, group, raw):
        if not self._blocked() and self.controller.settings.velocity(group) != raw:
            self._save_speed_settings(lambda: self.controller.save_speed(group, raw))
        else:
            self._sync_speeds()

    def _save_speed_settings(self, save):
        if self._job == "Poll":
            self._start("Save speed", save)
            return
        try:
            save()
        except (HardwareError, ValueError, OSError) as exc:
            self._refused(str(exc))
        else:
            self._notice = ""
        self._sync_speeds()
        self.refresh()

    def _speed_limits(self):
        dialog = SpeedLimitsDialog(self.controller, self)

        def save():
            limits = dialog.limits
            self._save_speed_settings(lambda: self.controller.save_speed_limits(limits))

        self._show_speed_dialog(dialog, save)

    def _show_speed_dialog(self, dialog, accepted):
        # Modeless so STOP ALL remains available. A stop cancels the pending action.
        def finished(result):
            self.speed_dialog = None
            dialog.deleteLater()
            if result == expected and not self._blocked():
                accepted()
            self.refresh()

        self.speed_dialog = dialog
        expected = QtWidgets.QMessageBox.Yes if isinstance(dialog, QtWidgets.QMessageBox) else QtWidgets.QDialog.Accepted
        dialog.setWindowModality(Qt.NonModal)
        dialog.finished.connect(finished)
        dialog.show()
        self.refresh()

    def _log(self, message, level="info"):
        self.console.append_line(message, level)
        for view in self.consoles.values():
            if view is not self.console and view.autoscroll_button.isChecked():
                bar = view.edit.verticalScrollBar()
                bar.setValue(bar.maximum())

    def _busy(self):
        """Any worker job, including the background position poll."""
        return bool(self._job or self._stopping or self._guard.closing)

    def _blocked(self):
        """An operator action is running or waiting. The poll alone never blocks the controls."""
        return bool((self._job and self._job != "Poll") or self._queued or self.speed_dialog
                    or self._stopping or self._guard.closing)

    def _start(self, label, operation):
        if label != "Poll" and self._job == "Poll" and not self._blocked():
            # Polls run twice a second; run the operator's action as soon as
            # this one returns instead of dropping the click.
            self._queued = (label, operation)
            self.refresh()
            return
        if self._busy():
            return
        self._job = label
        if label != "Poll":
            self._notice = ""
            self._log(label)
        self._worker.start(operation)
        self.refresh()

    def _finished(self, result):
        label, self._job = self._job, ""
        queued, self._queued = self._queued, None
        if label == "Save speed":
            self._sync_speeds()
        if isinstance(result, Exception):
            self._notice = str(result)
            self._log(self._notice, "error")
        elif label != "Poll":
            if label == "Motor status":
                for line in result:
                    self._log(line)
            self._log(f"{label} complete.")
        if not self._guard.closing and (isinstance(result, Exception) or label != "Poll"):
            self._show_pending()
        if label == "Connect" and not isinstance(result, Exception):
            QtCore.QTimer.singleShot(0, self, self._offer_home_all)
        if queued and not self._guard.closing and not self._stopping:
            self._start(*queued)
            return
        self.refresh()

    def _offer_home_all(self):
        c = self.controller
        missing = [name for name, hit in c.home_switches.items() if not hit]
        if not missing or self._blocked() or not c.connected or c.fault or self._guard.closing:
            return
        if self.ask_home_all(missing):
            self.cancel()
            self._start("Home all", c.home_all)

    def _home_all_clicked(self):
        c = self.controller
        if self._blocked() or not c.connected or c.fault or self._guard.closing:
            return
        missing = [name for name in ("z", "x", "y") if name in c.motors.axes and name not in c.homed]
        if self.ask_home_all(missing):
            self.cancel()
            self._start("Home all", c.home_all)

    def _ask_home_all(self, missing):
        names = {"z": "Z top switch", "x": "X home switch", "y": "Y home switch"}
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Question)
        box.setWindowTitle("Home all axes?")
        box.setText("Not referenced: " + ", ".join(names[name] for name in missing) + "." if missing
                    else "Re-home every axis from its reference switches.")
        box.setInformativeText(
            "Home all axes now? Motion is armed, Z rises to its top switch, then X and Y "
            "run to their switches.\n\nCheck that the rod is empty and the path is clear. "
            "STOP ALL stays available.")
        home = box.addButton("Home all", QtWidgets.QMessageBox.AcceptRole)
        later = box.addButton("Not now", QtWidgets.QMessageBox.RejectRole)
        box.setDefaultButton(later)
        box.setEscapeButton(later)
        box.exec()
        return box.clickedButton() is home

    def _connect(self):
        if self.ports is not None:
            return
        self.cancel()
        if self.controller.motors.bound:
            self._start("Disconnect", self.controller.disconnect)
        elif self.reconnect_for_stop:
            self._recover()
        else:
            self._start("Connect", self.controller.connect)

    def _arm(self, checked):
        if checked:
            self._start("Arm motion", self.controller.arm)
        else:
            self._queued = None
            self.controller.disarm()
            self.cancel()
            self.refresh()

    def _recover(self):
        self.controller.disarm()
        self.cancel()

        def verify():
            with self.controller.telemetry.paused():
                result = self._lifecycle.recover_now()
            if not result.ok:
                raise RuntimeError(result.message)
        self._start("Verify stopped in place", verify)

    def _poll(self):
        if not self._busy() and self.controller.connected and not self.controller.fault:
            self._start("Poll", self.controller.poll)

    def _turn_edited(self):
        if "turn" in self.ghost and not self.compass.dial.dragging:
            self.cancel()

    def _preview_turn(self, angle):
        c = self.controller
        if (self._blocked() or c.active or not c.connected or c.stale or c.fault
                or "turn" not in c.homed or c.positions.get("turn") is None or not self.compass.scale):
            return
        target = turn_target(angle, self.compass.scale)
        try:
            c.check_target_limit("turn", target)
        except HardwareError as exc:
            self._refused(str(exc))
            return
        self.preview({"turn": target}, f"{angle:.1f}°")

    def preview(self, target, label):
        if self._guard.closing or self._stopping or self.controller.active:
            return
        self.confirm_home = ""
        self._notice = ""
        self.ghost = target.copy()
        self.ghost_load = label == "LOAD"
        values = "   ".join(f"{k.upper()} {v}" for k, v in target.items())
        panel = self.controls["turn" if "turn" in target else "z" if "z" in target else "xy"]
        panel.summary.setText(f"{label}   ·   {values}")
        panel.move_button.setText("Confirm XY move" if label == "Free XY" else "Move")
        self.refresh()

    def cancel(self):
        if self.speed_dialog:
            self.speed_dialog.reject()
        self.ghost = {}
        self.ghost_load = False
        self.confirm_home = ""
        self.tray.origin = None
        self.cutaway.dragging = self.tray.dragging = False
        self.compass.dial.end_drag()
        for panel in self.controls.values():
            panel.summary.setText("No pending target")
            panel.move_button.setText("Move")
        if hasattr(self, "header"):
            self.refresh()

    def commit(self):
        if self._blocked() or self.cutaway.dragging or self.tray.dragging or self.compass.dial.dragging:
            return
        if not self.controller.armed:
            self._notice = "Motion armed must be on before committing a target."
            self.refresh()
            return
        if self.confirm_home:
            name = self.confirm_home
            self.cancel()
            self._start(f"Reference {name.upper()}", lambda: self.controller.home(name, confirmed=True))
        elif self.ghost and self.ghost_load:
            # VB6 Load button: a switch search to the corner, not an absolute move.
            self.cancel()
            self._start("Move to LOAD", self.controller.move_to_load)
        elif self.ghost:
            self._move(self.ghost)

    def _home(self, name):
        self.cancel()
        if name == "z":
            self._start("Home Z", lambda: self.controller.home("z"))
            return
        self.confirm_home = name
        panel = self.controls[name]
        panel.summary.setText("Confirm the rod is empty and clear for XY homing."
                             if name == "xy" else "Confirm the stationary turn axis is at physical zero. "
                             "This relabels the encoder here.")
        panel.move_button.setText("Confirm home" if name == "xy" else "Confirm zero")
        self.refresh()

    def _move(self, target):
        if self._blocked():
            return
        self.cancel()
        label = "Move " + "  ".join(f"{k.upper()} {v}" for k, v in target.items())
        group = "xy" if {"x", "y"} & target.keys() else next(iter(target))
        self._manual_motion(group, label, lambda: self.controller.move(target))

    def _jog(self, panel, direction):
        if self._blocked():
            return
        self.cancel()
        name = panel.axis.currentData()
        delta = panel.step.value() * direction
        self._manual_motion(panel.group, f"Jog {name.upper()} {delta:+}", lambda: self.controller.jog(name, delta))

    def _manual_motion(self, group, label, operation):
        c = self.controller
        scale = c.station.speeds[group]
        raw = c.settings.velocity(group)
        try:
            scale.check(raw, c.settings.speed_limits[group])
        except ValueError as exc:
            self._refused(str(exc))
            return
        if group == "turn" or scale.physical(raw) < HIGH_SPEED_CONFIRM_CM_PER_SEC:
            self._start(label, operation)
            return
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Warning, "High speed confirmation",
                                    f"{label} at {scale.physical(raw):.1f} cm/s ({raw:,} raw counts/s)?",
                                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, self)
        box.setDefaultButton(QtWidgets.QMessageBox.No)
        self._show_speed_dialog(box, lambda: self._start(label, operation))

    def stop(self):
        if not self._stopping:
            self._stopping = True
            self._queued = None
            self.controller.request_stop()
            self.cancel()
            self._log("Stop requested on all axes.", "warn")
            self._halt.start(self.controller.stop)
        self.refresh()

    def _halted(self, result):
        self._stopping = False
        self.controller.disarm()
        self._sync_speeds()
        self._notice = str(result) if isinstance(result, Exception) else "Halt sent. Re-arm and home before moving."
        if not self._guard.closing and not self._job:
            self._show_pending()
        self._log(self._notice)
        self.refresh()

    def _follow(self, changed):
        if self.tray.dragging or self.cutaway.dragging:
            return
        for key, card, surface, track, axes in (
            ("xy", "tray", self.tray, self.track_xy, {"x", "y"}),
            ("z", "lift", self.cutaway, self.track, {"z", "turn"}),
        ):
            if not track.isChecked() or not axes.intersection(changed):
                continue
            space = self.workspaces[key]
            if space.collapsed[card]:
                space.toggle(card)
            point = surface.point(surface.actual)
            if key == "z" and "turn" in changed and "z" not in changed:
                point = QtCore.QPointF(surface.width() / 2, 25)
            if point is not None:
                scroll = space.cards[card].body
                point = surface.mapTo(scroll.widget(), point)
                scroll.ensureVisible(round(point.x()), round(point.y()), 70, 65)

    def refresh(self):
        c = self.controller
        snapshot = c.twin.snapshot()
        revision = (snapshot.epoch, snapshot.revision)
        if revision != self._last_revision or c.active:
            self.presenter.refresh()
            self._last_revision = revision
        positions = c.positions
        targets = c.targets or self.ghost
        changed = {k for k, value in positions.items() if self._last.get(k) != value}
        self._last = positions.copy()
        self.tray.track(positions, targets, c.load_counts, bool(c.active and {"x", "y"} & targets.keys()))
        self.cutaway.actual = positions.get("z")
        self.cutaway.target = targets.get("z")
        self.tray.update()
        self.cutaway.update()
        if changed:
            QtCore.QTimer.singleShot(0, self, lambda: self._follow(changed))
        for name, (actual, target, reference, _) in self.rows.items():
            actual.setText(str(positions.get(name, "—")))
            target.setText(str(targets.get(name, "—")))
            reference.setText("Not configured" if name not in c.motors.axes else
                              "Homed" if name in c.homed else "Not homed")
        stale = c.stale and not c.active
        moving_z = c.active and "z" in c.targets
        self.clearance.set_value("—" if stale or moving_z or "z" not in positions else
                                 ("Active" if c.top else "Released"))
        slot = c.station.observed_slot(positions) if c.station and {"x", "y"} <= c.homed and not stale else None
        self.slot.set_value("—" if slot is None else str(slot))
        status = c.state + (" · Armed" if c.armed else "")
        if status != self._last_status:
            self.header.set_status(status, "error" if c.fault else "active" if c.armed else "neutral")
            self._last_status = status
        ready = not self._blocked() and self.ports is None and not self._live_owner
        self.limits_button.setEnabled(ready and c.station is not None and not c.active)
        self.compass.track(positions.get("turn"), targets.get("turn"),
                           connected=self._job != "Disconnect" and c.connected,
                           zeroed="turn" in c.homed, moving=bool(c.active and "turn" in c.targets),
                           ready=ready and not stale and not c.fault and not c.active, now=c.clock())
        self.ports_button.setEnabled(ready and not c.motors.bound and not c.motors.is_holding()
                                     and c.settings is not None)
        self.connection.setText("Disconnect" if c.motors.bound else
                                "Connect for recovery" if self.reconnect_for_stop else "Connect")
        self.connection.setEnabled(ready and bool(c.motors.axes))
        self.status_button.setEnabled(ready and c.connected and not c.active)
        self.home_all_button.setEnabled(ready and c.connected and not c.active and not c.fault and not stale
                                        and bool({"z", "x", "y"} & c.motors.axes.keys()))
        self.arm.setChecked(c.armed)
        self.arm.setEnabled(ready and c.connected and not c.fault and not stale)
        enabled = self.arm.isEnabled() and c.armed
        # Keep keyboard focus in the count fields during short polling cycles.
        for key, panel in self.controls.items():
            panel.speed.setEnabled(ready and panel.speed.scale is not None and not c.active)
            pending = self.confirm_home == key or bool(self.ghost.keys() & set(panel.names))
            panel.update_enabled(enabled and bool(panel.axis.count()), self._job == "Poll" and c.armed, pending)
        has_xy = bool({"x", "y"} & c.motors.axes.keys())
        self.home_xy.setEnabled(enabled and has_xy and "z" in c.motors.axes)
        self.home_z.setEnabled(enabled and "z" in c.motors.axes)
        self.turn_zero.setEnabled(enabled and "turn" in c.motors.axes)
        message = c.problem or c.fault or self._notice
        if c.fault:
            message += " Verify stopped, then disconnect and reconnect."
        elif stale and c.connected and not self._stopping:
            message = "Stale reading. Motion blocked until fresh readback."
        elif not message and has_xy and "z" not in c.motors.axes:
            message = "Z is not configured. XY requires verified lift clearance. Enable Z in Ports."
        elif not message and c.connected and c.state == "Not homed":
            message = "Home enabled axes before moving. Home Z before XY. Verify physical zero before turning."
        if c.settings and not c.motors.bound:
            warning = conflicts(c.rapid, c.settings.ports, c.settings.addresses)
            message = " ".join(filter(None, (message, warning)))
        self.warning.set_text(message)
        self.warning.setVisible(bool(message))

    def _stop_workers(self):
        return not (self._job or self._stopping)

    def _close_cancelled(self, message):
        self._notice = message
        self._log(message, "error")
        self._show_pending()
        self.controller.telemetry.closing.clear()
        self.timer.start()
        self.refresh()

    def closeEvent(self, event):
        self.controller.telemetry.closing.set()
        if not self._guard.closing and (self.controller.motors.bound or self._busy()):
            self.timer.stop()
            self.stop()
        if self.controller.motors.bound or self._busy():
            self._guard.handle_close(event)
        else:
            event.accept()
        if event.isAccepted():
            self.timer.stop()
            self.display_timer.stop()
            self.controller.telemetry.shutdown()
            for graph in self.graphs.values():
                graph.dispose()
            record = dict(version=layout_store.TABBED_VERSION,
                          console_visible=self.console_button.isChecked(),
                          selected=list(self.workspaces)[self.tabs.currentIndex()],
                          workspaces={k: space.snapshot() for k, space in self.workspaces.items()},
                          geometry=list(self.normalGeometry().getRect()), maximized=self.isMaximized())
            layout_store.save_layout(self.layout_path, record)


def main() -> int:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    lock = lock_app_instance(APP_ID)
    if lock is None:
        return 1
    gui_gc.install(app)
    apply_window_bounds_guard(app)
    apply_glassmorphism_theme(app)
    assets = asset_directory("xyz_control_assets", Path(__file__).resolve().parents[1] / "assets")
    set_app_icon(app, "xyz_control_icon.png", assets)
    window = MainWindow()
    window.show()
    from rapidpy_common.updates import add_update_button, update_config

    # Check only: on the station the installer switches versions.
    from . import __version__

    window._updater = add_update_button(
        window, update_config(app=APP_ID, app_name="RapidPy XYZ Control",
                              repo="Institute-for-Rock-Magnetism/rapidpy-xyz-control"),
        version=__version__,
        busy_reason=lambda: ("Disconnect the motors before updating."
                             if window.controller.motors.bound else None),
    )
    window._updater.start()
    return app.exec()

