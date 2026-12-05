import pytest

from rules.overdue import overdue_penalty
from rules.pms import pms_status


@pytest.mark.parametrize("hours,cls,expected", [
    (1.0, "ECONOMY_SEDAN", 150),
    (1.01, "ECONOMY_SEDAN", 300),
    (0, "ECONOMY_SEDAN", 0),
    (-2, "ECONOMY_SEDAN", 0),
    (0.5, "ECONOMY_SEDAN", 150),
    (1.0, "FAMILY_SUV", 300),
    (1.01, "FAMILY_SUV", 600),
    (0, "FAMILY_SUV", 0),
    (2.5, "FAMILY_SUV", 900),
    (1.0, "PREMIUM_VAN", 450),
    (1.01, "PREMIUM_VAN", 900),
    (0, "PREMIUM_VAN", 0),
    (3.2, "PREMIUM_VAN", 1800),
])
def test_tc12_overdue_penalty(hours, cls, expected):
    assert overdue_penalty(hours, cls) == expected


def test_tc12_unknown_class_raises():
    with pytest.raises(ValueError):
        overdue_penalty(1, "MOTORCYCLE")


@pytest.mark.parametrize("km,expected", [
    (0, "OK"),
    (27999, "OK"),
    (28000, "WARNING"),
    (29999, "WARNING"),
    (30000, "DUE"),
    (45000, "DUE"),
])
def test_tc13_pms_status(km, expected):
    assert pms_status(km) == expected


def test_tc13_negative_raises():
    with pytest.raises(ValueError):
        pms_status(-1)
