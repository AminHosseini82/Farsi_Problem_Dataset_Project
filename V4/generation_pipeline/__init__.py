"""Two-phase Persian spelling error dataset generation pipeline for V4."""

from pathlib import Path
import sys

_V4_ROOT = Path(__file__).resolve().parents[1]
if str(_V4_ROOT) not in sys.path:
    sys.path.insert(0, str(_V4_ROOT))
