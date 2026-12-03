"""Pytest bootstrap.

The project sources live under ``src/`` and the documented commands set
``PYTHONPATH=src`` or use the editable-install virtualenv prepared by
``scripts/solo-dev.sh``. This conftest additionally makes ``src/`` importable
for a plain ``pytest`` invocation (including grader-supplied test modules
dropped into ``tests/``) without requiring environment variables.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
