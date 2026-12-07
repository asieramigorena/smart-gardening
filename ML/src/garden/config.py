"""
config.py
Loads garden.toml into zones, and where each zone's hourly data lives.

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any

from core import Paths

from .catalogue import PLANTS, SOILS
from .soil import Soil
from .errors import ConfigError, GardenError
from .plant import Planting
from .zone import GeoPoint, IrrigationMethod, IrrigationSystem, ProbeArray, SoilProbe, Zone, ZoneRole

DEFAULT_CONFIG = Paths.GARDEN_CONFIG


class ForecastVariable(StrEnum):
    """Open-Meteo forecast variables the pipeline reads."""

    RAIN = "precipitation"
    RAIN_PROBABILITY = "precipitation_probability"
    ET0 = "et0_fao_evapotranspiration"
    RADIATION = "shortwave_radiation"


@dataclass(frozen=True, slots=True, kw_only=True)
class WeatherChannels:
    """Column names of the weather inputs in a zone's hourly table."""

    rain_mm: str
    et0_mm: str
    radiation_w_m2: str
    forecast_prefix: str = "fc_"
    forecast_rain_mm: str = ForecastVariable.RAIN
    forecast_rain_probability_pct: str = ForecastVariable.RAIN_PROBABILITY
    forecast_et0_mm: str = ForecastVariable.ET0
    forecast_radiation_w_m2: str = ForecastVariable.RADIATION


@dataclass(frozen=True, slots=True, kw_only=True)
class DataBinding:
    """Where a zone's hourly table is and how to read it."""

    table: Path
    weather: WeatherChannels
    calibrate_soil: bool = False
    irrigation_log: Path | None = None


class Garden(Mapping[str, Zone]):
    """All configured zones, plus the data binding of those that have data."""

    def __init__(self, zones: dict[str, Zone], bindings: dict[str, DataBinding], source: Path):
        self._zones, self._bindings, self.source = zones, bindings, source

    def __getitem__(self, key: str) -> Zone:

        # name the known zones in the error
        if key not in self._zones:
            raise ConfigError(str(self.source), f"no zone {key!r}; zones: {', '.join(self._zones)}")

        return self._zones[key]

    def __contains__(self, key: object) -> bool:
        """without this, Mapping's `in` would raise the ConfigError of __getitem__"""
        return key in self._zones

    def __iter__(self) -> Iterator[str]:
        return iter(self._zones)

    def __len__(self) -> int:
        return len(self._zones)

    def binding(self, key: str) -> DataBinding:

        # unknown zones raise; known ones need a data table
        if self[key] and key not in self._bindings:
            raise ConfigError(str(self.source), f"zone {key!r} has no [zones.{key}.data] table")

        return self._bindings[key]

    def with_data(self) -> list[str]:
        return list(self._bindings)

    @classmethod
    def load(cls, path: Path | str = DEFAULT_CONFIG) -> Garden:
        return ConfigReader(Path(path)).read()


class ConfigReader:
    """Turns the TOML document into validated zones; errors name the zone and field."""

    SCHEMA_VERSION = 1
    DEFAULT_ROLE = ZoneRole.DEPLOYMENT

    class Keys:
        """Table and field names of garden.toml."""

        SCHEMA_VERSION = "schema_version"
        DEFAULTS = "defaults"
        ZONES = "zones"
        SOILS = "soils"
        DATA = "data"
        NAME = "name"
        ROLE = "role"
        AREA = "area_m2"
        TIMEZONE = "timezone"
        NOTES = "notes"
        LOCATION = "location"
        LAT = "lat"
        LON = "lon"
        SOIL = "soil"
        TEXTURE = "texture"
        SOIL_DEPTH = "depth_m"
        PLANTING = "planting"
        PLANT = "plant"
        SOWN_ON = "sown_on"
        SEASON_START = "season_start"
        PROBES = "probes"
        DEPTH = "depth_cm"
        CHANNEL = "channel"
        TEMPERATURE_CHANNEL = "temperature_channel"
        IRRIGATION = "irrigation"
        METHOD = "method"
        FLOW = "flow_l_h"
        EFFICIENCY = "application_efficiency"
        TABLE = "table"
        WEATHER = "weather"
        CALIBRATE_SOIL = "calibrate_soil"
        IRRIGATION_LOG = "irrigation_log"

    SITE_SOURCE = "site soil"

    def __init__(self, path: Path):
        self.path = path
        self.site_soils: dict[str, Soil] = {}

    def fail(self, where: str, message: str) -> ConfigError:
        return ConfigError(str(self.path), f"{where}: {message}")

    def read(self) -> Garden:
        k = self.Keys

        try:
            doc = tomllib.loads(self.path.read_text())
        except FileNotFoundError:
            raise ConfigError(str(self.path), "file not found") from None
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(str(self.path), f"invalid TOML: {exc}") from None

        # only the current schema is understood
        if doc.get(k.SCHEMA_VERSION) != self.SCHEMA_VERSION:
            raise self.fail(k.SCHEMA_VERSION, f"expected {self.SCHEMA_VERSION}, got {doc.get(k.SCHEMA_VERSION)!r}")

        defaults = doc.get(k.DEFAULTS, {})
        zones, bindings = {}, {}
        self.site_soils = self._site_soils(doc.get(k.SOILS, {}))

        # every zone inherits the defaults
        for key, spec in doc.get(k.ZONES, {}).items():
            where = f"{k.ZONES}.{key}"

            try:
                zones[key] = self._zone(key, {**defaults, **spec})
            except ConfigError:
                raise
            except (GardenError, KeyError, TypeError, ValueError) as exc:
                raise self.fail(where, str(exc)) from exc

            # only some zones have hourly data
            if k.DATA in spec:
                bindings[key] = self._binding(where, spec[k.DATA])

        if not zones:
            raise self.fail(k.ZONES, "no zones defined")

        return Garden(zones, bindings, self.path)

    def _site_soils(self, table: dict) -> dict[str, Soil]:
        """soil types defined in this file ([soils.<key>]), beside the built-in catalogue"""
        soils = {}

        # each one validated like a catalogue soil; a built-in key cannot be redefined
        for key, spec in table.items():
            where = f"{self.Keys.SOILS}.{key}"

            if key in SOILS:
                raise self.fail(where, f"{key!r} is a built-in soil; give the site soil another key")

            try:
                soils[key] = Soil(key=key, **{"source": self.SITE_SOURCE, **spec})
            except (GardenError, TypeError, ValueError) as exc:
                raise self.fail(where, str(exc)) from exc

        return soils

    def _soil(self, key: str) -> Soil:
        """a site soil of this file, or one of the built-in catalogue"""
        return self.site_soils[key] if key in self.site_soils else SOILS[key]

    @staticmethod
    def _require(spec: Mapping[str, Any], name: str, where: str):

        # the error carries the field's full path
        if name not in spec:
            raise KeyError(f"missing {where}.{name}")

        return spec[name]

    def _zone(self, key: str, spec: dict) -> Zone:
        k, req = self.Keys, self._require
        loc = req(spec, k.LOCATION, "zone")
        soil_spec, plant_spec = req(spec, k.SOIL, "zone"), req(spec, k.PLANTING, "zone")
        season = plant_spec.get(k.SEASON_START)
        irrigation = None

        # training sites have no valve
        if spec.get(k.IRRIGATION):
            irr = spec[k.IRRIGATION]
            irrigation = IrrigationSystem(method=IrrigationMethod(req(irr, k.METHOD, k.IRRIGATION)),
                                          flow_l_h=float(req(irr, k.FLOW, k.IRRIGATION)),
                                          application_efficiency=irr.get(k.EFFICIENCY))

        planting = Planting(
            plant=PLANTS[req(plant_spec, k.PLANT, k.PLANTING)],
            sown_on=date.fromisoformat(plant_spec[k.SOWN_ON]) if k.SOWN_ON in plant_spec else None,
            season_start=tuple(int(x) for x in season.split("-")) if season else None,
        )
        probes = ProbeArray(SoilProbe(depth_cm=float(p[k.DEPTH]), channel=p[k.CHANNEL],
                                      temperature_channel=p.get(k.TEMPERATURE_CHANNEL))
                            for p in req(spec, k.PROBES, "zone"))

        return Zone(key=key, name=spec.get(k.NAME, key), role=ZoneRole(spec.get(k.ROLE, self.DEFAULT_ROLE)),
                    area_m2=float(req(spec, k.AREA, "zone")),
                    location=GeoPoint(latitude=float(req(loc, k.LAT, k.LOCATION)),
                                      longitude=float(req(loc, k.LON, k.LOCATION))),
                    timezone=req(spec, k.TIMEZONE, "zone"), soil=self._soil(req(soil_spec, k.TEXTURE, k.SOIL)),
                    planting=planting, probes=probes, irrigation=irrigation,
                    soil_depth_m=soil_spec.get(k.SOIL_DEPTH), notes=spec.get(k.NOTES, ""))

    def _binding(self, where: str, spec: dict) -> DataBinding:
        k = self.Keys

        try:
            weather = WeatherChannels(**spec[k.WEATHER])
            table = Paths.REPO / spec[k.TABLE]
            log = Paths.REPO / spec[k.IRRIGATION_LOG] if spec.get(k.IRRIGATION_LOG) else None
        except KeyError as exc:
            raise self.fail(f"{where}.{k.DATA}", f"missing {exc}") from None
        except TypeError as exc:
            raise self.fail(f"{where}.{k.DATA}.{k.WEATHER}", str(exc)) from None

        return DataBinding(table=table, weather=weather, calibrate_soil=bool(spec.get(k.CALIBRATE_SOIL)),
                           irrigation_log=log)
