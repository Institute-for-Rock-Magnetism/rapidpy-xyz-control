"""XYZ's local snapshot. Legacy files are inputs only on first launch."""
from dataclasses import asdict, dataclass
import configparser
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from rapidpy_common.config import serial_port_key
from rapidpy_common.hardware import sample_dropoff_position

from .speed import speed_scales

try:
    from changer_xy_control import profile
except ImportError:  # source tree
    from changer_xy_control.changer_xy_control import profile

XYZ_PATH = Path.home() / ".rapidpy_xyz_control.json"
XY_PATH = Path.home() / ".rapidpy_changer_xy_control.json"
UPDOWN_PATH = Path.home() / ".rapidpy_updown_settings.json"


@dataclass(frozen=True)
class Settings:
    ports: dict[str, str]
    addresses: dict[str, int]
    settings_path: str
    calibrations: dict[str, list[int]]
    xy_home: list[int]
    controller: dict
    lift_counts_per_cm: int
    top_raw: int
    zero_raw: int
    pickup_raw: int
    dropoff_raw: int
    target_raw: int
    susceptibility_meter_raw: int
    min_raw_count: int
    max_raw_count: int
    z_velocity_raw: int
    jog_step_raw: int
    sample_height_cm: float
    af_raw: int
    irm_raw: int
    xy_velocity_raw: int
    turn_velocity_raw: int
    speed_limits: dict[str, list[float]]
    scoil_raw: int = 0

    def velocity(self, group):
        return getattr(self, f"{group}_velocity_raw")

    def __post_init__(self):
        names = {"x", "y", "z", "turn"}
        if (not isinstance(self.ports, dict) or self.ports.keys() != names
                or not isinstance(self.addresses, dict) or self.addresses.keys() != names
                or any(not isinstance(p, str) for p in self.ports.values())
                or any(type(a) is not int for a in self.addresses.values())):
            raise ValueError("Check the four XYZ port and address entries.")

    def save(self):
        with NamedTemporaryFile("w", dir=XYZ_PATH.parent, delete=False, encoding="utf-8") as stream:
            temp = Path(stream.name)
        try:
            temp.write_text(json.dumps(asdict(self), indent=2, allow_nan=False) + "\n", encoding="utf-8")
            os.replace(temp, XYZ_PATH)
        finally:
            temp.unlink(missing_ok=True)

DEFAULT_Z_CM_PER_S = 5.0  # lift speed until the operator saves another


def _motor_sections(path):
    """Never hand unrelated sections (or their contents in parse errors) to ConfigParser."""
    config = profile._new_settings_config()
    if not path.is_file():
        return config
    allowed = {"SteppingMotor", "MotorPrograms", "SampleChanger", "XYTable"}
    section = ""
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            line = line.strip()
            if line.startswith("["):
                section = line[1:].partition("]")[0].strip()
            elif section in allowed and "=" in line:
                key, value = map(str.strip, line.split("=", 1))
                if re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", value):
                    if not config.has_section(section):
                        config.add_section(section)
                    config[section][key] = value
    return config


def _read(path):
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"Check the settings object in {path.name}.")
    return raw


def _snapshot(**data):
    # Older XYZ snapshots already contain the original station defaults and Z command.
    motion = data["controller"]
    data.setdefault("xy_velocity_raw", motion["changer_speed"])
    data.setdefault("turn_velocity_raw", motion["turner_speed"])
    scales = speed_scales(motion, data["calibrations"], data["lift_counts_per_cm"])
    if "speed_limits" not in data:
        data["speed_limits"] = {key: scale.default_limits() for key, scale in scales.items()}
    return Settings(**data)


def load_settings():
    if XYZ_PATH.exists():
        return _snapshot(**_read(XYZ_PATH)), []

    # Use only explicitly saved fields. Both old GUI loaders supply hardware
    # defaults for missing keys (including ports and positive-down travel).
    xy = _read(XY_PATH) if XY_PATH.exists() else {}
    z = _read(UPDOWN_PATH) if UPDOWN_PATH.exists() else {}
    source = xy.get("settings_path") or z.get("settings_path") or ""
    path = Path(source).expanduser()
    ini = _motor_sections(path)
    motor = ini["SteppingMotor"] if "SteppingMotor" in ini else {}
    programs = ini["MotorPrograms"] if "MotorPrograms" in ini else {}
    integer = profile._parse_ini_int
    try:
        if "SampleChanger" in ini:
            # Only the 100-cup deck is supported, even with a legacy auxiliary slot.
            ini["SampleChanger"].update(SlotMin="1", SlotMax="100")
        parsed = profile._settings_profile_from_config(path, ini)
    except (ValueError, OverflowError, configparser.Error):
        raise ValueError("Check motor and tray numbers in the changer INI.") from None
    motion = parsed.motion_defaults
    cups = {str(c.hole): [c.x, c.y] for c in parsed.calibrations}
    entries = (profile.HoleCalibration(**item) for item in xy.get("calibrations", []) if isinstance(item, dict))
    saved = {str(c.hole): [c.x, c.y] for c in entries
             if c.x is not None and c.y is not None and 1 <= c.hole <= 100}
    cups.update(saved)
    ports = dict(x=xy.get("x_port"), y=xy.get("y_port"), z=xy.get("updown_port"),
                 turn=xy.get("turn_port") or z.get("turn_port"))
    ports = {name: serial_port_key(port) for name, port in ports.items()}
    addresses = dict(x=parsed.x_axis.address, y=parsed.y_axis.address, z=parsed.updown_axis.address,
                     turn=integer(programs.get("MotorIDTurning"), 16))
    bottom = integer(motor.get("SampleBottom"), z.get("pickup_raw", 0))
    nominal = round(z.get("sample_height_cm", 2.54) * abs(parsed.updown_motor_1cm))
    height = integer(motor.get("SampleTop"), bottom + nominal) - bottom
    if "SampleTop" not in motor and height > 0:
        motion.sample_height = height
    measurement = integer(motor.get("MeasPos"), z.get("target_raw", 0))
    controller = asdict(motion)
    lift = speed_scales(controller, cups, parsed.updown_motor_1cm)["z"]
    default_z = min(lift.cap, lift.to_raw(DEFAULT_Z_CM_PER_S)) if lift.counts_per_unit else motion.lift_speed_slow
    settings = _snapshot(
        ports=ports, addresses=addresses, settings_path=source, calibrations=cups,
        xy_home=[parsed.xy_home_x, parsed.xy_home_y], controller=controller,
        lift_counts_per_cm=abs(parsed.updown_motor_1cm),
        top_raw=0, zero_raw=integer(motor.get("ZeroPos"), 0),
        pickup_raw=z.get("pickup_raw", bottom),
        dropoff_raw=z.get("dropoff_raw", sample_dropoff_position(bottom, height, use_xy_table=True)),
        target_raw=z.get("target_raw", measurement),
        susceptibility_meter_raw=z.get("susceptibility_meter_raw", integer(motor.get("SCoilPos"), 0)),
        min_raw_count=z.get("min_raw_count", integer(motor.get("MinUpDownPos"), measurement)),
        max_raw_count=z.get("max_raw_count", 0),
        z_velocity_raw=z.get("z_velocity_raw", default_z),
        jog_step_raw=z.get("jog_step_raw", 10), sample_height_cm=z.get("sample_height_cm", 2.54),
        af_raw=integer(motor.get("AFPos"), 0), irm_raw=integer(motor.get("IRMPos"), 0),
        scoil_raw=integer(motor.get("SCoilPos"), 0),
    )
    notes = [
        f"First launch · Changer XY: {len(saved)} saved cups, {len(cups)-len(saved)} from INI. "
        + "  ".join(f"{k.upper()} {v or 'Disabled'}" for k, v in ports.items()),
        ("Motor addresses, motion and XY home from changer INI." if ini.sections()
         else "Changer INI unavailable. Check default addresses, homing travel and speeds before use."),
        ("Up/Down" if z else "INI/default") + f" · Z {settings.min_raw_count}…{settings.max_raw_count}, "
        f"pickup {settings.pickup_raw}, dropoff {settings.dropoff_raw}, target {settings.target_raw}, "
        f"susceptibility {settings.susceptibility_meter_raw}, velocity {settings.z_velocity_raw}, "
        f"jog {settings.jog_step_raw}.",
    ]
    if xy.get("updown_disabled") and ports["z"]:
        notes.append("Changer XY had Z disabled. Verify the imported lift port before connecting.")
    settings.save()
    return settings, notes
