"""Pytest bootstrap: make the ``src`` package importable regardless of the
directory pytest is invoked from.  The application itself is run from
``backend/`` (see README); this only adjusts ``sys.path`` for test collection.
"""

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
