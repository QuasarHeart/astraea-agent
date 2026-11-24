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


def test_symbol_units_are_case_sensitive() -> None:
    assert parse_quantities("5 M; 5 G; 5 H", "test") == []
    assert parse_quantities("5 m; 5 g; 5 h", "test")


def test_range_is_not_converted_to_negative_quantity() -> None:
    assert parse_quantities("range 100-200 mm", "test") == []
    assert parse_quantities("range 100 - 200 mm", "test") == []
    assert parse_quantities("range 100 – 200 mm", "test") == []
    assert parse_quantities("range 100 + 200 mm", "test") == []
    negative = parse_quantities("delta=-20 mm", "test")
    assert len(negative) == 1
    assert negative[0].value == -20
