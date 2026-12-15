"""Manual four-axis control for a calibrated RAPID XY station."""

__version__ = "4.1.0"  # XYZ Control's own release track

from pathlib import Path
import sys

# Source checkout only. The suite wheel installs all three packages as siblings.
_root = Path(__file__).resolve().parents[2]
if (_root / "rapid_main" / "rapid_main").is_dir():
    for _path in (_root, _root / "rapid_main"):
        if str(_path) not in sys.path:
            sys.path.insert(0, str(_path))
