"""
Integration tests for realised.py's RealisedTracker (plan Task 13).

Exercises the HA-side wiring against the bare `hass` fixture with a
duck-typed coordinator stub (price lookup, wear params, listener
registration) and freezegun stepping wall time: power-sample
integration, the stale-gap guard, day fold at rollover, the monthly
report notification with its >10% deviation flag, and restart
persistence via the Store.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.battery_opt.core.plan import BatteryParams
from custom_components.battery_opt.realised import MAX_SAMPLE_GAP_S, RealisedTracker

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

# The sensor follows the HA battery convention (positive =
# DIScharging, owner 2026-08-11); the tracker negates at the core
# boundary, so a +4000 state books discharge, a -2000 state charge.
ENTITY_ID = "sensor.marstek_battery_power"


class _StubCoordinator:
    """Duck-types the pieces RealisedTracker uses from the coordinator."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.data: dict = {}
        self.price: float | None = 0.30
        self.listeners: list = []

    @property
    def battery_params(self) -> BatteryParams:
        return BatteryParams()  # wear 0.020

    def current_price_eur_kwh(self) -> float | None:
        return self.price

    def async_add_listener(self, listener) -> object:  # noqa: ANN001
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)


def _set_power(hass: HomeAssistant, watts: float | str) -> None:
    hass.states.async_set(ENTITY_ID, str(watts), {"unit_of_measurement": "W"})


async def test_discharge_integrates_at_the_delivered_price(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """+4000 W held for 15 min at 0.30 books 1 kWh -> 0.28 net of wear."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, 4000.0)
    tracker = RealisedTracker(_StubCoordinator(hass), "entry1", [ENTITY_ID])
    await tracker.async_start()

    freezer.tick(timedelta(minutes=15))  # within MAX_SAMPLE_GAP_S
    _set_power(hass, 0.0)
    await hass.async_block_till_done()

    assert tracker.state.discharged_kwh == pytest.approx(1.0)
    assert tracker.state.realised_eur == pytest.approx(0.30 - 0.020)
    tracker.async_stop()


async def test_charge_and_discharge_net_out(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A charge hour at 0.10 then a discharge hour at 0.30."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, -2000.0)  # charging (HA convention: negative)
    stub = _StubCoordinator(hass)
    stub.price = 0.10
    tracker = RealisedTracker(stub, "entry1", [ENTITY_ID])
    await tracker.async_start()

    freezer.tick(timedelta(minutes=15))
    stub.price = 0.30  # a new quarter: the closed slice keeps 0.10
    _set_power(hass, 1000.0)  # closes the 0.5 kWh charge slice at 0.10
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=15))
    _set_power(hass, 0.0)  # closes the 0.25 kWh discharge slice at 0.30
    await hass.async_block_till_done()

    assert tracker.state.charged_kwh == pytest.approx(0.5)
    assert tracker.state.discharged_kwh == pytest.approx(0.25)
    assert tracker.state.charge_cost_eur == pytest.approx(0.5 * 0.10)
    assert tracker.state.discharge_value_eur == pytest.approx(0.25 * 0.30)
    tracker.async_stop()


async def test_stale_gap_contributes_nothing(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A sample older than MAX_SAMPLE_GAP_S integrates as zero."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, 2000.0)
    tracker = RealisedTracker(_StubCoordinator(hass), "entry1", [ENTITY_ID])
    await tracker.async_start()

    freezer.tick(timedelta(seconds=MAX_SAMPLE_GAP_S + 60))
    _set_power(hass, 0.0)
    await hass.async_block_till_done()

    assert tracker.state.discharged_kwh == 0.0
    tracker.async_stop()


async def test_day_folds_and_month_report_fires_with_deviation_flag(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """
    Crossing the month boundary sends the reconciliation notification.

    Realised (measured) is far above the recorded forecast, so the
    report carries the >10% deviation flag (spec Task 13).
    """
    notifications = async_mock_service(hass, "persistent_notification", "create")
    # The bare hass fixture runs in US/Pacific: 22:00 UTC = 15:00 local.
    freezer.move_to("2026-08-31T22:00:00+00:00")
    _set_power(hass, 1000.0)
    stub = _StubCoordinator(hass)
    tracker = RealisedTracker(stub, "entry1", [ENTITY_ID])
    await tracker.async_start()

    # The coordinator records a small forecast for the day.
    stub.data = {"plan_date": "2026-08-31", "actuated_saving_eur": 0.05}
    stub.listeners[0]()

    freezer.tick(timedelta(minutes=15))
    _set_power(hass, 0.0)  # 0.25 kWh discharged at 0.30 -> realised ~0.07
    await hass.async_block_till_done()

    freezer.move_to("2026-09-01T10:00:00+00:00")  # 03:00 local, September
    _set_power(hass, 100.0)  # any state change rolls day + month
    await hass.async_block_till_done()

    assert tracker.ledger.month == "2026-09"
    assert tracker.state.day == "2026-09-01"
    assert len(notifications) == 1
    message = notifications[0].data["message"]
    assert "2026-08" in notifications[0].data["title"]
    assert "ABOVE the 10%" in message
    tracker.async_stop()


async def test_restore_from_store_after_restart(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A second tracker instance picks up the day and ledger."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, 4000.0)
    first = RealisedTracker(_StubCoordinator(hass), "entryX", [ENTITY_ID])
    await first.async_start()
    freezer.tick(timedelta(minutes=15))
    _set_power(hass, 0.0)
    await hass.async_block_till_done()
    assert first.state.discharged_kwh == pytest.approx(1.0)
    first.async_stop()

    second = RealisedTracker(_StubCoordinator(hass), "entryX", [ENTITY_ID])
    await second.async_start()
    assert second.state.day == first.state.day
    assert second.state.discharged_kwh == pytest.approx(1.0)
    second.async_stop()


async def _run_to(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: int
) -> None:
    """Advance minute by minute, firing the timers."""
    for _ in range(minutes):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def test_constant_power_is_booked_without_new_events(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A sensor that reports only changes is silent, not gone."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, 1000.0)
    tracker = RealisedTracker(_StubCoordinator(hass), "flat", [ENTITY_ID])
    await tracker.async_start()
    await _run_to(hass, freezer, 60)
    assert tracker.state.discharged_kwh == pytest.approx(1.0)
    tracker.async_stop()


async def test_an_unavailable_sensor_books_nothing(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The timer must not keep a lost sensor's last value alive."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, 1000.0)
    tracker = RealisedTracker(_StubCoordinator(hass), "gone", [ENTITY_ID])
    await tracker.async_start()
    _set_power(hass, "unavailable")
    await hass.async_block_till_done()
    await _run_to(hass, freezer, 60)
    assert tracker.state.discharged_kwh == pytest.approx(0.0)
    tracker.async_stop()


async def test_a_price_change_applies_from_its_own_quarter(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Energy before 10:15 is worth the old price, after it the new one."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    _set_power(hass, 1000.0)
    stub = _StubCoordinator(hass)
    stub.price = 0.10
    tracker = RealisedTracker(stub, "price", [ENTITY_ID])
    await tracker.async_start()
    await _run_to(hass, freezer, 14)
    stub.price = 0.30  # what the coordinator answers from 10:15 on
    await _run_to(hass, freezer, 16)
    assert tracker.state.discharge_value_eur == pytest.approx(0.25 * (0.10 + 0.30))
    tracker.async_stop()


async def test_a_kw_sensor_is_booked_in_kwh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """2 kW for 15 minutes is half a kWh."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    unit = {"unit_of_measurement": "kW"}
    hass.states.async_set(ENTITY_ID, "2", unit)
    tracker = RealisedTracker(_StubCoordinator(hass), "kw", [ENTITY_ID])
    await tracker.async_start()
    freezer.tick(timedelta(minutes=15))
    hass.states.async_set(ENTITY_ID, "0", unit)
    await hass.async_block_till_done()
    assert tracker.state.discharged_kwh == pytest.approx(0.5)
    tracker.async_stop()


async def test_a_restart_the_next_day_closes_the_stored_day(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """HA was off at midnight: yesterday still reaches the month."""
    freezer.move_to("2026-08-08T18:00:00+00:00")
    _set_power(hass, 4000.0)
    first = RealisedTracker(_StubCoordinator(hass), "closed", [ENTITY_ID])
    await first.async_start()
    freezer.tick(timedelta(minutes=15))
    _set_power(hass, 0.0)
    await hass.async_block_till_done()
    first.async_stop()

    freezer.move_to("2026-08-09T18:00:00+00:00")
    second = RealisedTracker(_StubCoordinator(hass), "closed", [ENTITY_ID])
    await second.async_start()
    second.async_stop()
    assert second.state.discharged_kwh == 0.0
    assert second.ledger.realised_daily == {"2026-08-08": pytest.approx(0.28)}


async def test_a_partial_fleet_books_nothing(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """One unit without a reading makes the sum meaningless."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    other = "sensor.second_battery_power"
    _set_power(hass, 1000.0)
    hass.states.async_set(other, "unavailable")
    tracker = RealisedTracker(_StubCoordinator(hass), "fleet", [ENTITY_ID, other])
    await tracker.async_start()
    freezer.tick(timedelta(minutes=10))
    _set_power(hass, 900.0)
    await hass.async_block_till_done()
    assert tracker.state.discharged_kwh == 0.0
    hass.states.async_set(other, "1100")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=6))
    _set_power(hass, 0.0)
    await hass.async_block_till_done()
    assert tracker.state.discharged_kwh == pytest.approx(0.2)
    tracker.async_stop()


async def test_the_ledger_records_the_saving_of_the_plan_in_use(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The optimiser's forecast is not owed while another plan runs."""
    freezer.move_to("2026-08-08T10:00:00+00:00")
    stub = _StubCoordinator(hass)
    tracker = RealisedTracker(stub, "entry_plan", [ENTITY_ID])
    await tracker.async_start()
    stub.data = {
        "plan_date": "2026-08-08",
        "forecast_saving_eur": 0.50,
        "actuated_saving_eur": 0.05,
    }
    stub.listeners[0]()
    assert tracker.ledger.forecast_daily == {"2026-08-08": 0.05}
    tracker.async_stop()


async def test_a_chatty_sensor_does_not_write_the_disk_every_second(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A power sensor reports every second; the flash card should not."""
    freezer.move_to("2026-08-08T10:00:01+00:00")
    _set_power(hass, 100.0)
    tracker = RealisedTracker(_StubCoordinator(hass), "entry_chatty", [ENTITY_ID])
    await tracker.async_start()
    writes = 0
    real_save = Store.async_save

    async def counting(store: Store, data: Any) -> None:
        nonlocal writes
        writes += 1
        await real_save(store, data)

    with patch.object(Store, "async_save", counting):
        for second in range(50):
            freezer.tick(1)
            _set_power(hass, 101.0 + second)
            await hass.async_block_till_done()
        assert writes == 0
        tracker.async_stop()  # nothing booked is lost on the way out
        await hass.async_block_till_done()
        assert writes == 1

    again = RealisedTracker(_StubCoordinator(hass), "entry_chatty", [ENTITY_ID])
    await again.async_start()
    assert again.state.discharged_kwh == pytest.approx(tracker.state.discharged_kwh)
    assert again.state.discharged_kwh > 0
    again.async_stop()


async def test_the_last_minutes_before_midnight_belong_to_the_closing_day(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The midnight tick books what ran up to it, and only then turns the day."""
    # The bare hass fixture runs in US/Pacific: 06:55 UTC = 23:55 local.
    freezer.move_to("2026-08-09T06:55:00+00:00")
    _set_power(hass, 6000.0)
    tracker = RealisedTracker(_StubCoordinator(hass), "midnight", [ENTITY_ID])
    await tracker.async_start()
    await _run_to(hass, freezer, 5)

    assert tracker.state.day == "2026-08-09"
    assert tracker.state.discharged_kwh == 0.0
    # 0.5 kWh at 0.30, less 0.020 of wear on each kWh.
    assert tracker.ledger.realised_daily == {
        "2026-08-08": pytest.approx(0.5 * (0.30 - 0.020))
    }
    tracker.async_stop()
