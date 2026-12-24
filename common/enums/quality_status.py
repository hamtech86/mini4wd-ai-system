# ============================================================
# quality_status.py
# ============================================================

from enum import Enum


class QualityStatus(str, Enum):

    GOOD = "GOOD"

    WARNING = "WARNING"

    ERROR = "ERROR"

    INVALID = "INVALID"
