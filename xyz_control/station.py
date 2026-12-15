"""Validated XYZ motion settings and a separate display-only RAPID projection."""
from dataclasses import dataclass, replace
import re

from rapidpy_common.config import AppConfig, serial_port_key
from rapidpy_common.motor_config import build_motor_controller_config
from rapidpy_common.queue_station import QueueStationGeometry
from rapidpy_common.twin import geometry_from_config
from rapidpy_common.twin.geometry import positive
from rapidpy_common.twin.model import Axis, StationKind, TwinGeometry
from rapidpy_common.hardware import MotorAxisConfig, MotorControllerConfig
from rapidpy_common.sample_tray import TRAY_CENTER_DROP_HOLE

from .settings import Settings
from .speed import SpeedScale, speed_scales

AXES = {
    "x": ("changer_x", "ChangerX", 1, Axis.X),
    "y": ("changer_y", "ChangerY", 4, Axis.Y),
    "z": ("updown", "UpDown", 3, Axis.LIFT),
    "turn": ("turning", "Turning", 2, Axis.TURN),
}


def count(value):
    return type(value) is int and -(2**31) <= value < 2**31


def bindings(ports, addresses):
    axes = {}
    for name, (_, label, number, _) in AXES.items():
        port, address = ports[name], addresses[name]
        if (not isinstance(port, str) or port and not re.fullmatch(r"COM[1-9][0-9]*", port)
                or not count(address) or not 1 <= address <= 254):
            raise ValueError(f"Check the port and controller address for {label}.")
        if port:
            axes[name] = MotorAxisConfig(label, number, address, port)
    if len({(a.port, a.address) for a in axes.values()}) != len(axes):
        raise ValueError("Duplicate motor port and address. Choose distinct bindings in Ports.")
    return axes


def rapid_map(config):
    station = config.motor_station
    if station.baud != 57600 or station.use_xy_table is False:
        return None
    try:
        ports = {k: serial_port_key(station.ports[a[0]]) for k, a in AXES.items()}
        addresses = {k: station.addresses[a[0]] for k, a in AXES.items()}
        if len(bindings(ports, addresses)) == len(AXES):
            return ports, addresses
    except (KeyError, TypeError, ValueError):
        return None


def conflicts(config, ports, addresses):
    # COM Port Mapper's offline tray editor saves to this same profile.
    try:
        devices = config.instrument_serial_ports()
    except (AttributeError, TypeError):
        devices = {}
    messages = []
    seen = {}
    for name, port in ports.items():
        if not port:
            continue
        key = port, addresses[name]
        if key in seen:
            messages.append(f"{seen[key]} and {name.upper()} share {port} @{key[1]}.")
        seen[key] = name.upper()
        own = {f"motor axis {AXES[name][0]}"}
        if name == "x":
            own.add("sample changer")
        for role, saved in devices.items():
            if role not in own and serial_port_key(saved) == port:
                messages.append(f"{port} for {name.upper()} is assigned to {role} in RAPID / COM Port Mapper.")
    return " ".join(messages)


def _projection(settings, rapid):
    """Only local settings feed controller calibration and admission checks."""
    cfg = AppConfig()
    s = cfg.motor_station
    s.calibration_source = "XYZ"
    s.use_xy_table = True
    s.xy_positions, s.xy_home = settings.calibrations, settings.xy_home
    s.hole_slot = TRAY_CENTER_DROP_HOLE
    s.lift_min_counts = settings.min_raw_count
    s.controller = settings.controller
    if any(type(v) not in (int, float) for v in s.controller.values()):
        raise ValueError("Invalid motor calibration values.")
    cfg.motion.meas_pos = settings.target_raw
    cfg.motion.sample_bottom = settings.pickup_raw
    cfg.motion.sample_top = settings.pickup_raw + s.controller["sample_height"]
    motion = build_motor_controller_config(cfg)
    if s.xy_positions:
        table = QueueStationGeometry.from_config(cfg, use_xy_table=True)
    else:
        table = QueueStationGeometry("XYZ", True, 1, 100, s.hole_slot, motion.one_step, (), tuple(s.xy_home))
    for slot, x, y in table.xy_positions:
        if table.slot_from_xy_counts(x, y) != slot:
            raise ValueError("Ambiguous tray calibration.")

    # RAPID can supply individual cutaway landmarks even without a motor map.
    sources = []
    scale = positive(rapid.motor_station.lift_counts_per_cm)
    if scale:
        s.lift_counts_per_cm = scale
        sources.append("scale RAPID")
    else:
        s.lift_counts_per_cm = settings.lift_counts_per_cm
        sources.append("scale XYZ/INI" if s.lift_counts_per_cm else "scale unavailable")

    def landmark(label, saved, ini, fallback):
        for value, source in ((saved, "RAPID"), (ini, "INI"), (fallback, "XYZ/Up-Down")):
            if count(value) and settings.min_raw_count <= value < 0:
                sources.append(f"{label} {source}")
                return value
        sources.append(f"{label} unavailable")
        return 0

    cfg.twin_display = rapid.twin_display
    cfg.motion.meas_pos = landmark("measurement", rapid.motion.meas_pos, s.controller["meas_pos"],
                                   settings.target_raw)
    cfg.motion.zero_pos = landmark("zero", rapid.motion.zero_pos, settings.zero_raw, 0)
    cfg.motion.sample_bottom = landmark("pickup", rapid.motion.sample_bottom,
                                        s.controller["sample_bottom"], settings.pickup_raw)
    top = rapid.motion.sample_top
    cfg.motion.sample_top = top if count(top) and cfg.motion.sample_bottom < top < 0 else (
        cfg.motion.sample_bottom + motion.sample_height)
    for label, local, original, ini, fallback in (
        ("AF", cfg.af_demag, rapid.af_demag, settings.af_raw, 0),
        ("IRM", cfg.pulse_irm, rapid.pulse_irm, settings.irm_raw, 0),
        ("susceptibility", cfg.susceptibility, rapid.susceptibility, settings.scoil_raw,
         settings.susceptibility_meter_raw),
    ):
        local.coil_position = landmark(label, original.coil_position, ini, fallback)
        if label == "IRM":
            local.axial_enabled = bool(local.coil_position)
        else:
            local.enabled = bool(local.coil_position)
    geometry = replace(geometry_from_config(cfg, revision=1), lift_sample_height_cm=None)
    # Without a calibrated sample band, the twin's computed midpoint would
    # use placeholder dimensions. Show the saved rod dropoff count instead.
    if (cfg.motion.sample_top >= 0 or not cfg.motion.sample_bottom) and (
            settings.min_raw_count <= settings.dropoff_raw < 0):
        raw = settings.dropoff_raw
        cm = raw / s.lift_counts_per_cm if s.lift_counts_per_cm else None
        geometry = replace(geometry, stations=tuple(
            replace(st, center_raw=raw, center_z_cm=cm, source="XYZ/Up-Down")
            if st.kind == StationKind.LOAD else st for st in geometry.stations))
        sources.append("load XYZ/Up-Down")
    return motion, table, geometry, "Cutaway · " + ", ".join(sources)


ALIGN_STEPS = .1


@dataclass(frozen=True)
class Station:
    axes: dict[str, MotorAxisConfig]
    motion: MotorControllerConfig
    table: QueueStationGeometry
    geometry: TwinGeometry
    limits: dict[str, tuple[int, int]]
    speeds: dict[str, SpeedScale]
    settings: Settings
    sources: str

    @classmethod
    def from_config(cls, settings, rapid):
        axes = bindings(settings.ports, settings.addresses)
        if not all(count(v) for v in (settings.top_raw, settings.zero_raw, settings.target_raw,
                                      settings.pickup_raw, settings.dropoff_raw, settings.susceptibility_meter_raw,
                                      settings.min_raw_count, settings.max_raw_count, settings.z_velocity_raw,
                                      settings.jog_step_raw, settings.lift_counts_per_cm)):
            raise ValueError("Check signed lift counts.")
        motion, table, geometry, sources = _projection(settings, rapid)
        if {"x", "y"} & axes.keys() and (len(table.xy_positions) != 100
                                         or (table.slot_min, table.slot_max) != (1, 100)):
            raise ValueError("Check the 100 cup calibrations in XYZ settings.")
        if "z" in axes and (settings.max_raw_count != settings.top_raw or settings.top_raw != 0
                            or not settings.min_raw_count <= motion.meas_pos < 0 or motion.sample_bottom >= 0
                            or not count(-2 * motion.meas_pos)
                            or settings.z_velocity_raw <= 0 or settings.jog_step_raw <= 0):
            raise ValueError("Check XYZ lift limits, measurement, pickup and velocity.")
        rotation = abs(motion.turning_motor_full_rotation)
        if (not motion.xy_neg_homing_distance < 0 < motion.xy_pos_homing_distance
                or not all(count(v) for v in (rotation, motion.changer_speed, motion.turner_speed,
                                              motion.lift_speed_normal, motion.lift_speed_slow,
                                              motion.lift_acceleration, motion.xy_neg_homing_distance,
                                              motion.xy_pos_homing_distance))):
            raise ValueError("Check motor travel, speeds and acceleration.")
        limits = {"z": (settings.min_raw_count, settings.max_raw_count), "turn": (-rotation, rotation)}
        for index, name in enumerate(("x", "y")):
            values = [pair[index + 1] for pair in table.xy_positions] + [table.xy_home[index]]
            limits[name] = min(values), max(values)
        speeds = speed_scales(settings.controller, settings.calibrations, settings.lift_counts_per_cm)
        if (not isinstance(settings.speed_limits, dict) or settings.speed_limits.keys() != speeds.keys()
                or not all(count(s.cap) and s.cap > 0 and count(settings.velocity(k)) for k, s in speeds.items())):
            raise ValueError("Check XYZ speed limits and raw velocities.")
        return cls(axes, motion, table, geometry, limits, speeds, settings, sources)

    def align_reach(self):
        """Counts within which X and Y count as at a cup or LOAD: 10% of OneStep
        (about 100 counts, 1.3 mm). Short XY moves settle about 40 counts off,
        and VB6 accepted that: its XY slop check compares unset variables and
        never fires, and ConvertPosToHoleXY matches within 1000 counts."""
        return abs(self.motion.one_step) * ALIGN_STEPS

    def near(self, positions, target):
        try:
            return all(count(positions[k]) and abs(positions[k] - target[k]) <= self.align_reach()
                       for k in ("x", "y"))
        except (KeyError, TypeError):
            return False

    def observed_slot(self, positions):
        matches = [slot for slot, x, y in self.table.xy_positions if self.near(positions, {"x": x, "y": y})]
        return matches[0] if len(matches) == 1 else None

    def target(self, slot):
        x, y = self.table.xy_target(slot)
        return {"x": x, "y": y}

