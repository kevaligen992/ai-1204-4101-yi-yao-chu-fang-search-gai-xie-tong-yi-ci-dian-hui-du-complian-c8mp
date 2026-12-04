"""Pytest bootstrap: make the src-layout package importable without requiring PYTHONPATH.

The documented unittest entrypoint uses ``PYTHONPATH=src``; this conftest additionally lets
plain ``pytest`` invocations from the repository root (or against ``tests/``) resolve
``rx_synonym_router``. It only adjusts ``sys.path`` and declares no fixtures.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
