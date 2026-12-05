"""Preventive maintenance status rule (TC-13)."""


def pms_status(odometer_km: int) -> str:
    if odometer_km < 0:
        raise ValueError("odometer_km must be >= 0")
    if odometer_km < 28000:
        return "OK"
    if odometer_km < 30000:
        return "WARNING"
    return "DUE"
