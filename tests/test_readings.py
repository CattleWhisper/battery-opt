"""Sensor units: a kW meter or a Wh counter must not be read as W or kWh."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from custom_components.battery_opt import _read_power_w
from custom_components.battery_opt.cost import CostTracker

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@pytest.mark.parametrize(
    ("state", "unit", "watts"),
    [
        ("4.3", "kW", 4300.0),
        ("4300", "W", 4300.0),
        ("-0.5", "kW", -500.0),
        ("4300", None, 4300.0),
        ("unavailable", "kW", None),
        ("nan", "W", None),
        ("inf", "W", None),
    ],
)
async def test_power_is_read_in_watts(
    hass: HomeAssistant, state: str, unit: str | None, watts: float | None
) -> None:
    """The control loops compare against watts, whatever the sensor uses."""
    attributes = {} if unit is None else {"unit_of_measurement": unit}
    hass.states.async_set("sensor.power", state, attributes)
    expected = None if watts is None else pytest.approx(watts)
    assert _read_power_w(hass, "sensor.power") == expected


async def test_a_missing_power_sensor_reads_as_none(hass: HomeAssistant) -> None:
    """Never a zero: the loops must fall back instead."""
    assert _read_power_w(hass, "sensor.nope") is None


@pytest.mark.parametrize(
    ("unit", "before", "after"),
    [("Wh", "1000", "2000"), ("kWh", "1", "2"), ("MWh", "0.001", "0.002")],
)
async def test_the_cost_counts_one_kwh_in_any_unit(
    hass: HomeAssistant, unit: str, before: str, after: str
) -> None:
    """The same kWh costs the same whichever unit the meter reports."""
    attributes = {"unit_of_measurement": unit}
    hass.states.async_set("sensor.energy", before, attributes)
    tracker = CostTracker(hass, "entry", "sensor.energy", lambda: 0.20)
    await tracker.async_start()
    hass.states.async_set("sensor.energy", after, attributes)
    await hass.async_block_till_done()
    tracker.async_stop()
    assert tracker.state.energy_today_kwh == pytest.approx(1.0)
    assert tracker.state.variable_eur == pytest.approx(0.20)
