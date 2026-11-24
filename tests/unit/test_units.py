"""单位提取、量纲与换算测试。"""

from __future__ import annotations

import pytest

from astraea_agent.parsing.units import convert_value, parse_quantities


def test_parse_explicit_quantities() -> None:
    quantities = parse_quantities(
        "L=1200 mm, F=45 kN, p=2.5 MPa, t=30 min, efficiency=95%",
        "test",
    )
    by_unit = {item.unit: item for item in quantities}
    assert by_unit["mm"].value == 1200
    assert by_unit["kN"].value == 45
    assert by_unit["MPa"].value == 2.5
    assert by_unit["min"].value == 30
    assert by_unit["%"].value == 95
    assert by_unit["mm"].dimension == [1, 0, 0, 0, 0, 0, 0]
    assert by_unit["kN"].dimension == [1, 1, -2, 0, 0, 0, 0]


def test_unit_conversion() -> None:
    assert convert_value(1200, "mm", "m") == pytest.approx(1.2)
    assert convert_value(45, "kN", "N") == pytest.approx(45_000)
    assert convert_value(30, "min", "s") == pytest.approx(1800)
    assert convert_value(20, "°C", "K") == pytest.approx(293.15)


def test_dimension_mismatch_is_rejected() -> None:
    with pytest.raises(ValueError):
        convert_value(1, "m", "N")


def test_unknown_unit_is_not_inferred() -> None:
    assert parse_quantities("length=12 furlongs", "test") == []
