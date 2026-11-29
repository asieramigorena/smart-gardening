"""
catalogue.py
Reference soils and plants, read from garden/metadata. Zones refer to these by key, so every
bed that says "sandy_loam" or "tomato" gets exactly the same parameters.

Soil limits are the midpoints of the ranges in FAO-56 table 19; saturation and saturated
conductivity are from Rawls, Brakensiek & Saxton (1982); intake rates are the basic infiltration
rates of FAO Irrigation Water Management manual 2. Crop values are from FAO-56 tables 11 (stage
lengths, spring planting in a temperate climate), 12 (Kc) and 22 (root depth, p).

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Generic, Protocol, TypeVar

from core import Metadata

from .errors import CatalogueError
from .plant import CropCoefficients, Plant, StageLengths
from .soil import Soil


class Keyed(Protocol):
    key: str


T = TypeVar("T", bound=Keyed)


class Catalogue(Mapping[str, T], Generic[T]):
    """Read-only registry of domain objects indexed by their ``key``."""

    NOTE_PREFIX = "_"       # metadata fields for humans only, such as "_note"

    def __init__(self, kind: str, items: list[T]):
        self.kind = kind
        self._items: dict[str, T] = {}

        # keys must be unique, or a zone could silently get the wrong parameters
        for item in items:
            if item.key in self._items:
                raise ValueError(f"duplicate {kind} key {item.key!r}")
            self._items[item.key] = item

    def __getitem__(self, key: str) -> T:
        try:
            return self._items[key]
        except KeyError:
            raise CatalogueError(self.kind, key, list(self._items)) from None

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"Catalogue({self.kind!r}, {list(self._items)})"

    @classmethod
    def _fields(cls, entry: dict) -> dict:
        return {k: v for k, v in entry.items() if not k.startswith(cls.NOTE_PREFIX)}

    @classmethod
    def soils(cls) -> Catalogue[Soil]:
        """The soil catalogue (metadata/soils.json)."""
        table = Metadata.load(__file__, "soils")
        return cls("soil", [Soil(**{"source": table["default_source"], **cls._fields(e)}) for e in table["soils"]])

    @classmethod
    def plants(cls) -> Catalogue[Plant]:
        """The plant catalogue (metadata/plants.json)."""
        table = Metadata.load(__file__, "plants")
        plants = []

        # nested tables become their value objects
        for entry in table["plants"]:
            fields = cls._fields(entry)
            fields["kc"] = CropCoefficients(**fields["kc"])
            fields["stages"] = StageLengths(**fields.pop("stages_days"))
            plants.append(Plant(source=table["default_source"], **fields))

        return cls("plant", plants)


SOILS: Catalogue[Soil] = Catalogue.soils()
PLANTS: Catalogue[Plant] = Catalogue.plants()
