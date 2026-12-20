"""Shared path helpers for collector scripts.

Scripts under ``scripts/collectors/<site>/`` live two levels below the repo
root. Importing this module registers the project root on ``sys.path`` so the
shared ``src/remotejobdaily`` library can be imported without per-file
``ROOT = ...`` boilerplate.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_SRC = ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
