"""
columns.py
Names shared by the training set, its readers and the controller: splits, target kinds,
aggregations and the column naming conventions.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from enum import StrEnum


class Split(StrEnum):
    TRAIN = "train"
    VALIDATION = "validation"
    TEST = "test"
    EMBARGO = "embargo"     # rows whose target crosses a split boundary: in no split

    @classmethod
    def usable(cls) -> tuple[Split, ...]:
        return cls.TRAIN, cls.VALIDATION, cls.TEST


class TargetKind(StrEnum):
    THETA = "theta"         # θ_rz(t + h)
    DTHETA = "dtheta"       # θ_rz(t + h) − θ_rz(t)


class Aggregation(StrEnum):
    SUM = "sum"
    MAX = "max"
    MEAN = "mean"


class Columns:
    """Column names of the hourly table and the training set."""

    THETA_RZ = "theta_rz"
    SPLIT = "split"
    QC_PREFIX = "qc_"
    TARGET_PREFIX = "y_"
    LEAD_PATTERN = r"^{prefix}(.+)_lead(\d+)d$"

    @staticmethod
    def target(kind: TargetKind, horizon_h: int) -> str:
        return f"{Columns.TARGET_PREFIX}{kind}_rz_{horizon_h}h"

    @staticmethod
    def bucket(horizon_h: int) -> str:
        return f"theta_bucket_{horizon_h}h"

    @staticmethod
    def qc(probe_label: str) -> str:
        return f"{Columns.QC_PREFIX}{probe_label}"

    @staticmethod
    def forecast(prefix: str, variable: str, lead_days: int) -> str:
        return f"{prefix}{variable}_lead{lead_days}d"
