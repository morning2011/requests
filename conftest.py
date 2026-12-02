"""Pytest bootstrap for the src/ layout.

The project keeps its importable package under ``src/`` and CI installs
it editable (``pip install -e .``).  When the suite is invoked directly
from a checkout without that install or ``PYTHONPATH=src``, prepend the
in-tree ``src`` directory here so that every test (and any companion
test suite dropped into the workspace) exercises this checkout's
production code.  This must run before ``tests/conftest.py`` imports
``requests``.
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
