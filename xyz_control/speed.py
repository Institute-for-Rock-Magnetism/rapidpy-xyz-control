"""Manual speed calibration. Raw drive velocity is distinct from encoder counts/s."""
from dataclasses import dataclass
from statistics import mean

from rapidpy_common.sample_tray import TRAY_CUP_PITCH_IN, TRAY_GRID_ROWS, TRAY_ROW_STEP

HIGH_SPEED_CONFIRM_CM_PER_SEC = 10.0
XY_UI_SPEED_REFERENCE_CM_PER_SEC = 10.0
DEFAULT_LIMITS = {"xy": (.1, 10.), "z": (.05, 10.), "turn": (1., 360.)}


def velocity_raw_scale(controller):
    rotation = abs(controller["turning_motor_full_rotation"])
    one_rps = abs(controller["turning_motor_1rps"])
    return one_rps / rotation if rotation and one_rps else 2000.


def xy_counts_per_cm(calibrations):
    """Average the two pitch estimates, ignoring tiny deltas and column wraps."""
    if len(calibrations) < 4:
        return None
    cups = {int(k): pair for k, pair in calibrations.items()}
    dx, dy = [], []
    for hole, (x, y) in cups.items():
        if hole + TRAY_GRID_ROWS in cups:
            dx.append(abs(cups[hole + TRAY_GRID_ROWS][0] - x))
        if hole % TRAY_GRID_ROWS and hole + 1 in cups:
            dy.append(abs(cups[hole + 1][1] - y))
    estimates = []
    for deltas, step in ((dx, TRAY_ROW_STEP), (dy, 1.)):
        pitches = [d for d in deltas if d >= 100]
        if pitches:
            estimates.append(mean(pitches) / (TRAY_CUP_PITCH_IN * step * 2.54))
    return mean(estimates) if estimates else None


@dataclass(frozen=True)
class SpeedScale:
    group: str
    raw_scale: float
    counts_per_unit: float
    cap: int
    reference_only: bool = False

    @property
    def unit(self):
        return "deg/s" if self.group == "turn" else "cm/s"

    def position_counts_per_second(self, raw):
        return raw / self.raw_scale

    def physical(self, raw):
        if not self.counts_per_unit:
            raise ValueError("Z speed unavailable. Check UpDownMotor1cm in XYZ settings.")
        # Divide once so physical endpoints such as 96,100 / 1,922,000 = 0.05
        # don't drift below the minimum after two floating-point divisions.
        return raw / (self.raw_scale * self.counts_per_unit)

    def rev_per_second(self, raw):
        return self.physical(raw) / 360.

    def to_raw(self, speed):
        return max(1, round(speed * self.counts_per_unit * self.raw_scale))

    def default_limits(self):
        low, high = DEFAULT_LIMITS[self.group]
        if self.counts_per_unit:
            high = min(high, self.physical(self.cap))
            low = max(self.physical(1), low) if low < high else self.physical(1)
        return [low, high]

    def raw_bounds(self, limits):
        """Round endpoints inward, including an exact hard cap despite float roundoff."""
        floor, ceiling = self.physical(1), self.physical(self.cap)
        if (not isinstance(limits, (list, tuple)) or len(limits) != 2
                or not all(type(v) in (int, float) for v in limits)
                or not floor <= limits[0] < limits[1] <= ceiling):
            raise ValueError(f"{self.group.upper()} speed limits require {floor:.10g} ≤ minimum "
                             f"< maximum ≤ {ceiling:.10g} {self.unit} (1–{self.cap:,} raw).")
        low, high = limits
        first, last = self.to_raw(low), self.to_raw(high)
        if self.physical(first) < low:
            first += 1
        if self.physical(last) > high:
            last -= 1
        if first > last:
            raise ValueError(f"{self.group.upper()} speed limits contain no whole raw velocity.")
        return first, last

    def check(self, raw, limits):
        low, high = self.raw_bounds(limits)
        if type(raw) is not int or not low <= raw <= high:
            raise ValueError(f"{self.group.upper()} speed {raw} outside speed limits "
                             f"({low:,}–{high:,} raw). Choose a speed in the controls card.")


def speed_scales(controller, calibrations, lift_counts_per_cm):
    scale = velocity_raw_scale(controller)
    xy = xy_counts_per_cm(calibrations)
    changer = int(controller["changer_speed"])
    rotation = abs(controller["turning_motor_full_rotation"])
    one_rps = abs(int(controller["turning_motor_1rps"]))
    return {
        "xy": SpeedScale("xy", scale, xy or changer / scale / XY_UI_SPEED_REFERENCE_CM_PER_SEC,
                         changer, reference_only=xy is None),
        "z": SpeedScale("z", scale, abs(lift_counts_per_cm), int(controller["lift_speed_fast"])),
        "turn": SpeedScale("turn", scale, rotation / 360., one_rps),
    }
