"""
singleton.py
Singleton pattern implementation.

Created by Diego Revilla on 26-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from typing import Any, ClassVar


class SingletonMeta(type):
    """A metaclass for creating singleton classes: every call returns the same instance."""

    _instances: ClassVar[dict[type, Any]] = {}

    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        if cls not in cls._instances:
            cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]
