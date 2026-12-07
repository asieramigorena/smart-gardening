"""
service
The decision API: a node's recent readings in, an irrigation decision out (docs/contracts).

    python -m service           # serves on API_PORT (default 8080)

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from .api import DecisionServer, main
from .contract import Contract, ContractError
from .decisions import DecisionService
from .devices import Devices, ProbeCalibration
from .weather import WeatherCache, WeatherWindow

__all__ = ["Contract", "ContractError", "DecisionServer", "DecisionService", "Devices", "ProbeCalibration",
           "WeatherCache", "WeatherWindow", "main"]
