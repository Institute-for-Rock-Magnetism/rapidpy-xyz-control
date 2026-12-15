"""Manual four-axis control for a calibrated RAPID XY station."""

__version__ = "4.1.3"  # XYZ Control's own release track

from pathlib import Path
import sys

# Source checkout only: rapidpy_common, changer_xy_control and dc_motor_control
# are sibling folders there. The suite wheel installs them as siblings.
_root = Path(__file__).resolve().parents[2]
if (_root / "rapidpy_common" / "__init__.py").is_file() and str(_root) not in sys.path:
    sys.path.insert(0, str(_root))
