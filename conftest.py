"""Pytest bootstrap for runs invoked from the repository root.

The backend application and its test suite live under ``backend/``; make the
``src`` package importable when pytest is started at /workspace as well.
"""

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
