"""
paths.py
Every folder of the repository the ML code reads or writes, in one place.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from pathlib import Path


class Paths:
    """Repository layout. Data folders are git-ignored and built by the pipeline."""

    REPO = Path(__file__).resolve().parents[3]
    ENV_FILE = REPO / ".env"
    ML = REPO / "ML"
    CONFIG = ML / "config"
    GARDEN_CONFIG = CONFIG / "garden.toml"
    DEVICES_CONFIG = CONFIG / "devices.toml"
    CONFIG_FILE = CONFIG / "config.toml"
    CONTRACTS = REPO / "docs" / "contracts"
    DATA = REPO / "data"
    RAW = DATA / "raw"
    RAW_OPEN_METEO = RAW / "open_meteo"
    PROCESSED = DATA / "processed"
    TRAINING = DATA / "training"
    DASHBOARD = DATA / "dashboard" / "app"
    SIMULATION = DATA / "simulation"
