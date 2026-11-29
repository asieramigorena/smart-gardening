"""
environment.py
Settings and secrets from the process environment and the repository's .env file.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import os

from dotenv import dotenv_values

from .paths import Paths
from .singleton import SingletonMeta


class Environment(metaclass=SingletonMeta):
    """Reads a variable from the environment first, then from .env (read once)."""

    class MissingVariableError(RuntimeError):
        """Raised when a required variable is in neither the environment nor .env."""

    def __init__(self) -> None:
        self._file = dotenv_values(Paths.ENV_FILE) if Paths.ENV_FILE.exists() else {}

    @staticmethod
    def get(name: str, default: str | None = None) -> str | None:
        """The variable's value, or the default when it is not set."""

        # The process environment wins, so CI and shells can override .env
        value = os.environ.get(name) or Environment()._file.get(name)
        return value if value else default

    @staticmethod
    def require(name: str) -> str:
        """The variable's value; raises when it is not set anywhere."""

        value = Environment.get(name)

        # A missing endpoint or key is a setup problem, so say where to put it
        if value is None:
            raise Environment.MissingVariableError(f"{name} is not set (environment variable or {Paths.ENV_FILE.name})")

        return value
