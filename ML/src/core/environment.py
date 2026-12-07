"""
environment.py
Settings from the process environment, the secrets in .env and the public links in ML/config/config.toml.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from dotenv import dotenv_values

from .paths import Paths
from .singleton import SingletonMeta


class Environment(metaclass=SingletonMeta):
    """Looks a variable up in the environment, then .env, then config.toml (files read once)."""

    class MissingVariableError(RuntimeError):
        """Raised when a required variable is set nowhere."""

    def __init__(self) -> None:
        self._secrets = dotenv_values(Paths.ENV_FILE) if Paths.ENV_FILE.exists() else {}
        self._config = {}

        # every section of config.toml is flattened: names are unique across sections
        if Paths.CONFIG_FILE.exists():
            for section in tomllib.loads(Paths.CONFIG_FILE.read_text()).values():
                self._config.update(section)

    @staticmethod
    def get(name: str, default: str | None = None) -> str | None:
        """The variable's value, or the default when it is not set."""
        env = Environment()

        return os.environ.get(name) or env._secrets.get(name) or env._config.get(name) or default

    @staticmethod
    def require(name: str) -> str:
        """The variable's value; raises when it is not set."""
        value = Environment.get(name)

        # a missing variable is a setup problem: say where it can go
        if value is None:
            raise Environment.MissingVariableError(
                f"{name} is not set (environment, {Paths.ENV_FILE.name} or {Paths.CONFIG_FILE.name})")

        return value

    @staticmethod
    def path(name: str) -> Path:
        """A required variable holding a path; relative paths start at the repository root."""
        return Paths.REPO / Environment.require(name)
