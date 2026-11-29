"""
__init__.py
Connectors to the external sources the prediction reads: USCRN probes and rain, Open-Meteo ET₀ and forecasts.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from .open_meteo import OpenMeteoDataset, OpenMeteoError
from .uscrn import UscrnDataset
from .utils import HTTPUtils

__all__ = ["HTTPUtils", "OpenMeteoDataset", "OpenMeteoError", "UscrnDataset"]
