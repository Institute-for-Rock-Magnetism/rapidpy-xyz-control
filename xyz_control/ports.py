"""Disconnected-only, enumeration-only motor binding editor."""
from PySide6 import QtWidgets
from serial.tools import list_ports

from rapidpy_common.config import AppConfig, serial_port_key
from rapidpy_common.tokens import TOKENS
from rapidpy_common.widgets import ContentComboBox, GlassBanner

from .station import AXES, conflicts, rapid_map


class PortsDialog(QtWidgets.QDialog):
    def __init__(self, controller, parent):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("XYZ Control · Ports")
        self.setStyleSheet(f"QDialog {{ background: {TOKENS.panel_opaque}; }}")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(QtWidgets.QLabel("Check physical labels before connecting. Refresh only lists ports."))
        form = QtWidgets.QGridLayout()
        layout.addLayout(form)
        self.combos, self.addresses = {}, {}
        for col, title in enumerate(("Axis", "COM port", "Address")):
            form.addWidget(QtWidgets.QLabel(title), 0, col)
        form.setColumnStretch(1, 1)
        for row, name in enumerate(AXES, 1):
            label = name.upper()
            combo = self.combos[name] = ContentComboBox()
            combo.setAccessibleName(f"{label} COM port")
            address = self.addresses[name] = QtWidgets.QSpinBox()
            address.setRange(1, 254)
            address.setAccessibleName(f"{label} controller address")
            form.addWidget(QtWidgets.QLabel(label), row, 0)
            form.addWidget(combo, row, 1)
            form.addWidget(address, row, 2)
            combo.currentIndexChanged.connect(self.check)
            address.valueChanged.connect(self.check)
        self.warning = GlassBanner("warning")
        layout.addWidget(self.warning)
        self.use_rapid = QtWidgets.QPushButton("Use RAPID's motor map")
        self.use_rapid.clicked.connect(lambda: self.populate(*self.mapping))
        layout.addWidget(self.use_rapid)
        buttons = QtWidgets.QHBoxLayout()
        layout.addLayout(buttons)
        self.refresh_button = QtWidgets.QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        buttons.addWidget(self.refresh_button)
        buttons.addStretch()
        self.revert_button = QtWidgets.QPushButton("Revert")
        self.revert_button.clicked.connect(self.revert)
        buttons.addWidget(self.revert_button)
        self.save_button = QtWidgets.QPushButton("Save")
        self.save_button.setObjectName("accent")
        self.save_button.clicked.connect(self.save)
        buttons.addWidget(self.save_button)
        self.resize(520, self.sizeHint().height())
        self.refresh()

    def values(self):
        return ({k: box.currentData() or "" for k, box in self.combos.items()},
                {k: field.value() for k, field in self.addresses.items()})

    def refresh(self):
        c = self.controller
        c.rapid = AppConfig.load(c.profile_path)
        self.mapping = rapid_map(c.rapid)
        self.use_rapid.setVisible(bool(self.mapping))
        initial = not self.combos["x"].count()
        try:
            self.devices = {serial_port_key(p.device): p.description for p in list_ports.comports()}
            self.error = ""
        except OSError:
            self.devices = {}
            self.error = "Port list unavailable. Check Device Manager and refresh."
        if initial:
            self.revert()
        else:
            self.populate(*self.values())

    def revert(self):
        s = self.controller.settings
        self.populate(s.ports, s.addresses)

    def populate(self, ports, addresses):
        devices = self.devices.copy()
        for port in ports.values():
            if port:
                devices.setdefault(port, "not listed")
        for name, combo in self.combos.items():
            combo.clear()
            combo.addItem("Disabled", "")
            for port, description in devices.items():
                combo.addItem(f"{port} · {description}", port)
            combo.setCurrentIndex(combo.findData(ports[name]))
            self.addresses[name].setValue(addresses[name])
        self.check()

    def check(self):
        ports, addresses = self.values()
        message = conflicts(self.controller.rapid, ports, addresses)
        enabled = [(port, addresses[name]) for name, port in ports.items() if port]
        self.save_button.setEnabled(len(enabled) == len(set(enabled)))
        self.warn(" ".join(filter(None, (self.error, message))))

    def warn(self, message):
        self.warning.set_text(message)
        self.warning.setVisible(bool(message))

    def save(self):
        try:
            self.controller.save_ports(*self.values())
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError) as exc:
            self.warn(str(exc))
            return
        self.accept()
