"""Make the SDK source and test helpers importable under pytest."""

from __future__ import annotations

import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
for _entry in (str(_HERE), str(_HERE.parents[1] / "sdk" / "python" / "src")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
