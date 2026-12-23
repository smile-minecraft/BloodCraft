#!/usr/bin/env python3
"""Entry point for the local vanilla Minecraft test server scripts.

Usage: python3 scripts/testserver/mcserver.py <fetch|start|stop|status|command|logs> [options]

The package lives in scripts/testserver/ under the import name `testserver`,
so running this file directly bootstraps scripts/ onto sys.path first.
"""

from __future__ import annotations

import pathlib
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from testserver.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
