"""RapidPy XYZ Control — manual motion with RAPID's two instrument views."""
from pathlib import Path
import sys

from PySide6 import QtCore, QtGui, QtWidgets

from rapid_main.panels.twin_presenter import TwinPresenter
from rapidpy_common import gui_gc, layout_store
from rapidpy_common.glass import apply_glassmorphism_theme, install_glass_shell
from rapidpy_common.paths import station_data_directory
from rapidpy_common.resources import asset_directory
from rapidpy_common.safety_ui import LifecycleRunner, SafetyBanner, lock_app_instance
from rapidpy_common.ui import apply_window_bounds_guard, set_app_icon
from rapidpy_common.widgets import ConsolePanel, GlassBanner, TelemetryStrip
from rapidpy_common.workspace import CardSpec, CardWorkspace

from .controller import APP_ID, XYZController
from .ports import PortsDialog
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


class TwinPanel(QtWidgets.QWidget):
    """Keep both views legible in a narrow or re-docked card."""

    def __init__(self):
        super().__init__()
        self.views = QtWidgets.QBoxLayout(QtWidgets.QBoxLayout.LeftToRight, self)
        self.views.setContentsMargins(6, 4, 6, 6)

    def eventFilter(self, watched, event):
        # A horizontal layout has a minimum width wider than a narrow card.
        # Observe the viewport, which can shrink past that minimum.
        if event.type() == QtCore.QEvent.Resize:
            box = QtWidgets.QBoxLayout
            self.views.setDirection(box.TopToBottom if watched.width() < 600 else box.LeftToRight)
        return super().eventFilter(watched, event)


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
        self.tray = Tray(self.controller.station)
        self.tray.refused.connect(self._refused)
        self.cutaway = Cutaway(self.presenter, self.controller.station)
        self.twins = TwinPanel()
        for surface in (self.tray, self.cutaway):
            self.twins.views.addWidget(surface, 1)
            surface.preview.connect(self.preview)
            surface.commit.connect(self.commit)
            surface.cancel.connect(self.cancel)
        self.track = QtWidgets.QCheckBox("Auto-track")
        self.track.setChecked(True)
        self.workspace = CardWorkspace([
            CardSpec("twins", "Tray and lift", self.twins, ("left", 0), min_width=320,
                     header_actions=(self.track,)),
            CardSpec("controls", "Motion · encoder counts", self._controls(), ("right", 0),
                     min_width=374, min_height=380),
            CardSpec("console", "Console", self.console, ("right", 1), min_height=140,
                     header_actions=self.console.header_actions(), scrollable=False),
        ], default_splits={"columns": .62, "right": .69}, collapsible_side=False)
        self.workspace.cards["twins"].body.viewport().installEventFilter(self.twins)
        strip = TelemetryStrip()
        self.connection = button("Connect", self._connect)
        self.arm = QtWidgets.QCheckBox("Motion armed")
        self.arm.clicked.connect(self._arm)
        self.stop_button = button("STOP ALL", self.stop, "safetyStop")
        self.stop_button.setMinimumSize(146, 42)
        self.clearance = strip.add_kpi("top", "Top switch")
        self.slot = strip.add_kpi("slot", "Slot")
        for widget in (self.connection, self.arm, self.stop_button):
            strip.add_safety_action(widget)
        self.header = install_glass_shell(
            self, self.workspace, title=TITLE, subtitle="Crosshair · actual     Gold ring · target",
            badge="Bench-untested", banner=[self.safety, self.warning], telemetry_strip=strip, margins=8)
        self.status_button = button("Motor status", lambda: self._start("Motor status", self.controller.motor_status),
                                    "compactBtn")
        self.header.trailing.addWidget(self.status_button)
        self.ports_button = button("Ports", self._ports, "compactBtn")
        self.header.trailing.addWidget(self.ports_button)
        self.header.trailing.addWidget(button("Reset layout", self.workspace.reset, "compactBtn"))
        self.escape = QtGui.QShortcut(Qt.Key_Escape, self)
        self.escape.activated.connect(self.cancel)
        record = layout_store.load_layout(self.layout_path, card_keys=self.workspace.specs)
        if record:
            self.workspace.restore(record)
        layout_store.restore_window_geometry(self, record, (1260, 830))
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
        self.xy_available = {"x", "y"} <= axes.keys()
        xy = "".join(k.upper() for k in ("x", "y") if k in axes)
        self.home_xy.setText(f"Home {xy or 'XY'}")
        self.tray.setEnabled(self.xy_available)
        self.cutaway.setEnabled("z" in axes)
        self.axis.clear()
        for name in axes:
            self.axis.addItem(name.title() if name == "turn" else name.upper())
        if self.controller.station:
            profile = self.controller.station
            self._log(profile.sources)
            self._log("  ·  ".join(f"{k.upper()} {a.port} @{a.address}" for k, a in profile.axes.items()))
            self._log("Limits  " + "  ·  ".join(f"{k.upper()} {lo}…{hi}" for k, (lo, hi) in profile.limits.items()))

    def _refused(self, message):
        self.cancel()
        self._notice = message
        self.refresh()

    def _controls(self):
        body = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(body)
        layout.setContentsMargins(6, 8, 6, 8)
        layout.setSpacing(6)
        grid = QtWidgets.QGridLayout()
        for col, label in enumerate(("Axis", "Actual", "Target", "Reference")):
            grid.addWidget(QtWidgets.QLabel(label), 0, col)
        self.rows = {}
        for row, (key, title) in enumerate(zip(AXES, ("X", "Y", "Z · lift", "Turn")), 1):
            cells = [QtWidgets.QLabel(value) for value in (title, "—", "—", "Not homed")]
            for col, cell in enumerate(cells):
                grid.addWidget(cell, row, col)
            self.rows[key] = cells[1:]
        layout.addLayout(grid)
        self.commands = QtWidgets.QWidget()
        actions = QtWidgets.QGridLayout(self.commands)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(4)
        self.axis = QtWidgets.QComboBox()
        self.axis.setAccessibleName("Jog or go-to axis")
        self.step = QtWidgets.QSpinBox()
        self.step.setRange(1, 2**31 - 1)
        self.step.setValue(10)
        self.axis.currentTextChanged.connect(self._axis_changed)
        self.step.setFixedWidth(86)
        self.axis.setFixedWidth(86)
        self.step.setAccessibleName("Jog step in counts")
        self.destination = QtWidgets.QSpinBox()
        self.destination.setRange(-(2**31), 2**31 - 1)
        self.destination.setAccessibleName("Absolute target in counts")
        actions.addWidget(self.axis, 0, 0)
        actions.addWidget(self.step, 0, 1)
        actions.addWidget(button("Jog −", lambda: self._jog(-1)), 0, 2)
        actions.addWidget(button("Jog +", lambda: self._jog(1)), 0, 3)
        actions.addWidget(QtWidgets.QLabel("Target"), 1, 0)
        actions.addWidget(self.destination, 1, 1, 1, 2)
        actions.addWidget(button("Go to", self._goto), 1, 3)
        self.home_z = button("Home Z", lambda: self._home("z"))
        self.home_xy = button("Home XY", lambda: self._home("xy"))
        self.turn_zero = button("Set turn zero", lambda: self._home("turn"))
        actions.addWidget(self.home_z, 2, 0)
        actions.addWidget(self.home_xy, 2, 1)
        actions.addWidget(self.turn_zero, 2, 2, 1, 2)
        for action in self.commands.findChildren(QtWidgets.QPushButton):
            action.setObjectName("compactBtn")
        layout.addWidget(self.commands)
        self.summary = QtWidgets.QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        row = QtWidgets.QHBoxLayout()
        self.move_button = button("Move", self.commit, "accent")
        self.cancel_button = button("Cancel · Esc", self.cancel)
        row.addWidget(self.move_button)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)
        hint = QtWidgets.QLabel("Click a cup or drag a marker to preview. Double-click a cup to move. "
                                "Use ↑ / ↓ or the wheel on the lift to adjust, then Enter to move.")
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        layout.addWidget(hint)
        layout.addStretch()
        self.confirm_home = ""
        self.cancel()
        return body

    def _axis_changed(self, label):
        self.step.setValue(self.controller.settings.jog_step_raw if label == "Z" else 10)

    def _log(self, message, level="info"):
        self.console.append_line(message, level)

    def _busy(self):
        """Any worker job, including the background position poll."""
        return bool(self._job or self._stopping or self._guard.closing)

    def _blocked(self):
        """An operator action is running or waiting. The poll alone never blocks the controls."""
        return bool((self._job and self._job != "Poll") or self._queued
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

    def _ask_home_all(self, missing):
        names = {"z": "Z top switch", "x": "X home switch", "y": "Y home switch"}
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Question)
        box.setWindowTitle("Home all axes?")
        box.setText("Not hit: " + ", ".join(names[name] for name in missing) + ".")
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
            result = self._lifecycle.recover_now()
            if not result.ok:
                raise RuntimeError(result.message)
        self._start("Verify stopped in place", verify)

    def _poll(self):
        if not self._busy() and self.controller.connected and not self.controller.fault:
            self._start("Poll", self.controller.poll)

    def preview(self, target, label):
        if self._guard.closing or self._stopping or self.controller.active:
            return
        self.confirm_home = ""
        self._notice = ""
        self.ghost = target.copy()
        values = "   ".join(f"{k.upper()} {v}" for k, v in target.items())
        self.summary.setText(f"{label}   ·   {values}")
        self.move_button.setText("Confirm XY move" if label == "Free XY" else "Move")
        self.refresh()

    def cancel(self):
        self.ghost = {}
        self.confirm_home = ""
        self.tray.origin = None
        self.cutaway.dragging = self.tray.dragging = False
        self.summary.setText("No pending target")
        self.move_button.setText("Move")
        if hasattr(self, "header"):
            self.refresh()

    def commit(self):
        if self._blocked() or self.cutaway.dragging or self.tray.dragging:
            return
        if not self.controller.armed:
            self._notice = "Motion armed must be on before committing a target."
            self.refresh()
            return
        if self.confirm_home:
            name = self.confirm_home
            self.cancel()
            self._start(f"Reference {name.upper()}", lambda: self.controller.home(name, confirmed=True))
        elif self.ghost:
            self._move(self.ghost)

    def _home(self, name):
        self.cancel()
        if name == "z":
            self._start("Home Z", lambda: self.controller.home("z"))
            return
        self.confirm_home = name
        self.summary.setText("Confirm the rod is empty and clear for XY homing."
                             if name == "xy" else "Confirm the stationary turn axis is at physical zero. "
                             "This relabels the encoder here.")
        self.move_button.setText("Confirm home" if name == "xy" else "Confirm zero")
        self.refresh()

    def _move(self, target):
        self.cancel()
        label = "Move " + "  ".join(f"{k.upper()} {v}" for k, v in target.items())
        self._start(label, lambda: self.controller.move(target))

    def _goto(self):
        self._move({self.axis.currentText().lower(): self.destination.value()})

    def _jog(self, direction):
        self.cancel()
        name = self.axis.currentText().lower()
        delta = self.step.value() * direction
        self._start(f"Jog {name.upper()} {delta:+}", lambda: self.controller.jog(name, delta))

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
        self._notice = str(result) if isinstance(result, Exception) else "Halt sent. Re-arm and home before moving."
        if not self._guard.closing and not self._job:
            self._show_pending()
        self._log(self._notice)
        self.refresh()

    def _follow(self, changed):
        if not self.track.isChecked() or self.tray.dragging or self.cutaway.dragging:
            return
        if self.workspace.collapsed["twins"]:
            self.workspace.toggle("twins")
        scroll = self.workspace.cards["twins"].body
        if "z" in changed or "turn" in changed:
            surface = self.cutaway
            point = surface.point(surface.actual)
            if "turn" in changed and "z" not in changed:
                point = QtCore.QPointF(surface.width() / 2, 25)
        else:
            surface = self.tray
            point = surface.point(surface.actual)
        if point is not None:
            p = surface.mapTo(self.twins, point.toPoint())
            scroll.ensureVisible(p.x(), p.y(), 70, 65)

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
        for name, (actual, target, reference) in self.rows.items():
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
        self.ports_button.setEnabled(ready and not c.motors.bound and not c.motors.is_holding()
                                     and c.settings is not None)
        self.connection.setText("Disconnect" if c.motors.bound else
                                "Connect for recovery" if self.reconnect_for_stop else "Connect")
        self.connection.setEnabled(ready and bool(c.motors.axes))
        self.status_button.setEnabled(ready and c.connected and not c.active)
        self.arm.setChecked(c.armed)
        self.arm.setEnabled(ready and c.connected and not c.fault and not stale)
        enabled = self.arm.isEnabled() and c.armed
        # Keep keyboard focus in the count fields during short polling cycles.
        self.commands.setEnabled(enabled or (self._job == "Poll" and c.armed))
        for action in self.commands.findChildren(QtWidgets.QPushButton):
            action.setEnabled(enabled)
        has_xy = bool({"x", "y"} & c.motors.axes.keys())
        self.home_xy.setEnabled(enabled and has_xy and "z" in c.motors.axes)
        self.home_z.setEnabled(enabled and "z" in c.motors.axes)
        self.turn_zero.setEnabled(enabled and "turn" in c.motors.axes)
        pending = bool(self.ghost or self.confirm_home)
        self.move_button.setEnabled(enabled and pending)
        self.cancel_button.setEnabled(pending)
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
        self.timer.start()
        self.refresh()

    def closeEvent(self, event):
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
            record = dict(self.workspace.snapshot(), version=layout_store.LAYOUT_VERSION,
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
    return app.exec()

