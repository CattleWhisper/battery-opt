"""Sensor states as numbers in one unit: W for power, kWh for energy."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

if TYPE_CHECKING:
    from homeassistant.core import State
    from homeassistant.util.unit_conversion import BaseUnitConverter


def _read(
    state: State | None, converter: type[BaseUnitConverter], to_unit: str
) -> float | None:
    if state is None:
        return None
    try:
        value = float(state.state)
    except ValueError:  # unavailable, unknown, empty
        return None
    if not math.isfinite(value):
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    # A missing or unrecognised unit is taken as already right.
    if unit == to_unit or unit not in converter.VALID_UNITS:
        return value
    return converter.convert(value, unit, to_unit)


def power_w(state: State | None) -> float | None:
    """Power in W; None when the state is missing or not a number."""
    return _read(state, PowerConverter, UnitOfPower.WATT)


def energy_kwh(state: State | None) -> float | None:
    """Energy in kWh; None when the state is missing or not a number."""
    return _read(state, EnergyConverter, UnitOfEnergy.KILO_WATT_HOUR)
