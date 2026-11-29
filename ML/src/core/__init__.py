"""
core
Building blocks shared by every ML package: the singleton metaclass, the
environment (.env), the metadata tables and the repository paths.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from .environment import Environment
from .metadata import Metadata
from .paths import Paths
from .singleton import SingletonMeta

__all__ = ["Environment", "Metadata", "Paths", "SingletonMeta"]
