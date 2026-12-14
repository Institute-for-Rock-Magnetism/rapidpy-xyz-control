"""Manual speed editors. The raw integer remains authoritative across display rounding."""
from PySide6 import QtCore, QtWidgets

from rapidpy_common.tokens import TOKENS
from rapidpy_common.widgets import GlassBanner


class CalibratedSpeed(QtWidgets.QDoubleSpinBox):
    def textFromValue(self, value):
        whole, separator, fraction = super().textFromValue(value).partition(self.locale().decimalPoint())
        return whole + separator + fraction.rstrip("0").ljust(2, "0")


class SpeedRow(QtWidgets.QWidget):
    changed = QtCore.Signal(int)

    def __init__(self, group):
        super().__init__()
        self.group = group
        self.scale = None
        self.physical = CalibratedSpeed()
        self.physical.setDecimals(6)
        self.physical.setSingleStep(1 if group == "turn" else .1)
        self.raw = QtWidgets.QSpinBox()
        self.raw.setGroupSeparatorShown(True)
        self.raw.setSuffix(" raw counts/s")
        self.allowed = QtWidgets.QLabel()
        layout = QtWidgets.QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setVerticalSpacing(1)
        layout.addWidget(QtWidgets.QLabel("Speed"), 0, 0)
        for col, (field, units) in enumerate(((self.physical, "calibrated"), (self.raw, "raw counts/s")), 1):
            field.setAccessibleName(f"{group.upper()} speed in {units}")
            field.setKeyboardTracking(False)
            field.lineEdit().textEdited.connect(lambda _, f=field: self._preview(f))
            field.editingFinished.connect(self._restore_preview)
            layout.addWidget(field, 0, col)
        layout.addWidget(self.allowed, 1, 0, 1, 3)
        self.physical.valueChanged.connect(lambda value: self.changed.emit(self._raw_value(value)))
        self.raw.valueChanged.connect(self.changed)

    def _raw_value(self, value):
        # A rounded physical endpoint can fall just outside the integer interval.
        return min(self.raw.maximum(), max(self.first, self.scale.to_raw(value)))

    def _restore_preview(self):
        # Qt may revert incomplete input without emitting valueChanged.
        if self.scale:
            self.configure(self.controller)

    def _preview(self, field):
        if not field.hasAcceptableInput():
            return
        value = field.valueFromText(field.text())
        if field is self.raw:
            with QtCore.QSignalBlocker(self.physical):
                self.physical.setValue(self.scale.physical(value))
        else:
            with QtCore.QSignalBlocker(self.raw):
                self.raw.setValue(self._raw_value(value))

    def configure(self, controller):
        if not controller.station:
            return
        self.controller = controller
        self.scale = scale = controller.station.speeds[self.group]
        raw = controller.settings.velocity(self.group)
        limits = controller.settings.speed_limits[self.group]
        try:
            self.first, last = scale.raw_bounds(limits)
        except ValueError as exc:
            self.scale = None
            self.allowed.setText(str(exc))
            self.allowed.setWordWrap(True)
            self.physical.hide()
            self.raw.hide()
            return
        self.physical.show()
        self.raw.show()
        valid = self.first <= raw <= last
        with QtCore.QSignalBlocker(self.physical), QtCore.QSignalBlocker(self.raw):
            self.physical.setSuffix(" " + scale.unit)
            self.physical.setSpecialValueText("" if valid else "Choose speed")
            self.raw.setSpecialValueText("" if valid else f"{raw} (blocked)")
            self.physical.setRange(limits[0] if valid else limits[0] - 1e-6, limits[1])
            self.raw.setRange(self.first if valid else self.first - 1, last)
            self.physical.setValue(scale.physical(raw) if valid else self.physical.minimum())
            self.raw.setValue(raw if valid else self.first - 1)
        text = f"Allowed {limits[0]:.7g}–{limits[1]:.7g} {scale.unit}"
        if not valid:
            text += "  ·  Saved speed outside limits"
        elif self.group == "turn":
            text += f"  ·  {scale.rev_per_second(raw):.5g} rev/s"
        elif scale.reference_only:
            text += "  ·  Reference only, no pitch"
        else:
            text += f"  ·  {self.first:,}–{last:,} raw"
        self.allowed.setText(text)
        self.allowed.setToolTip(f"{self.first:,}–{last:,} raw counts/s")


class SpeedLimitsDialog(QtWidgets.QDialog):
    def __init__(self, controller, parent):
        super().__init__(parent)
        self.setWindowTitle("XYZ Control · Speed limits")
        self.setStyleSheet(f"QDialog {{ background: {TOKENS.panel_opaque}; }}")
        self.controller = controller
        grid = QtWidgets.QGridLayout(self)
        grid.setContentsMargins(16, 16, 16, 16)
        grid.setSpacing(10)
        self.fields = {}
        for col, label in enumerate(("Speed limits", "Minimum", "Maximum", "Hard maximum")):
            grid.addWidget(QtWidgets.QLabel(label), 0, col)
        for row, (key, scale) in enumerate(controller.station.speeds.items(), 1):
            grid.addWidget(QtWidgets.QLabel(f"{key.upper()} · {scale.unit}"), row, 0)
            if not scale.counts_per_unit:
                grid.addWidget(QtWidgets.QLabel("Missing calibration"), row, 1, 1, 3)
                continue
            pair = controller.settings.speed_limits[key]
            if not isinstance(pair, list) or len(pair) != 2:
                pair = ["", ""]
            self.fields[key] = fields = []
            for col, value in enumerate(pair, 1):
                # Keep the exact cap on round trip. Never silently clamp a bad edit.
                field = QtWidgets.QLineEdit(str(value))
                field.setAccessibleName(f"{key.upper()} " + ("minimum" if col == 1 else "maximum"))
                grid.addWidget(field, row, col)
                fields.append(field)
            grid.addWidget(QtWidgets.QLabel(str(scale.physical(scale.cap))), row, 3)
        grid.addWidget(QtWidgets.QLabel("A saved speed outside these limits blocks moves until edited."), 4, 0, 1, 4)
        self.warning = GlassBanner("warning")
        self.warning.hide()
        grid.addWidget(self.warning, 5, 0, 1, 4)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        grid.addWidget(buttons, 6, 0, 1, 4)

    def save(self):
        self.limits = {}
        try:
            for key, fields in self.fields.items():
                try:
                    pair = [float(f.text()) for f in fields]
                except ValueError:
                    raise ValueError(f"Enter two numbers for {key.upper()} speed limits.") from None
                self.controller.station.speeds[key].raw_bounds(pair)
                self.limits[key] = pair
        except ValueError as exc:
            self.warning.set_text(str(exc))
            self.warning.show()
            return
        self.accept()
