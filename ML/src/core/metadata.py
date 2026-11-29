"""
metadata.py
Loads the reference tables each package keeps in its metadata/ folder.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any


class Metadata:
    """JSON tables next to the code that uses them: <package>/metadata/<name>.json."""

    FOLDER = "metadata"
    SUFFIX = ".json"

    @staticmethod
    def load(module_file: str, name: str) -> Any:
        """The table `name` of the package that contains `module_file`."""
        return Metadata._read(Path(module_file).resolve().parent / Metadata.FOLDER / f"{name}{Metadata.SUFFIX}")

    @staticmethod
    @cache
    def _read(path: Path) -> Any:

        # Tables are read once per process; callers must not mutate them
        return json.loads(path.read_text(encoding="utf-8"))
