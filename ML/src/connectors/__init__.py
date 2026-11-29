"""
__init__.py
This package contains connectors to external data sources for weather, light and soil moisture data.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from .aemet import AemetDataset
from .open_meteo import OpenMeteoDataset, OpenMeteoError
from .uscrn import UscrnDataset
from .utils import HTTPUtils

__all__ = ["AemetDataset", "HTTPUtils", "OpenMeteoDataset", "OpenMeteoError", "UscrnDataset"]
