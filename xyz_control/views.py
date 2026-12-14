"""Input and target overlays for the same two surfaces RAPID main displays."""
import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from rapid_main.panels.twin_cutaway import ChangerInsetWidget, TwinCutawayWidget
from rapid_main.twin.model import Axis
from rapidpy_common.tokens import TOKENS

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


class Tray(ChangerInsetWidget):
    preview = QtCore.Signal(dict, str)
    commit = QtCore.Signal()
    cancel = QtCore.Signal()

    def __init__(self, presenter, station):
        super().__init__(presenter)
        self.station = station
        self.setMaximumSize(4096, 4096)
        self.setMinimumSize(206, 250)
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setToolTip("Click a slot to preview. Double-click to move. Drag the solid marker for free XY.")
        self.centers = {}
        self.radius = 0.
        self.actual = self.target = self.origin = None
        self.dragging = False
        self.transform = QtGui.QTransform()
        if station:
            # Fit orientation and pitch only. Each cell is painted at its exact
            # calibrated counts, and slot commands always use the original pair.
            slots = [s for s in station.geometry.changer.slots if s.logical_xy is not None]
            raw = np.array([(*s.raw_xy, 1) for s in slots], dtype=float).reshape(-1, 3)
            grid = np.array([s.logical_xy for s in slots], dtype=float).reshape(-1, 2)
            fit, _, rank, _ = np.linalg.lstsq(raw, grid, rcond=None)
            if rank == 3 and np.linalg.matrix_rank(fit[:2]) == 2:
                self.project = fit[:2]
            else:
                # A sparse calibration can still be plotted in raw X/Y.
                self.project = np.eye(2) / abs(station.motion.one_step)

    def _tray_layout(self, grid_rect, geom):
        points = np.array([s.raw_xy for s in geom.slots]) @ self.project
        low, high = points.min(axis=0), points.max(axis=0)
        width, height = high - low + 1.2
        pitch = min(grid_rect.width() / width, grid_rect.height() / height)
        cx, cy = (high + low) / 2
        (a, b), (c, d) = self.project * pitch
        self.transform = QtGui.QTransform(a, -b, c, -d, grid_rect.center().x() - cx * pitch,
                                           grid_rect.center().y() + cy * pitch)
        self.centers = {s.number: self.transform.map(Point(*s.raw_xy)) for s in geom.slots}
        self.radius = max(3., min(24., pitch * .38))
        return pitch, self.radius, self.centers

    def point(self, values):
        if values and "x" in values and "y" in values:
            return self.transform.map(Point(values["x"], values["y"]))
        return None

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.centers or self._presenter.unavailable:
            return
        with QtGui.QPainter(self) as painter:
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            font = painter.font()
            font.setPixelSize(max(8, min(13, int(self.radius))))
            painter.setFont(font)
            for slot, pt in self.centers.items():
                empty = slot == self.station.table.hole_slot
                painter.setPen(QtGui.QColor(TOKENS.accent_contrast if empty else TOKENS.text))
                painter.drawText(QtCore.QRectF(pt.x()-15, pt.y()-10, 30, 20), Qt.AlignCenter, str(slot))
            for values, ghost in ((self.actual, False), (self.target, True)):
                pt = self.point(values)
                if pt is not None:
                    marker(painter, pt, self.radius + (5 if ghost else 2), ghost=ghost)

    def _select(self, point):
        for slot, center in self.centers.items():
            if QtCore.QLineF(center, point).length() <= self.radius + 1:
                label = "Empty hole" if self.station.table.is_empty(slot) else "Slot"
                self.preview.emit(self.station.target(slot), f"{label} {slot}")
                return True
        return False

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.cancel.emit()
        elif event.button() == Qt.LeftButton and self.centers and not self._presenter.unavailable:
            pos = event.position()
            actual = self.point(self.actual)
            if actual is not None and (pos - actual).manhattanLength() <= self.radius + 6:
                self.origin = pos
            else:
                self._select(pos)

    def mouseDoubleClickEvent(self, event):
        self.origin = None
        if event.button() == Qt.LeftButton and not self._presenter.unavailable and self._select(event.position()):
            self.commit.emit()

    def _drag(self, pos):
        if (pos - self.origin).manhattanLength() >= QtWidgets.QApplication.startDragDistance():
            self.dragging = True
        if self.dragging:
            inverse, valid = self.transform.inverted()
            if valid:
                raw = inverse.map(pos)
                self.preview.emit({"x": round(raw.x()), "y": round(raw.y())}, "Free XY")

    def mouseMoveEvent(self, event):
        if self.origin is not None:
            self._drag(event.position())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.origin is not None:
            self._drag(event.position())
            if not self.dragging:
                self._select(event.position())
            self.origin = None
            self.dragging = False


class Cutaway(TwinCutawayWidget):
    preview = QtCore.Signal(dict, str)
    commit = QtCore.Signal()
    cancel = QtCore.Signal()

    def __init__(self, presenter, station):
        super().__init__(presenter)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(196, 280)
        self.setToolTip("Drag the lift. Nudge with ↑ / ↓ or wheel. Enter commits, Esc cancels.")
        self.actual = self.target = None
        self.dragging = False
        self.station = station
        if station:
            self.scale = next(a.unit_per_count for a in station.geometry.axes if a.axis == Axis.LIFT)
            self.stops = {0: "Top"}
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

