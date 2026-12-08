"""Node config: /etc/smart-gardening/node.env and certs/, written by provision.sh."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

DEFAULT_CONFIG_DIR = "/etc/smart-gardening"
DEFAULT_READ_INTERVAL_S = 300
MIN_READ_INTERVAL_S = 10
MIN_METRICS_INTERVAL_S = 10
DEFAULT_ADC_ADDRESS = 0x08
MIN_ADC_ADDRESS = 0x03
MAX_ADC_ADDRESS = 0x77
MIN_SOIL_RAW = 0
MAX_SOIL_RAW = 4095
SOIL_BED_KEYS = ("SOIL_BED_LENGTH_M", "SOIL_BED_WIDTH_M", "SOIL_BED_DEPTH_M")
# Used when node.env does not set them. They are placeholders, not measurements: the
# full ADC range as calibration, and the planned tomato bed of garden.toml
# (2.4 m2, 0.4 m deep) as size.
SOIL_DEFAULTS = {
    "SOIL_RAW_DRY": 0,
    "SOIL_RAW_WET": MAX_SOIL_RAW,
    # theta (m3/m3) at the dry and wet readings; 0 and 1 make soil_moisture a relative 0-1 scale
    "SOIL_THETA_DRY": 0.0,
    "SOIL_THETA_WET": 1.0,
    "SOIL_BED_LENGTH_M": 2.4,
    "SOIL_BED_WIDTH_M": 1.0,
    "SOIL_BED_DEPTH_M": 0.4,
}
REQUIRED = ("IOT_ENDPOINT", "THING_NAME", "ZONE")
OPTIONAL_PATHS = ("IOT_CERT", "IOT_KEY", "IOT_ROOT_CA")
OPTIONAL_SETTINGS = ("READ_INTERVAL_S", "GROVE_ADC_ADDRESS", "SOIL_RAW_DRY", "SOIL_RAW_WET", "SOIL_THETA_DRY",
                     "SOIL_THETA_WET", "METRICS_INTERVAL_S", *SOIL_BED_KEYS)
# Patterns of docs/contracts/README.md ("Common fields")
_PATTERNS = {
    "THING_NAME": re.compile(r"[A-Za-z0-9_-]{1,64}"),  # device_id
    "ZONE": re.compile(r"[a-z0-9][a-z0-9_-]{0,31}"),
}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class NodeConfig:
    endpoint: str
    thing_name: str
    zone: str
    cert: Path
    key: Path
    root_ca: Path
    read_interval_s: int = DEFAULT_READ_INTERVAL_S
    metrics_interval_s: int = 0  # health metrics off by default: the IoT policy must allow the topic
    adc_address: int = DEFAULT_ADC_ADDRESS
    soil_raw_dry: int = SOIL_DEFAULTS["SOIL_RAW_DRY"]
    soil_raw_wet: int = SOIL_DEFAULTS["SOIL_RAW_WET"]
    soil_theta_dry: float = SOIL_DEFAULTS["SOIL_THETA_DRY"]
    soil_theta_wet: float = SOIL_DEFAULTS["SOIL_THETA_WET"]
    soil_bed_volume_m3: float = (
        SOIL_DEFAULTS["SOIL_BED_LENGTH_M"] * SOIL_DEFAULTS["SOIL_BED_WIDTH_M"] * SOIL_DEFAULTS["SOIL_BED_DEPTH_M"]
    )
    defaulted: tuple[str, ...] = tuple(SOIL_DEFAULTS)  # soil settings taken from SOIL_DEFAULTS

    @property
    def topic(self):
        """Readings topic of the contract: smart-gardening/{device_id}/readings."""
        return f"smart-gardening/{self.thing_name}/readings"

    @property
    def metrics_topic(self):
        return f"smart-gardening/{self.thing_name}/metrics"

    @property
    def commands_topic(self):
        return f"smart-gardening/{self.thing_name}/commands"

    @property
    def events_topic(self):
        return f"smart-gardening/{self.thing_name}/events"


def _parse_read_interval(raw):
    if not raw:
        return DEFAULT_READ_INTERVAL_S
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"READ_INTERVAL_S={raw!r} must be an integer") from exc
    if value < MIN_READ_INTERVAL_S:
        raise ConfigError(f"READ_INTERVAL_S={value} must be at least {MIN_READ_INTERVAL_S}")
    return value


def _parse_adc_address(raw):
    if not raw:
        return DEFAULT_ADC_ADDRESS
    try:
        value = int(raw, 0)
    except ValueError as exc:
        raise ConfigError(f"GROVE_ADC_ADDRESS={raw!r} must be an integer (e.g. 0x08)") from exc
    if not (MIN_ADC_ADDRESS <= value <= MAX_ADC_ADDRESS):
        raise ConfigError(
            f"GROVE_ADC_ADDRESS={hex(value)} must be between {hex(MIN_ADC_ADDRESS)} and {hex(MAX_ADC_ADDRESS)}"
        )
    return value


def _parse_soil_calibration(values):
    """(dry, wet) raw ADC readings of the soil sensor; each one defaults on its own."""
    parsed = []
    for name in ("SOIL_RAW_DRY", "SOIL_RAW_WET"):
        raw = values.get(name) or SOIL_DEFAULTS[name]
        try:
            value = int(raw)
        except ValueError as exc:
            raise ConfigError(f"{name}={raw!r} must be an integer") from exc
        if not (MIN_SOIL_RAW <= value <= MAX_SOIL_RAW):
            raise ConfigError(f"{name}={value} must be between {MIN_SOIL_RAW} and {MAX_SOIL_RAW}")
        parsed.append(value)
    dry, wet = parsed
    if dry == wet:
        raise ConfigError("SOIL_RAW_DRY and SOIL_RAW_WET must differ")
    return dry, wet


def _parse_soil_theta(values):
    """(dry, wet) theta of the two calibration points; 0 <= dry < wet <= 1."""
    parsed = []
    for name in ("SOIL_THETA_DRY", "SOIL_THETA_WET"):
        raw = values.get(name) or SOIL_DEFAULTS[name]
        try:
            parsed.append(float(raw))
        except ValueError as exc:
            raise ConfigError(f"{name}={raw!r} must be a number") from exc
    dry, wet = parsed
    if not 0.0 <= dry < wet <= 1.0:
        raise ConfigError(f"need 0 <= SOIL_THETA_DRY < SOIL_THETA_WET <= 1, got {dry} and {wet}")
    return dry, wet


def _parse_bed_volume(values):
    """Soil volume of the bed (length x width x depth, in metres)."""
    volume = 1.0
    for key in SOIL_BED_KEYS:
        raw = values.get(key) or SOIL_DEFAULTS[key]
        try:
            value = float(raw)
        except ValueError as exc:
            raise ConfigError(f"{key}={raw!r} must be a number") from exc
        if not 0 < value < float("inf"):
            raise ConfigError(f"{key}={raw!r} must be greater than 0")
        volume *= value
    return volume


def _parse_metrics_interval(raw):
    """Seconds between health metrics; 0 (the default) disables them."""
    try:
        value = int(raw or 0)
    except ValueError as exc:
        raise ConfigError(f"METRICS_INTERVAL_S={raw!r} must be an integer") from exc
    if value != 0 and value < MIN_METRICS_INTERVAL_S:
        raise ConfigError(f"METRICS_INTERVAL_S={value} must be 0 (off) or at least {MIN_METRICS_INTERVAL_S}")
    return value


def config_dir():
    return Path(os.environ.get("SMART_GARDENING_CONFIG_DIR", DEFAULT_CONFIG_DIR)).expanduser()


def load_config(directory=None, environ=None):
    """Build the NodeConfig from node.env plus environment overrides."""
    directory = Path(directory).expanduser() if directory else config_dir()
    environ = os.environ if environ is None else environ
    env_file = directory / "node.env"

    values = dict(dotenv_values(env_file))
    values.update(
        {k: environ[k] for k in (*REQUIRED, *OPTIONAL_PATHS, *OPTIONAL_SETTINGS) if environ.get(k)}
    )

    missing = [k for k in REQUIRED if not values.get(k)]
    if missing:
        raise ConfigError(
            f"missing {', '.join(missing)} (looked in {env_file} and the environment); "
            "provision the node first"
        )
    for key, pattern in _PATTERNS.items():
        if not pattern.fullmatch(values[key]):
            raise ConfigError(f"{key}={values[key]!r} does not match {pattern.pattern} (docs/contracts)")

    read_interval_s = _parse_read_interval(values.get("READ_INTERVAL_S"))
    adc_address = _parse_adc_address(values.get("GROVE_ADC_ADDRESS"))
    soil_raw_dry, soil_raw_wet = _parse_soil_calibration(values)
    soil_theta_dry, soil_theta_wet = _parse_soil_theta(values)

    soil_bed_volume_m3 = _parse_bed_volume(values)

    thing = values["THING_NAME"]
    defaults = {
        "IOT_CERT": f"certs/{thing}.cert.pem",
        "IOT_KEY": f"certs/{thing}.private.key",
        "IOT_ROOT_CA": "certs/AmazonRootCA1.pem",
    }
    paths = {k: Path(values.get(k) or directory / defaults[k]).expanduser() for k in OPTIONAL_PATHS}
    return NodeConfig(
        endpoint=values["IOT_ENDPOINT"],
        thing_name=thing,
        zone=values["ZONE"],
        cert=paths["IOT_CERT"],
        key=paths["IOT_KEY"],
        root_ca=paths["IOT_ROOT_CA"],
        read_interval_s=read_interval_s,
        metrics_interval_s=_parse_metrics_interval(values.get("METRICS_INTERVAL_S")),
        adc_address=adc_address,
        soil_raw_dry=soil_raw_dry,
        soil_raw_wet=soil_raw_wet,
        soil_theta_dry=soil_theta_dry,
        soil_theta_wet=soil_theta_wet,
        soil_bed_volume_m3=soil_bed_volume_m3,
        defaulted=tuple(key for key in SOIL_DEFAULTS if not values.get(key)),
    )
