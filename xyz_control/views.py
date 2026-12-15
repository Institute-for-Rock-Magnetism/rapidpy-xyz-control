"""XYZ interactions on the shared changer deck and RAPID cutaway."""
import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from rapid_main.panels.twin_cutaway import TwinCutawayWidget
from rapid_main.twin.model import Axis
from rapidpy_common.tokens import TOKENS

try:
    from changer_xy_control.stage_scene import StageScene
except ModuleNotFoundError:
    from changer_xy_control.changer_xy_control.stage_scene import StageScene

Qt = QtCore.Qt
Point = QtCore.QPointF


def marker(painter, point, radius, *, ghost=False):
    pen = QtGui.QPen(QtGui.QColor(TOKENS.secondary if ghost else TOKENS.accent), 2.5)
    if ghost:
        pen.setStyle(Qt.DashLine)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)
    painter.drawEllipse(point, radius, radius)
    painter.drawLine(point + Point(-radius, 0), point + Point(radius, 0))
    painter.drawLine(point + Point(0, -radius), point + Point(0, radius))


DISPLAY_SNAP = .1  # of OneStep (about 100 counts, 1.3 mm)


class Tray(StageScene):
    preview = QtCore.Signal(dict, str)
    commit = QtCore.Signal()
    cancel = QtCore.Signal()
    refused = QtCore.Signal(str)

    def __init__(self, station):
        super().__init__(1, 100)
        self.setMinimumSize(260, 242)
        self.actual = self.target = self.origin = self.load = None
        self.dragging = self.moving = False
        self.setFocusPolicy(Qt.StrongFocus)
        self.holeSelected.connect(self.select)
        self.holeActivated.connect(self.activate)
        self.specialTargetSelected.connect(self.select)
        self.specialTargetActivated.connect(self.activate)
        self.configure(station)

    def configure(self, station):
        self.station = station
        cups = {i: (x, y) for i, x, y in station.table.xy_positions} if station else {}
        self.set_calibrations(cups)
        self.set_target_hole(None)
        self.fit = None
        if len(cups) == 100:
            # Only free drags and between-cup readbacks use a fit. Cup
            # commands and rings use the exact saved pair and engraved centre.
            raw = np.array([(*xy, 1) for xy in cups.values()], dtype=float)
            grid = np.array([self._logical_positions[i].toTuple() for i in cups])
            fit, _, rank, _ = np.linalg.lstsq(raw, grid, rcond=None)
            if rank == 3 and np.linalg.matrix_rank(fit[:2]) == 2:
                self.fit = fit

    @property
    def centers(self):
        return self._hole_centers()

    def _cup_label_rect(self, point, radius):
        # Keep three-digit cup numbers and LOAD legible in the compact card.
        rect = super()._cup_label_rect(point, radius)
        return rect.adjusted(-10, -3, 10, 3)

    def transform(self):
        rect, scale = self._layout_rect()
        (a, b), (c, d), (x, y) = self.fit * scale
        return QtGui.QTransform(a, b, c, d, rect.left() + x - self._min_x * scale,
                                rect.top() + y - self._min_y * scale)

    def point(self, values):
        if values and {"x", "y"} <= values.keys():
            if values == self.load:
                return self._loading_cup_center()
            slot = self.station.observed_slot(values)
            if slot is None:
                slot = self.display_slot(values)
            if slot is not None:
                return self.centers[slot]
            if self.fit is not None:
                point = self.transform().map(Point(values["x"], values["y"]))
                rect = self._layout_rect()[0]
                return Point(min(max(point.x(), rect.left()), rect.right()),
                             min(max(point.y(), rect.top()), rect.bottom()))
        return None

    def display_slot(self, values):
        """The cup the cross is drawn on. Wider than the 2% OneStep motion check
        (home sits ~40 counts from cup 46), so a stage resting in a cup reads as
        centred there. Display only: rings and readiness keep observed_slot."""
        reach = abs(self.station.motion.one_step) * DISPLAY_SNAP
        off, slot = min(((max(abs(values["x"] - x), abs(values["y"] - y)), slot)
                         for slot, x, y in self.station.table.xy_positions), default=(None, None))
        return slot if off is not None and off <= reach and slot in self.centers else None

    def _current_marker_point(self):
        return self.point(self.actual)

    def track(self, positions, targets, load, moving):
        self.load = load
        self.actual = {k: positions[k] for k in ("x", "y") if k in positions}
        self.target = ({**self.actual, **targets} if {"x", "y"} & targets.keys() else None)
        self.moving = moving
        self.set_current_xy(positions.get("x"), positions.get("y"))
        self.set_loading_position_active(self.actual == load)
        self.set_current_hole(self.station.observed_slot(positions) if self.station else None)
        slot = self.station.observed_slot(self.target) if self.target and self.station else None
        self.set_target_hole(slot)
        if load and self.target == load:
            self.set_special_target(self.LOAD_TARGET)

    def paintEvent(self, event):
        super().paintEvent(event)
        with QtGui.QPainter(self) as painter:
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            if self.moving and (pt := self.point(self.actual)) is not None:
                painter.setPen(QtGui.QPen(QtGui.QColor(TOKENS.accent), 2, Qt.DashLine))
                painter.drawEllipse(pt, self._cup_radius()+8, self._cup_radius()+8)
            if self._target_hole is None and self._special_target is None:
                pt = self.point(self.target)
                if pt is not None:
                    marker(painter, pt, self._cup_radius()+4, ghost=True)

    def select(self, hole):
        if hole == self.LOAD_TARGET:
            if self.load is None:
                self.refused.emit("Home XY to measure the LOAD switches first.")
                return
            self.preview.emit(self.load, "LOAD")
        else:
            slot = self.CENTER_DROP_HOLE if hole == self.CENTER_TARGET else hole
            self.preview.emit(self.station.target(slot), f"Cup {slot}")

    def activate(self, hole):
        if hole != self.LOAD_TARGET or self.load is not None:
            self.commit.emit()

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.cancel.emit()
            return
        actual = self.point(self.actual)
        if (event.button() == Qt.LeftButton and actual is not None and self.fit is not None
                and (event.position() - actual).manhattanLength() <= self._cup_radius() + 3):
            self.origin = event.position()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.origin = None
        super().mouseDoubleClickEvent(event)

    def _drag(self, pos):
        if (pos - self.origin).manhattanLength() >= QtWidgets.QApplication.startDragDistance():
            self.dragging = True
        if self.dragging:
            inverse, valid = self.transform().inverted()
            if valid:
                raw = inverse.map(pos)
                self.preview.emit({"x": round(raw.x()), "y": round(raw.y())}, "Free XY")

    def mouseMoveEvent(self, event):
        if self.origin is not None:
            self._drag(event.position())
        else:
            special = self._special_target_at(event.position())
            label = "LOAD" if special == self.LOAD_TARGET else f"Cup {self._nearest_hole(event.position())}"
            self.setToolTip(f"{label} - click to preview, double-click to move")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.origin is not None:
            self._drag(event.position())
            self.origin = None
            self.dragging = False


class Cutaway(TwinCutawayWidget):
    preview = QtCore.Signal(dict, str)
    commit = QtCore.Signal()
    cancel = QtCore.Signal()

    def __init__(self, presenter, station):
        super().__init__(presenter, show_vacuum=False)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(196, 280)
        self.setToolTip("Drag the lift. Nudge with ↑ / ↓ or wheel. Enter commits, Esc cancels.")
        self.actual = self.target = None
        self.dragging = False
        self.configure(station)

    def configure(self, station):
        self.station = station
        if station:
            self.scale = next(a.unit_per_count for a in station.geometry.axes if a.axis == Axis.LIFT)
            self.stops = {0: "Top"}
            z = station.settings
            for raw, label in ((z.pickup_raw, "Pickup"), (z.dropoff_raw, "Dropoff"),
                               (z.target_raw, "Target"), (z.susceptibility_meter_raw, "Susceptibility")):
                if self.in_range(raw):
                    self.stops.setdefault(raw, label)
            for st in station.geometry.stations:
                if st.enabled and st.center_raw is not None and self.in_range(st.center_raw):
                    self.stops.setdefault(st.center_raw, st.kind.name.replace("_", " "))

    def in_range(self, raw):
        low, high = self.station.limits["z"]
        return low <= raw <= high

    def point(self, raw):
        tr = self.last_transform
        if tr and tr.calibrated and raw is not None:
            return Point(tr.center_x, tr.z_to_y(raw * self.scale))
        return None

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.station or self._presenter.unavailable:
            return
        with QtGui.QPainter(self) as painter:
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            for raw, ghost in ((self.actual, False), (self.target, True)):
                pt = self.point(raw)
                if pt is not None:
                    marker(painter, pt, 11 if ghost else 7, ghost=ghost)
                    if ghost:
                        label = f"Z {raw}  {self.stops.get(raw, '')}"
                        rect = QtCore.QRectF(6, pt.y() - 27, painter.fontMetrics().horizontalAdvance(label)+14, 23)
                        painter.fillRect(rect, QtGui.QColor(TOKENS.panel_opaque))
                        painter.drawText(rect, Qt.AlignCenter, label)

    def _select(self, y):
        tr = self.last_transform
        raw = round((tr.z_top_cm - (y - tr.top_y) / tr.px_per_cm) / self.scale)
        nearest = min(self.stops, key=lambda pos: abs(pos - raw))
        if abs(self.point(nearest).y() - y) <= 8:
            raw = nearest
        self.preview.emit({"z": raw}, self.stops.get(raw, "Lift"))

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.cancel.emit()
        elif event.button() == Qt.LeftButton and self.station and not self._presenter.unavailable:
            self.setFocus()
            tr = self.last_transform
            if tr and tr.calibrated and abs(event.position().x() - tr.center_x) <= 20:
                self.dragging = True
                self._select(event.position().y())

    def mouseMoveEvent(self, event):
        if self.dragging:
            self._select(event.position().y())

    def mouseReleaseEvent(self, event):
        if self.dragging and event.button() == Qt.LeftButton:
            self._select(event.position().y())
            self.dragging = False

    def nudge(self, direction):
        pos = self.target if self.target is not None else self.actual
        if pos is not None:
            raw = pos + direction
            self.preview.emit({"z": raw}, self.stops.get(raw, "Lift"))

    def wheelEvent(self, event):
        if event.angleDelta().y():
            self.nudge(1 if event.angleDelta().y() > 0 else -1)
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right):
            self.nudge(1 if event.key() in (Qt.Key_Up, Qt.Key_Right) else -1)
        elif event.key() in (Qt.Key_Enter, Qt.Key_Return) and self.target is not None:
            if not event.isAutoRepeat():
                self.commit.emit()
        else:
            super().keyPressEvent(event)

