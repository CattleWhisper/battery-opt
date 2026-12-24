"""The recorder adapter: units, the first hour of a day, and grouping."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.battery_opt.load_history import async_load_samples

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

METER = "sensor.house"
DAY = date(2026, 1, 15)
MIDNIGHT = datetime(2026, 1, 15, tzinfo=UTC)  # Lisbon == UTC in January


async def _load(
    hass: HomeAssistant, unit: str, rows: list[dict[str, Any]], day: date = DAY
) -> tuple[list, datetime]:
    """Run the adapter over `rows`, honouring the window it asks for."""
    await hass.config.async_set_time_zone("Europe/Lisbon")
    hass.states.async_set(METER, "1", {"unit_of_measurement": unit})
    asked: list[datetime] = []

    async def job(_func: Any, _hass: Any, start: datetime, end: datetime, *_: Any):  # noqa: ANN202
        asked.append(start)
        return {
            METER: [
                r for r in rows if start.timestamp() <= r["start"] < end.timestamp()
            ]
        }

    with patch(
        "custom_components.battery_opt.load_history.get_instance"
    ) as get_instance:
        get_instance.return_value.async_add_executor_job = AsyncMock(side_effect=job)
        samples = await async_load_samples(
            hass, METER, day + timedelta(days=1), lookback_days=1
        )
    return samples, asked[0]


def _energy_rows(per_hour: float) -> list[dict[str, Any]]:
    """Cumulative sums from two hours before midnight to the next one."""
    return [
        {
            "start": (MIDNIGHT + timedelta(hours=h)).timestamp(),
            "sum": 100.0 + per_hour * h,
        }
        for h in range(-2, 24)
    ]


@pytest.mark.parametrize(
    ("unit", "per_hour"), [("kWh", 2.0), ("Wh", 2000.0), ("MWh", 0.002)]
)
async def test_an_energy_meter_covers_the_whole_day(
    hass: HomeAssistant, unit: str, per_hour: float
) -> None:
    """A 2 kW house reads 2000 W in all 96 quarters, 00:00 included."""
    samples, _ = await _load(hass, unit, _energy_rows(per_hour))
    assert [s.day for s in samples] == [DAY]
    assert list(samples[0].load_w) == pytest.approx([2000.0] * 96)


@pytest.mark.parametrize(("unit", "mean"), [("W", 1500.0), ("kW", 1.5)])
async def test_a_power_meter_is_read_in_watts(
    hass: HomeAssistant, unit: str, mean: float
) -> None:
    """Hourly means, converted; the hour before the window is not a day."""
    rows = [
        {"start": (MIDNIGHT + timedelta(hours=h)).timestamp(), "mean": mean}
        for h in range(-2, 24)
    ]
    samples, _ = await _load(hass, unit, rows)
    assert [s.day for s in samples] == [DAY]
    assert list(samples[0].load_w) == pytest.approx([1500.0] * 96)


async def test_a_meter_reset_is_not_negative_load(hass: HomeAssistant) -> None:
    """The hour the counter restarts counts as zero."""
    rows = _energy_rows(1.0)
    for row in rows[12:]:
        row["sum"] -= 100.0
    samples, _ = await _load(hass, "kWh", rows)
    assert min(samples[0].load_w) == 0.0
    assert max(samples[0].load_w) == pytest.approx(1000.0)


async def test_an_unknown_unit_yields_no_history(hass: HomeAssistant) -> None:
    """A temperature sensor is not a load."""
    hass.states.async_set(METER, "21", {"unit_of_measurement": "C"})
    assert await async_load_samples(hass, METER, DAY) == []


@pytest.mark.parametrize(
    ("day", "hours"), [(date(2026, 10, 25), 25), (date(2026, 3, 29), 23)]
)
async def test_a_dst_day_keeps_every_real_hour(
    hass: HomeAssistant, day: date, hours: int
) -> None:
    """Hours are counted from midnight: none is merged, none is invented."""
    midnight = datetime(day.year, day.month, day.day, tzinfo=UTC)
    if day.month == 10:  # still summer time at this midnight
        midnight -= timedelta(hours=1)
    rows = [
        {"start": (midnight + timedelta(hours=h)).timestamp(), "mean": 100.0 + h}
        for h in range(hours)
    ]
    samples, _ = await _load(hass, "W", rows, day)
    assert [s.day for s in samples] == [day]
    assert list(samples[0].load_w) == [100.0 + h for h in range(hours) for _ in "1234"]
