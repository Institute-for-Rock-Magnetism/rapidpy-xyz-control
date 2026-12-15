"""Rotator readback and preview. The dial has no command or device access."""
import math

from PySide6 import QtCore, QtGui, QtWidgets

from rapidpy_common.tokens import TOKENS

from .views import marker

Qt = QtCore.Qt
Point = QtCore.QPointF
Color = QtGui.QColor


def position_to_angle(position, full_rotation):
    """VB6 frmDCMotors.ConvertPosToAngle, including complete turns."""
    return (position / -full_rotation) * 360 if position else 0.0


def turn_target(angle, full_rotation):
    """VB6 TurningMotorRotate uses ConvertAngleToPos as an absolute count."""
    return math.floor(-full_rotation * angle / 360)


def rotation_text(angle):
    turns = angle / 360
    whole, degrees = divmod(round(abs(angle), 1), 360)
    sign = "−" if turns < 0 else "+"
    unit = "turn" if whole == 1 else "turns"
    prefix = "−" if whole and turns < 0 else ""
    parts = f"{prefix}{whole:.0f} {unit} {sign} {degrees:.1f}°"
    fraction = f"{turns or 0:+.4f}".rstrip("0").rstrip(".")
    return parts, fraction + (" turn" if abs(turns) == 1 else " turns")


def radial(angle, length):
    radians = math.radians(angle)
    return Point(math.sin(radians) * length, -math.cos(radians) * length)


class TurnDial(QtWidgets.QWidget):
    selected = QtCore.Signal(float)
    cancel = QtCore.Signal()

    def __init__(self):
        super().__init__()
        self.setMinimumSize(210, 210)
        self.setAccessibleName("Turn angle dial")
        self.setToolTip("Click or drag to preview. Hold Shift for 0.1°. Esc cancels.")
        self.setFocusPolicy(Qt.ClickFocus)
        self.end_drag()
        self.dimmed = True
        self.angle = None
        self.sweep = None

    def end_drag(self):
        self.dragging = False
        self.grab_point = None
        self.setCursor(Qt.CrossCursor)

    def _target_tip(self, reach):
        # Match the last lane of the painted path, even for a multi-turn target.
        lane = min(3, max(0, math.ceil(abs(self.sweep) / 360) - 1))
        end = radial(self.angle + self.sweep, reach * (1 - lane * .24))
        if QtCore.QLineF(end, radial(self.angle, reach)).length() < 22:
            end = radial(self.angle + self.sweep, reach - 23)
        return end

    def _on_needle(self, delta):
        if self.sweep is None:
            return False
        tip = self._target_tip((min(self.width(), self.height()) / 2 - 6) * .57)
        fraction = Point.dotProduct(delta, tip) / max(1., Point.dotProduct(tip, tip))
        closest = tip * min(1., max(0., fraction))
        return fraction > 0 and QtCore.QLineF(delta, closest).length() <= 12

    def _select(self, event):
        # A press on a previously entered signed angle must not rewrap it.
        if self.grab_point == event.position():
            return
        self.grab_point = None
        delta = event.position() - QtCore.QRectF(self.rect()).center()
        if math.hypot(delta.x(), delta.y()) < 8:
            return
        angle = math.degrees(math.atan2(delta.x(), -delta.y()))
        precision = 1 if event.modifiers() & Qt.ShiftModifier else 0
        self.selected.emit(round(angle, precision) % 360)

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.cancel.emit()
        elif event.button() == Qt.LeftButton:
            delta = event.position() - QtCore.QRectF(self.rect()).center()
            if math.hypot(delta.x(), delta.y()) <= min(self.width(), self.height()) / 2:
                self.dragging = True
                self.setCursor(Qt.ClosedHandCursor)
                if self._on_needle(delta):
                    self.grab_point = event.position()
                self._select(event)

    def mouseMoveEvent(self, event):
        # Qt implicitly grabs the mouse from the accepted press until release.
        if self.dragging:
            self._select(event)

    def mouseReleaseEvent(self, event):
        if self.dragging and event.button() == Qt.LeftButton:
            self._select(event)
            self.end_drag()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.cancel.emit()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        with QtGui.QPainter(self) as p:
            p.setRenderHint(QtGui.QPainter.Antialiasing)
            p.translate(QtCore.QRectF(self.rect()).center())
            r = min(self.width(), self.height()) / 2 - 6
            if self.dimmed:
                p.setOpacity(.55)
            face = QtGui.QRadialGradient(Point(), r)
            face.setColorAt(0, Color(TOKENS.panel_opaque))
            face.setColorAt(.85, Color(TOKENS.wallpaper_stops[0]))
            face.setColorAt(1, Color(TOKENS.bg))
            p.setBrush(face)
            edge = Color(TOKENS.text_muted)
            edge.setAlpha(65)
            p.setPen(QtGui.QPen(edge, 1))
            p.drawEllipse(Point(), r, r)
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(Point(), .65*r, .65*r)
            font = self.font()
            font.setPixelSize(max(11, min(17, round(r * .095))))
            font.setBold(True)
            p.setFont(font)
            for a in range(0, 360, 10):
                major = a % 90 == 0
                length = .08 if major else .065 if a % 30 == 0 else .035
                p.setPen(QtGui.QPen(Color(TOKENS.text if major else TOKENS.text_faint),
                                    2.5 if major else 1.6 if a % 30 == 0 else 1))
                p.drawLine(radial(a, .97*r), radial(a, (.97-length)*r))
                if major:
                    label = QtCore.QRectF(-28, -12, 56, 24).translated(radial(a, .75*r))
                    p.drawText(label, Qt.AlignCenter, f"{a}°")
            ink = Color(TOKENS.text_muted if self.dimmed else TOKENS.accent)
            p.setPen(Qt.NoPen)
            p.setBrush(ink)
            p.drawPolygon([Point(-7, -r), Point(7, -r), Point(0, -.88*r)])
            if self.angle is None:
                return
            reach = r * .57
            if self.sweep:
                self._path(p, reach)
            if self.sweep is not None:
                end = self._target_tip(reach)
                p.setPen(QtGui.QPen(Color(TOKENS.status_warning.border), 5))
                p.drawLine(Point(), end)
                p.setPen(QtGui.QPen(Color(TOKENS.highlight), 3))
                p.drawLine(Point(), end)
            tip = radial(self.angle, reach)
            p.setPen(QtGui.QPen(ink, 3))
            p.drawLine(radial(self.angle, -.13*r), radial(self.angle, reach-8))
            p.setBrush(Color(TOKENS.panel_opaque))
            p.drawEllipse(Point(), 6, 6)
            marker(p, tip, 8)
            if self.sweep is not None:
                p.setPen(QtGui.QPen(Color(TOKENS.status_warning.border), 5))
                p.drawEllipse(end, 11, 11)
                p.setPen(QtGui.QPen(Color(TOKENS.highlight), 3))
                p.drawEllipse(end, 11, 11)

    def _path(self, p, reach):
        # One lane per revolution, outside in. Limit painting work even if
        # the initial encoder readback is far outside the travel envelope.
        remaining = abs(self.sweep)
        direction = 1 if self.sweep > 0 else -1
        gold = Color(TOKENS.highlight)
        gold.setAlpha(110)
        for lane in range(4):
            radius = reach - lane * reach * .24
            span = min(remaining, 360)
            p.setPen(QtGui.QPen(gold, 7, Qt.SolidLine, Qt.RoundCap))
            rect = QtCore.QRectF(-radius, -radius, 2*radius, 2*radius)
            p.drawArc(rect, round((90-self.angle)*16), round(-direction*span*16))
            if span > 12:
                p.save()
                p.rotate(self.angle + direction * span / 2)
                p.translate(0, -radius)
                p.setPen(Qt.NoPen)
                p.setBrush(Color(TOKENS.status_warning.border))
                p.drawPolygon([Point(6*direction, 0), Point(-5*direction, -5), Point(-5*direction, 5)])
                p.restore()
            remaining -= span
            if remaining <= 0:
                break


class Compass(QtWidgets.QWidget):
    preview = QtCore.Signal(float)

    def __init__(self):
        super().__init__()
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 16, 8)
        layout.setSpacing(12)
        self.dial = TurnDial()
        layout.addWidget(self.dial, 1)
        info = QtWidgets.QVBoxLayout()
        layout.addLayout(info)
        info.setSpacing(5)

        def label(text="", style=""):
            item = QtWidgets.QLabel(text)
            item.setObjectName(style)
            info.addWidget(item)
            return item

        info.addStretch()
        self.status = label(style="sectionHeader")
        self.angle = label()
        self.angle.setStyleSheet(f"QLabel {{ font-size: 34px; font-weight: 600; color: {TOKENS.accent}; }}"
                                 f"QLabel:disabled {{ color: {TOKENS.text_faint}; }}")
        self.rotation = label(style="fieldLabel")
        self.fraction = label()
        self.counts = label(style="mono")
        info.addStretch()
        self.travel = label(style="fieldLabel")
        self.travel.setStyleSheet(f"color: {TOKENS.status_warning.fg};")
        label("Target angle", "hint")
        row = QtWidgets.QHBoxLayout()
        info.addLayout(row)
        self.input = QtWidgets.QDoubleSpinBox()
        self.input.setAccessibleName("Target turn angle")
        self.input.setDecimals(1)
        self.input.setSingleStep(.1)
        self.input.setSuffix("°")
        self.button = QtWidgets.QPushButton("Preview")
        self.button.setObjectName("compactBtn")
        row.addWidget(self.input)
        row.addWidget(self.button)
        label("Drag to 1°  ·  Shift for 0.1°", "hint")
        info.addStretch()
        self.dial.selected.connect(self._selected)
        self.button.clicked.connect(lambda: self.preview.emit(self.input.value()))
        self.setStyleSheet(f"QLabel:disabled {{ color: {TOKENS.text_faint}; }}")
        self.configure(None)

    def _selected(self, angle):
        self.input.setValue(angle)
        self.preview.emit(angle)

    def configure(self, station):
        self.scale = (station.motion.turning_motor_full_rotation
                      if station and "turn" in station.axes else None)
        if self.scale:
            bounds = sorted(position_to_angle(pos, self.scale) for pos in station.limits["turn"])
            self.input.setRange(*bounds)
        else:
            self.input.setRange(0, 0)
        self.position = None
        self.referenced = False
        self.direction = ""
        self.last_change = None

    def track(self, position, target, *, connected, zeroed, moving, ready, now):
        if not self.scale:
            self.status.setText("Not configured — set in Ports")
        elif not connected:
            self.status.setText("Disconnected" + (" · last known" if self.position is not None else ""))
        else:
            if moving and zeroed and self.referenced and position is not None and position != self.position:
                delta = position_to_angle(position - self.position, self.scale)
                self.direction = "Clockwise" if delta > 0 else "Counterclockwise"
                self.last_change = now
            self.position = position
            self.referenced = zeroed and position is not None
            if not moving or self.last_change is None or now - self.last_change > .75:
                self.direction = ""
            self.status.setText("Not zeroed" if not self.referenced else self.direction or "Actual angle")

        available = connected and self.referenced and bool(self.scale)
        self.dial.dimmed = not available
        for item in (self.angle, self.rotation, self.fraction, self.counts):
            item.setEnabled(connected)
        for control in (self.input, self.button, self.dial):
            control.setEnabled(available and ready)
        if self.dial.dragging and not self.dial.isEnabled():
            self.dial.end_drag()
        self.counts.setText(f"{self.position} counts" if self.position is not None else "— counts")
        self.dial.angle = self.dial.sweep = None
        if self.referenced:
            angle = position_to_angle(self.position, self.scale)
            self.dial.angle = angle % 360
            self.angle.setText(f"{angle:.1f}°")
            rotation, fraction = rotation_text(angle)
            self.rotation.setText(rotation)
            self.fraction.setText(fraction)
        else:
            self.angle.setText("—")
            self.rotation.clear()
            self.fraction.clear()
        if available and target is not None:
            self.dial.sweep = position_to_angle(target - self.position, self.scale)
            sense = "CW" if self.dial.sweep > 0 else "CCW" if self.dial.sweep < 0 else ""
            self.travel.setText(f"Travel   {abs(self.dial.sweep):.1f}° {sense}")
        else:
            self.travel.clear()
        self.dial.update()
