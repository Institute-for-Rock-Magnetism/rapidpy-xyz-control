"""Validated, read-only projection of RAPID's native XY station."""
from dataclasses import dataclass, replace
import re

from rapid_main.config import AppConfig
from rapid_main.hardware_contracts import _build_motor_controller_config
from rapid_main.queue_station import QueueStationGeometry
from rapid_main.twin import geometry_from_config
from rapid_main.twin.model import Axis, TwinGeometry
from rapidpy_common.hardware import MotorAxisConfig, MotorControllerConfig

AXES = {
    "x": ("changer_x", "ChangerX", 1, Axis.X),
    "y": ("changer_y", "ChangerY", 4, Axis.Y),
    "z": ("updown", "UpDown", 3, Axis.LIFT),
    "turn": ("turning", "Turning", 2, Axis.TURN),
}


def count(value):
    return type(value) is int and -(2**31) <= value < 2**31


@dataclass(frozen=True)
class Station:
    axes: dict[str, MotorAxisConfig]
    motion: MotorControllerConfig
    table: QueueStationGeometry
    geometry: TwinGeometry
    limits: dict[str, tuple[int, int]]

    @classmethod
    def load(cls, path=None):
        return cls.from_config(AppConfig.load(path))

    @classmethod
    def from_config(cls, config):
        station = config.motor_station
        if config.general.nocomm is not False:
            raise ValueError("RAPID is in No-Comm mode.")
        if station.baud != 57600 or not station.ports or not station.addresses:
            raise ValueError("A complete 57600 baud motor map is required.")
        axes = {}
        for name, (key, label, number, _) in AXES.items():
            port = station.ports.get(key)
            address = station.addresses.get(key)
            if (not isinstance(port, str) or not re.fullmatch(r"COM[1-9][0-9]*", port)
                    or type(address) is not int or not 1 <= address <= 254):
                raise ValueError(f"Check the port and controller address for {label}.")
            axes[name] = MotorAxisConfig(label, number, address, port)
        if len({(a.port, a.address) for a in axes.values()}) != len(axes):
            raise ValueError("Duplicate motor port and address.")
        if any(type(value) not in (int, float) for value in station.controller.values()):
            raise ValueError("Invalid motor calibration values.")
        motion = _build_motor_controller_config(config)
        table = QueueStationGeometry.from_config(config, use_xy_table=True)
        table.xy_target(table.hole_slot)
        for slot, x, y in table.xy_positions:
            if table.slot_from_xy_counts(x, y) != slot:
                raise ValueError("Ambiguous tray calibration.")
        if (not count(station.lift_min_counts) or station.lift_min_counts >= 0
                or not count(config.motion.meas_pos) or not count(config.motion.sample_bottom)
                or not station.lift_min_counts <= motion.meas_pos < 0 or motion.sample_bottom >= 0
                or not count(-2 * motion.meas_pos)
                or not motion.xy_neg_homing_distance < 0 < motion.xy_pos_homing_distance):
            raise ValueError("Check lift limits, measurement position, sample bottom and homing travel.")
        floor = station.lift_floor_counts
        if floor is not None and (not count(floor) or floor >= 0):
            raise ValueError("Invalid lift floor.")
        # No specimen is assumed in this manual tool. Show the encoder at the rod tip.
        geometry = replace(geometry_from_config(config, revision=1), lift_sample_height_cm=None)
        lift = next(a for a in geometry.axes if a.axis == Axis.LIFT)
        if lift.unit_per_count is None or lift.limits_raw is None:
            raise ValueError("Missing lift scale or travel limits.")
        rotation = abs(motion.turning_motor_full_rotation)
        if not all(count(v) for v in (rotation, motion.changer_speed, motion.turner_speed,
                                      motion.lift_speed_normal, motion.lift_speed_slow,
                                      motion.lift_acceleration, motion.xy_neg_homing_distance,
                                      motion.xy_pos_homing_distance)):
            raise ValueError("Motor travel, speed or acceleration exceeds signed controller counts.")
        # FloorPos is the first obstruction, so exclude the floor count itself.
        depth = max(station.lift_min_counts, floor + 1) if floor is not None else station.lift_min_counts
        if not depth <= motion.meas_pos < 0:
            raise ValueError("The measurement position is outside usable lift travel.")
        limits = {"z": (depth, 0), "turn": (-rotation, rotation)}
        for index, name in enumerate(("x", "y")):
            values = [pair[index + 1] for pair in table.xy_positions] + [table.xy_home[index]]
            limits[name] = min(values), max(values)
        return cls(axes, motion, table, geometry, limits)

    def observed_slot(self, positions):
        try:
            return self.table.slot_from_xy_counts(positions["x"], positions["y"])
        except (ValueError, KeyError):
            return None

    def target(self, slot):
        x, y = self.table.xy_target(slot)
        return {"x": x, "y": y}

