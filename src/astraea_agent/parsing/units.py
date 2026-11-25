"""Engineering units, dimensions, and explicit value extraction."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from ..contracts import Quantity

Dimension = tuple[int, int, int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class UnitSpec:
    factor: float
    dimension: Dimension


_UNITS: dict[str, UnitSpec] = {
    "m": UnitSpec(1.0, (1, 0, 0, 0, 0, 0, 0)),
    "mm": UnitSpec(0.001, (1, 0, 0, 0, 0, 0, 0)),
    "cm": UnitSpec(0.01, (1, 0, 0, 0, 0, 0, 0)),
    "km": UnitSpec(1000.0, (1, 0, 0, 0, 0, 0, 0)),
    "m²": UnitSpec(1.0, (2, 0, 0, 0, 0, 0, 0)),
    "m2": UnitSpec(1.0, (2, 0, 0, 0, 0, 0, 0)),
    "mm²": UnitSpec(1e-6, (2, 0, 0, 0, 0, 0, 0)),
    "mm2": UnitSpec(1e-6, (2, 0, 0, 0, 0, 0, 0)),
    "cm²": UnitSpec(1e-4, (2, 0, 0, 0, 0, 0, 0)),
    "m³": UnitSpec(1.0, (3, 0, 0, 0, 0, 0, 0)),
    "m3": UnitSpec(1.0, (3, 0, 0, 0, 0, 0, 0)),
    "mm³": UnitSpec(1e-9, (3, 0, 0, 0, 0, 0, 0)),
    "kg": UnitSpec(1.0, (0, 1, 0, 0, 0, 0, 0)),
    "g": UnitSpec(0.001, (0, 1, 0, 0, 0, 0, 0)),
    "t": UnitSpec(1000.0, (0, 1, 0, 0, 0, 0, 0)),
    "N": UnitSpec(1.0, (1, 1, -2, 0, 0, 0, 0)),
    "kN": UnitSpec(1000.0, (1, 1, -2, 0, 0, 0, 0)),
    "MN": UnitSpec(1e6, (1, 1, -2, 0, 0, 0, 0)),
    "Pa": UnitSpec(1.0, (-1, 1, -2, 0, 0, 0, 0)),
    "kPa": UnitSpec(1000.0, (-1, 1, -2, 0, 0, 0, 0)),
    "MPa": UnitSpec(1e6, (-1, 1, -2, 0, 0, 0, 0)),
    "GPa": UnitSpec(1e9, (-1, 1, -2, 0, 0, 0, 0)),
    "s": UnitSpec(1.0, (0, 0, 1, 0, 0, 0, 0)),
    "min": UnitSpec(60.0, (0, 0, 1, 0, 0, 0, 0)),
    "h": UnitSpec(3600.0, (0, 0, 1, 0, 0, 0, 0)),
    "A": UnitSpec(1.0, (0, 0, 0, 1, 0, 0, 0)),
    "mA": UnitSpec(0.001, (0, 0, 0, 1, 0, 0, 0)),
    "kA": UnitSpec(1000.0, (0, 0, 0, 1, 0, 0, 0)),
    "V": UnitSpec(1.0, (2, 1, -3, -1, 0, 0, 0)),
    "kV": UnitSpec(1000.0, (2, 1, -3, -1, 0, 0, 0)),
    "W": UnitSpec(1.0, (2, 1, -3, 0, 0, 0, 0)),
    "kW": UnitSpec(1000.0, (2, 1, -3, 0, 0, 0, 0)),
    "MW": UnitSpec(1e6, (2, 1, -3, 0, 0, 0, 0)),
    "J": UnitSpec(1.0, (2, 1, -2, 0, 0, 0, 0)),
    "kJ": UnitSpec(1000.0, (2, 1, -2, 0, 0, 0, 0)),
    "Hz": UnitSpec(1.0, (0, 0, -1, 0, 0, 0, 0)),
    "K": UnitSpec(1.0, (0, 0, 0, 0, 1, 0, 0)),
    "°C": UnitSpec(1.0, (0, 0, 0, 0, 1, 0, 0)),
    "deg": UnitSpec(math.pi / 180.0, (0, 0, 0, 0, 0, 0, 1)),
    "rad": UnitSpec(1.0, (0, 0, 0, 0, 0, 0, 1)),
    "%": UnitSpec(0.01, (0, 0, 0, 0, 0, 0, 0)),
}

_ALIASES = {
    "meter": "m",
    "metre": "m",
    "millimeter": "mm",
    "millimetre": "mm",
    "kilonewton": "kN",
    "newton": "N",
    "kilopascal": "kPa",
    "megapascal": "MPa",
    "second": "s",
    "seconds": "s",
    "minute": "min",
    "minutes": "min",
    "hour": "h",
    "hours": "h",
    "volt": "V",
    "kilovolt": "kV",
    "ampere": "A",
    "amp": "A",
    "watt": "W",
    "kilowatt": "kW",
}

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_UNIT_NAMES = sorted(set(_UNITS) | set(_ALIASES), key=len, reverse=True)
_UNIT_ALTERNATION = "|".join(re.escape(unit) for unit in _UNIT_NAMES)
_PATTERN = re.compile(
    rf"(?P<symbol>\b[A-Za-z_][A-Za-z0-9_.]*)?\s*[:=]?\s*"
    rf"(?P<value>{_NUMBER})\s*(?P<unit>{_UNIT_ALTERNATION})(?![A-Za-z0-9_])"
)


def normalize_unit(unit: str) -> str:
    value = unit.strip().replace(" ", "")
    value = value.replace("^2", "2").replace("^3", "3")
    if value in _UNITS:
        return value
    if len(value) > 1 and value.isalpha():
        alias = _ALIASES.get(value.lower())
        if alias is not None:
            return alias
    return value


def unit_spec(unit: str) -> UnitSpec | None:
    normalized = normalize_unit(unit)
    return _UNITS.get(normalized)


def parse_quantities(text: str, source: str, limit: int = 200) -> list[Quantity]:
    quantities: list[Quantity] = []
    for match in _PATTERN.finditer(text):
        start = match.start()
        previous = text[start - 1] if start > 0 else ""
        before_previous = text[start - 2] if start > 1 else ""
        if text[:start].rstrip().endswith(("-", "–", "—", "±", "+")):
            continue
        if previous.isdigit() and match.group("value").startswith(("-", "+")):
            continue
        if previous in {"-", "–", "—", "±"} and (
            before_previous.isdigit() or before_previous == "." or previous == "±"
        ):
            continue
        spec = unit_spec(match.group("unit"))
        if spec is None:
            continue
        try:
            value = float(match.group("value"))
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        quantities.append(
            Quantity(
                symbol=match.group("symbol"),
                value=value,
                unit=normalize_unit(match.group("unit")),
                dimension=list(spec.dimension),
                source=source,
                confidence="explicit",
            )
        )
        if len(quantities) >= limit:
            break
    return quantities


def convert_value(value: float, from_unit: str, to_unit: str) -> float:
    source = unit_spec(from_unit)
    target = unit_spec(to_unit)
    if source is None or target is None:
        raise ValueError("Unknown unit")
    if source.dimension != target.dimension:
        raise ValueError("Unit dimensions are inconsistent")
    if from_unit in {"°C", "K"} and to_unit in {"°C", "K"}:
        if from_unit == to_unit:
            return value
        return value + 273.15 if from_unit == "°C" else value - 273.15
    return value * source.factor / target.factor


def dimensions_match(left: list[int], right: list[int]) -> bool:
    return left == right
