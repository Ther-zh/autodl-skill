# -*- coding: utf-8 -*-
"""Make src/ layout importable from tests (no editable install required)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))