# ============================================================
# anomaly_type.py
# ============================================================

from enum import Enum


class AnomalyType(str, Enum):

    NONE = "NONE"

    RANDOM = "RANDOM"

    DEVICE = "DEVICE"

    OBJECT = "OBJECT"

    UNKNOWN = "UNKNOWN"
