"""Linked, snapshot-only XYZ plots and visible-range CSV export."""
import csv
import time

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from rapidpy_common.glass import style_glass_plot
from rapidpy_common.plots import pg
from rapidpy_common.safety_ui import LifecycleRunner
from rapidpy_common.tokens import TOKENS
from rapidpy_common.widgets import ContentComboBox

from .station import AXES

FIELDS = ("target_position", "actual_position", "position_error", "velocity_1", "velocity_2", "actual_torque")
TRACES = {
    "Torque": ("actual_torque",),
    "Velocity": ("velocity_1", "velocity_2"),
    "Position error": ("position_error",),
    "Position": ("actual_position",),
}
UNSUPPORTED = "torque not reported by this drive"


def export_csv(path, visible):
    with open(path, "w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("timestamp", "axis", "port", "axis_name", *FIELDS, "gap", "event"))
        for name, rows in visible.items():
            for row in rows:
                values = (getattr(row.sample, field, None) for field in ("axis_name", *FIELDS))
                writer.writerow((row.timestamp, name, row.port, *values, row.gap, row.event))
    return f"Telemetry saved to {path}"


class Trace:
    def __init__(self, layout, row, title, master, color):
        self.label = QtWidgets.QLabel()
        self.title = title
        self.color = color
        # Side column: the trace label, plus any readouts a card adds (add_info).
        self.side = QtWidgets.QWidget()
        self.side.setFixedWidth(108)
        side = self.side_layout = QtWidgets.QVBoxLayout(self.side)
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(2)
        side.addStretch(1)
        side.addWidget(self.label)
        side.addStretch(1)
        layout.addWidget(self.side, row, 0)
        # Assemble the items before attaching them to a scene, avoiding
        # transient GraphicsView signal connections on PySide.
        plot_item = pg.PlotItem()
        self.curves = [pg.PlotCurveItem(pen=pg.mkPen(c, width=1.5), connect="finite", antialias=True)
                       for c in (color, TOKENS.plot_pens[4])]
        self.markers = [pg.PlotCurveItem(pen=pg.mkPen(c, style=QtCore.Qt.DashLine), connect="pairs")
                        for c in (TOKENS.secondary, TOKENS.accent, TOKENS.plot_pens[3], TOKENS.plot_pens[2])]
        self.message = pg.TextItem(color=TOKENS.text_muted, anchor=(.5, .5))
        for item in (*self.curves, *self.markers, self.message):
            plot_item.addItem(item, ignoreBounds=True)
        self.plot = pg.PlotWidget(plotItem=plot_item)
        layout.addWidget(self.plot, row, 1)
        layout.setRowStretch(row, 1)
        style_glass_plot(self.plot)
        self.plot.setMenuEnabled(False)
        self.plot.setMouseEnabled(x=False, y=True)
        self.plot.disableAutoRange()
        self.plot.setMinimumSize(100, 36)
        self.plot.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Ignored)
        font = QtGui.QFont()
        font.setPixelSize(11)
        for side in ("left", "bottom"):
            axis = self.plot.getAxis(side)
            axis.setTickFont(font)
            axis.enableAutoSIPrefix(False)
        self.plot.getAxis("left").setWidth(60)
        if master:
            self.plot.setXLink(master)
        if row != 3:
            self.plot.getAxis("bottom").setStyle(showValues=False, tickLength=0)
            self.plot.getAxis("bottom").setHeight(1)
        else:
            self.plot.getAxis("bottom").setHeight(19)

    def draw(self, rows, fields, origin, middle, auto, configured):
        data = [r for r in rows if r.sample or r.gap]
        times = np.array([r.timestamp - origin for r in data])
        latest = []
        low, high = np.inf, -np.inf
        for index, curve in enumerate(self.curves):
            if index >= len(fields):
                curve.clear()
                continue
            field = fields[index]
            values = np.array([getattr(r.sample, field, None) for r in data], dtype=float)
            curve.setData(times, values)
            valid = values[np.isfinite(values)]
            if len(valid):
                low, high = min(low, valid.min()), max(high, valid.max())
            latest.append(f"{values[-1]:.0f}" if len(values) and np.isfinite(values[-1]) else "—")
        value = " / ".join(latest)
        self.label.setText(f'<b style="color:{self.color}">{self.title}</b><br>{value}')
        if auto and low <= high:
            pad = max(1, (high - low) * .12)
            self.plot.setYRange(low - pad, high + pad, padding=0)
        ymin, ymax = self.plot.viewRange()[1]
        markers = [[], [], [], []]
        for r in rows:
            if r.gap:
                markers[3].extend([r.timestamp - origin] * 2)
            elif r.event:
                group = 2 if r.event.startswith("Home") else 0 if r.event.endswith("start") else 1
                markers[group].extend([r.timestamp - origin] * 2)
        for curve, xs in zip(self.markers, markers):
            if xs:
                curve.setData(xs, [ymin, ymax] * (len(xs) // 2))
            else:
                curve.clear()
        message = ""
        if not configured:
            message = "Not configured — set in Ports"
        elif fields == ("actual_torque",) and low > high and any(r.sample for r in data):
            message = UNSUPPORTED
        elif low > high:
            message = "No samples"
        self.message.setText(message)
        self.message.setPos(middle, (ymin + ymax) / 2)
        self.message.setVisible(bool(message))


class GraphCard(QtWidgets.QWidget):
    def __init__(self, telemetry, name=None):
        super().__init__()
        self.telemetry = telemetry
        self.names = (name,) if name else tuple(AXES)
        self.configured = set()
        self.visible_rows = {}
        self._frozen = None
        self._origin = 0.
        self._writer = LifecycleRunner(self)
        self._writer.finished.connect(self._written)
        self._dialog = None
        self._writing = False
        self._dirty = True
        self.window_size = ContentComboBox()
        self.window_size.setAccessibleName("Time window")
        for label, seconds in (("30 s", 30), ("2 min", 120), ("10 min", 600)):
            self.window_size.addItem(label, seconds)
        self.metric_combo = ContentComboBox(self)
        self.metric_combo.setAccessibleName("Metric for all motors")
        self.metric_combo.addItems(TRACES.keys())
        self.metric_combo.setCurrentText("Position")
        self.pause = QtWidgets.QPushButton("Pause")
        self.pause.setCheckable(True)
        self.pause.toggled.connect(self._pause)
        self.auto = QtWidgets.QCheckBox("Autoscale")
        self.auto.setChecked(True)
        self.export = QtWidgets.QPushButton("Export CSV")
        self.export.clicked.connect(self._choose_file)
        self.export.setEnabled(False)
        for btn in (self.pause, self.export):
            btn.setObjectName("compactBtn")
        self.selectors = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.selectors)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        if name is None:
            row.addWidget(self.metric_combo)
        else:
            self.metric_combo.hide()
        row.addWidget(self.window_size)
        self.header = (self.selectors, self.pause, self.auto, self.export)
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        layout = QtWidgets.QGridLayout()
        outer.addLayout(layout, 1)
        layout.setContentsMargins(10, 4, 10, 5)
        layout.setSpacing(3)
        self.traces = []
        titles = TRACES if name else ("X", "Y", "Z", "Turn")
        for i, title in enumerate(titles):
            master = self.traces[0].plot if i else None
            self.traces.append(Trace(layout, i, title, master, TOKENS.plot_pens[i]))
        self.history = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.history.setAccessibleName("Seconds before pause")
        self.history.setInvertedAppearance(True)
        self.history.hide()
        layout.addWidget(self.history, 4, 0, 1, 2)
        self.note = QtWidgets.QLabel()
        self.note.setObjectName("hint")
        self.note.setTextFormat(QtCore.Qt.PlainText)
        self.note.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Fixed)
        layout.addWidget(self.note, 5, 0, 1, 2)
        for signal in (self.window_size.currentIndexChanged, self.metric_combo.currentIndexChanged,
                       self.auto.toggled, self.history.valueChanged):
            signal.connect(self._changed)
        self.timer = QtCore.QTimer(self)
        self.timer.setTimerType(QtCore.Qt.PreciseTimer)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.redraw)

    def add_info(self, index, widget, width=150):
        """Show *widget* under trace *index*'s label (the side column widens to fit)."""
        trace = self.traces[index]
        trace.side_layout.insertWidget(trace.side_layout.count() - 1, widget)
        trace.side.setFixedWidth(width)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep the selectors readable when a divider leaves a narrow graph.
        header = self.pause.parentWidget()
        if header is None:
            return
        in_body = self.selectors.parentWidget() is self
        narrow = self.width() < (610 if len(self.names) > 1 else 465)
        if narrow != in_body:
            if narrow:
                self.layout().insertWidget(0, self.selectors, 0, QtCore.Qt.AlignCenter)
            else:
                row = header.layout()
                row.insertWidget(row.indexOf(self.pause), self.selectors)
            self.selectors.show()

    def showEvent(self, event):
        super().showEvent(event)
        self._dirty = True
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def dispose(self):
        self.timer.stop()
        for trace in self.traces:
            if trace.plot.getPlotItem() is not None:
                trace.plot.close()

    def _changed(self):
        self._dirty = True

    def _pause(self, paused):
        self.pause.setText("Live" if paused else "Pause")
        self._frozen = self.telemetry.snapshot(self.names) if paused else None
        self._origin = time.monotonic()
        self.history.setValue(0)
        self.history.setVisible(paused)
        self._changed()

    def redraw(self):
        if not self.traces or self._frozen is not None and not self._dirty:
            return
        data = self._frozen or self.telemetry.snapshot(self.names)
        width = self.window_size.currentData()
        if self._frozen is None:
            self._origin = time.monotonic()
        self.history.setMaximum(600 - width)
        right = -self.history.value()
        left = right - width
        self.visible_rows = {
            name: tuple(r for r in rows if left <= r.timestamp - self._origin <= right)
            for name, rows in data.items()
        }
        self.traces[0].plot.setXRange(left, right, padding=0)
        for i, trace in enumerate(self.traces):
            name = self.names[i % len(self.names)]
            fields = TRACES[self.metric_combo.currentText() if len(self.names) > 1 else trace.title]
            trace.draw(self.visible_rows[name], fields, self._origin, (left + right) / 2,
                       self.auto.isChecked(), name in self.configured)
        self.export.setEnabled(not self._writing and any(self.visible_rows.values()))
        notes = []
        rates = []
        for key, rows in self.visible_rows.items():
            for r in rows:
                if r.gap or r.event:
                    text = f"Gap · {r.gap}" if r.gap else r.event
                    notes.append((r.timestamp, bool(r.gap), f"{key.upper()}  {r.timestamp-self._origin:.1f} s  {text}"))
            recent = [r.timestamp for r in rows[-65:] if r.sample and r.timestamp >= self._origin + right - 3]
            if len(recent) > 1 and recent[-1] > recent[0]:
                hz = (len(recent) - 1) / (recent[-1] - recent[0])
                rates.append(f"{key.upper()} {hz:.1f} Hz")
        notes.sort()
        gaps = [text for _, gap, text in notes if gap]
        detail = gaps[-1] if gaps else "   ".join(rates)
        if notes and not gaps and len(self.names) == 1:
            detail += "   " + notes[-1][-1]
        self.note.setText("Raw drive units  ·  Time (s)" + (f"   |   {detail}" if detail else ""))
        legend = "Teal start · Maroon stop · Blue home · Amber gap"
        self.note.setToolTip("\n".join([legend] + [text for _, _, text in notes[-30:]]))
        self._dirty = False

    def _choose_file(self):
        if self._dialog:
            self._dialog.raise_()
            return
        # Freeze the exact rows on screen at the click. Keep STOP ALL usable.
        rows = self.visible_rows
        dialog = self._dialog = QtWidgets.QFileDialog(self, "Export motor telemetry")
        dialog.setOption(QtWidgets.QFileDialog.DontUseNativeDialog)
        dialog.setAcceptMode(QtWidgets.QFileDialog.AcceptSave)
        dialog.setDefaultSuffix("csv")
        dialog.setNameFilter("CSV files (*.csv)")
        dialog.selectFile("xyz-" + "-".join(self.names) + ".csv")
        dialog.fileSelected.connect(lambda path: self._save(path, rows))
        dialog.finished.connect(self._dismiss)
        dialog.show()

    def _dismiss(self):
        self._dialog.deleteLater()
        self._dialog = None

    def _save(self, path, rows):
        self._writing = True
        self.export.setEnabled(False)
        self._writer.start(lambda: export_csv(path, rows))

    def _written(self, result):
        self._writing = False
        self._changed()
        self.window()._log(str(result), "error" if isinstance(result, Exception) else "info")
