"""Overdue penalty rule (TC-12)."""
import math

RATES_PHP_PER_HOUR = {
    "ECONOMY_SEDAN": 150,
    "FAMILY_SUV": 300,
    "PREMIUM_VAN": 450,
}


def overdue_penalty(hours_late: float, vehicle_class: str) -> int:
    if vehicle_class not in RATES_PHP_PER_HOUR:
        raise ValueError(f"unknown vehicle class: {vehicle_class!r}")
    if hours_late <= 0:
        return 0
    return math.ceil(hours_late) * RATES_PHP_PER_HOUR[vehicle_class]
