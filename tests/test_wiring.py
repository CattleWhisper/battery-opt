"""
The wiring between the plan and the battery, with the real driver.

Unit tests prove each part on its own; these load a real config entry
and look only at what reaches the battery's services, so a timer, flag
or callback left unconnected in `__init__.py` fails here.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.battery_opt.const import DEFAULT_RESERVE_FLOOR_PCT, DOMAIN

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant, ServiceCall

# Lisbon == UTC in January. Winter weekday: charge 00:00, ponta 10:00,
# hold 13:00 on the static plan (dry run, the default).
DAY = "2026-01-15"
CHARGE_AT, PONTA_AT, HOLD_AT = "00:15", "10:00", "13:00"

DATA = {
    "capacity_kwh": 5.0,
    "reserve_floor_pct": 27.0,
    "wear_cost_eur_kwh": 0.020,
    "plan_wear_eur_kwh": 0.0467,
    # Fixa needs no OMIE stub, and tri-horária leaves room to arbitrage.
    "tariff_pricing": "fixa",
    "tariff_option": "tri",
    "tariff_cycle": "semanal",
    "price_vazio": 0.08,
    "price_cheias": 0.15,
    "price_ponta": 0.30,
    "fixed_eur_day": 0.3,
    "grid_power_sensor": "sensor.grid_power",
}


def _battery(n: int = 1, **extra: Any) -> dict[str, Any]:
    return {
        "capacity_kwh": 5.0,
        "self_discharge_w": 19.0,
        "mode_select": f"select.m{n}_mode",
        "charge_power_number": f"number.m{n}_charge_power",
        "rs485_switch": f"switch.m{n}_rs485",
        "work_mode_select": f"select.m{n}_work_mode",
        "max_discharge_power_number": f"number.m{n}_cap",
        "battery_power_sensor": f"sensor.m{n}_power",
        **extra,
    }


class Services:
    """Real services that record, and can be slow."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Start with nothing recorded and no delay."""
        self.hass = hass
        self.calls: list[tuple[str, Any]] = []
        self.slow = False

    async def _handle(self, call: ServiceCall) -> None:
        if self.slow:
            for _ in range(20):  # time is frozen: yield instead of waiting
                await asyncio.sleep(0)
        value = call.data.get("option", call.data.get("value", call.service))
        self.calls.append((call.data["entity_id"], value))

    def register(self) -> None:
        """Take over the battery's services, after the platforms loaded."""
        for domain, service in (
            ("number", "set_value"),
            ("select", "select_option"),
            ("switch", "turn_on"),
            ("switch", "turn_off"),
        ):
            self.hass.services.async_register(domain, service, self._handle)

    def values(self, entity_id: str) -> list[Any]:
        """Everything written to one entity, in order."""
        return [value for entity, value in self.calls if entity == entity_id]


async def _setup(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    at: str,
    *batteries: dict[str, Any],
    **data: Any,
) -> tuple[MockConfigEntry, Services]:
    """Load the integration at `at` with these batteries (one by default)."""
    await hass.config.async_set_time_zone("Europe/Lisbon")
    freezer.move_to(f"{DAY}T{at}:00+00:00")
    batteries = batteries or (_battery(),)
    for battery in batteries:
        for key, entity_id in battery.items():
            if key.endswith(("select", "number", "switch")):
                hass.states.async_set(entity_id, "unknown")
        hass.states.async_set(battery["battery_power_sensor"], "0")
        hass.states.async_set(battery["max_discharge_power_number"], "2500")
    hass.states.async_set("sensor.grid_power", "1000")
    services = Services(hass)
    services.register()
    async_mock_service(hass, "persistent_notification", "create")
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**DATA, **data},
        subentries_data=[
            ConfigSubentryData(
                data=battery, subentry_type="battery", title="Battery", unique_id=None
            )
            for battery in batteries
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    services.register()
    return entry, services


async def _at(hass: HomeAssistant, freezer: FrozenDateTimeFactory, at: str) -> None:
    """Move to a time of day and fire the timers due then."""
    freezer.move_to(f"{DAY}T{at}:00+00:00")
    # A live meter keeps reporting, even an unchanged value.
    hass.states.async_set(
        "sensor.grid_power", hass.states.get("sensor.grid_power").state
    )
    async_fire_time_changed(hass, dt_util.utcnow())
    # HA runs timer callbacks as background tasks.
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_quarter_hour_timer_drives_the_battery(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Nobody presses anything: ponta comes and the battery discharges."""
    _entry, services = await _setup(hass, freezer, "09:50")
    await _at(hass, freezer, PONTA_AT)
    assert services.calls == [
        ("select.m1_mode", "standby"),
        ("switch.m1_rs485", "turn_off"),
        ("select.m1_work_mode", "anti_feed"),
    ]
    assert hass.states.get("binary_sensor.battery_opt_healthy").state == "on"


async def test_ups_mode_stops_the_discharge(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The switch must reach the battery, not only the dashboard."""
    entry, services = await _setup(hass, freezer, "09:50")
    entry.runtime_data.coordinator.ups_mode = True
    await _at(hass, freezer, PONTA_AT)
    assert services.values("select.m1_work_mode") == []
    assert services.values("select.m1_mode") == ["standby"]


async def test_setup_writes_the_soc_cutoffs(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Reserve floor and full charge, where the registers exist."""
    battery = _battery(
        discharge_cutoff_number="number.m1_floor",
        charge_cutoff_number="number.m1_ceiling",
    )
    _entry, services = await _setup(hass, freezer, "09:50", battery)
    assert services.values("number.m1_floor") == [27.0]
    assert services.values("number.m1_ceiling") == [100.0]


async def test_the_charge_entry_and_the_loop_share_one_setpoint(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The loop knows what the entry wrote and does not write it again."""
    entry, services = await _setup(hass, freezer, "00:05")
    hass.states.async_set("sensor.grid_power", "2600")
    await _at(hass, freezer, CHARGE_AT)
    assert services.values("number.m1_charge_power") == [1800.0]
    assert entry.runtime_data.charge_loop.last_setpoint_w == 1800.0
    hass.states.async_set("sensor.grid_power", "2601")
    await hass.async_block_till_done()
    assert services.values("number.m1_charge_power") == [1800.0]


async def test_a_lost_battery_sensor_uses_the_safe_setpoint(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Without it the house load is unknown: 2000 W, flagged."""
    entry, services = await _setup(hass, freezer, "00:05")
    hass.states.async_set("sensor.m1_power", "unavailable")
    await _at(hass, freezer, CHARGE_AT)
    assert services.values("number.m1_charge_power") == [2000.0]
    assert entry.runtime_data.charge_loop.fallback is True


async def test_a_fleet_charges_beyond_one_unit(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Two batteries, 400 W of house: 4000 W, split by capacity."""
    _entry, services = await _setup(
        hass, freezer, "00:05", _battery(1), _battery(2, capacity_kwh=5.0)
    )
    hass.states.async_set("sensor.grid_power", "400")
    await _at(hass, freezer, CHARGE_AT)
    assert services.values("number.m1_charge_power") == [2000.0]
    assert services.values("number.m2_charge_power") == [2000.0]


def _limit_to(entry: MockConfigEntry, watts: float) -> None:
    limiter = entry.runtime_data.power_limiter
    limiter.limit_w = watts
    limiter.enabled = True


async def test_the_limiter_owns_the_setpoint_while_it_charges(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Two controllers on one register would fight: 3400 W room, 2000 W limit."""
    entry, services = await _setup(hass, freezer, "00:05")
    _limit_to(entry, 2000.0)
    await _at(hass, freezer, CHARGE_AT)
    assert entry.runtime_data.executor.limit_charging is True
    for watts in ("1001", "1002", "1003"):
        hass.states.async_set("sensor.grid_power", watts)
        await hass.async_block_till_done()
    written = services.values("number.m1_charge_power")
    assert written
    assert max(written) <= 1000.0


async def test_a_dead_meter_ends_the_support(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """It sends no event: the timer and the reading's age must notice."""
    entry, services = await _setup(hass, freezer, "13:01")
    _limit_to(entry, 3000.0)
    hass.states.async_set("sensor.grid_power", "4300")
    await hass.async_block_till_done()
    assert services.values("select.m1_work_mode") == ["anti_feed"]
    freezer.tick(timedelta(seconds=130))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.power_limiter.fallback is True
    assert services.values("select.m1_mode")[-1] == "standby"


async def test_overlapping_ticks_do_not_mix_their_orders(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A slow battery and two ticks at once: one sequence, not two."""
    entry, services = await _setup(hass, freezer, HOLD_AT)
    services.slow = True
    executor = entry.runtime_data.executor
    await asyncio.gather(*(executor.tick(dt_util.now()) for _ in range(3)))
    assert services.calls == [
        ("switch.m1_rs485", "turn_on"),
        ("select.m1_mode", "standby"),
    ]


async def test_the_measured_soc_seeds_the_actuated_plan(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Each unit against its own capacity, kept across a restart."""
    freezer.move_to(f"{DAY}T00:10:00+00:00")
    hass.states.async_set("sensor.m1_soc", "50")
    hass.states.async_set("sensor.m2_soc", "40")
    entry, _services = await _setup(
        hass,
        freezer,
        "00:10",
        _battery(1, capacity_kwh=5.0, soc_sensor="sensor.m1_soc"),
        _battery(2, capacity_kwh=10.0, soc_sensor="sensor.m2_soc"),
    )
    await _at(hass, freezer, CHARGE_AT)
    trajectory = entry.runtime_data.executor.planned_soc_trajectory()
    assert trajectory[0] == pytest.approx(2.5 + 4.0)

    # A restart in the afternoon: the morning's reading still stands.
    await _at(hass, freezer, "14:00")
    hass.states.async_set("sensor.m1_soc", "99")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    seed = coordinator.measured_start_soc_kwh(datetime(2026, 1, 15).date())
    assert seed == pytest.approx(6.5)


async def test_the_plan_wear_limits_the_cycling(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Checkpoint B's cap: a wear above every spread leaves no discharge."""
    entry, _services = await _setup(hass, freezer, "09:50")
    assert sum(entry.runtime_data.coordinator.data["plan_discharge_w"]) > 0
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "plan_wear_eur_kwh": 0.30}
    )
    await hass.async_block_till_done()
    await entry.runtime_data.coordinator.async_refresh()
    data = entry.runtime_data.coordinator.data
    assert data["fallback"] is None
    assert sum(data["plan_discharge_w"]) == 0


def test_the_default_reserve_floor() -> None:
    """27% is the documented invariant; lowering it is an ask-first item."""
    assert DEFAULT_RESERVE_FLOOR_PCT == 27.0


async def _charging(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, *batteries: dict[str, Any]
) -> tuple[MockConfigEntry, Services]:
    """Load an entry and start its night charge."""
    entry, services = await _setup(hass, freezer, "00:05", *batteries)
    await _at(hass, freezer, CHARGE_AT)
    assert services.values("select.m1_mode") == ["charge"]
    services.calls.clear()
    return entry, services


async def test_unloading_stops_the_charge(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Nothing else would: the battery has no watchdog."""
    entry, services = await _charging(hass, freezer, _battery(1), _battery(2))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # HA does not keep the batteries in a fixed order.
    assert sorted(services.calls) == [
        ("select.m1_mode", "standby"),
        ("select.m2_mode", "standby"),
    ]
    hass.states.async_set("sensor.grid_power", "2600")
    await _at(hass, freezer, "00:30")
    assert len(services.calls) == 2


async def test_a_late_tick_does_not_restart_the_charge(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The timers are only removed after the charge has stopped."""
    entry, services = await _charging(hass, freezer)
    runtime = entry.runtime_data
    services.slow = True
    late = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
    await asyncio.sleep(0)
    # Both have something new to write: the ponta, and a house at 5 kW.
    ponta = datetime.fromisoformat(f"{DAY}T{PONTA_AT}:00+00:00")
    await runtime.executor.tick(ponta)
    assert await late
    await runtime.executor.tick(ponta)
    hass.states.async_set("sensor.grid_power", "5000")
    await runtime.charge_loop.on_update(time.monotonic() + 60)
    assert services.calls == [("select.m1_mode", "standby")]


async def test_a_reload_resumes_the_charge_at_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Saving an option must not cost up to a quarter-hour of charge."""
    entry, services = await _charging(hass, freezer)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert services.values("select.m1_mode") == ["standby", "charge"]


@pytest.mark.parametrize("at", [PONTA_AT, HOLD_AT])
async def test_unloading_leaves_a_battery_that_is_not_charging(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, at: str
) -> None:
    """Anti-feed keeps serving the house by itself."""
    entry, services = await _setup(hass, freezer, "09:50")
    await _at(hass, freezer, at)
    services.calls.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert services.calls == []


async def test_unloading_leaves_the_owners_own_charge(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """With the manual override the battery is not ours to stop."""
    entry, services = await _charging(hass, freezer)
    entry.runtime_data.executor.actuation_enabled = False
    hass.states.async_set("select.m1_mode", "charge")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert services.calls == []


async def test_unloading_stops_a_charge_left_by_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Before the first tick only the battery itself knows it charges."""
    entry, services = await _setup(hass, freezer, "00:05")
    hass.states.async_set("select.m1_mode", "charge")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert services.calls == [("select.m1_mode", "standby")]


@pytest.mark.parametrize(("lost", "other"), [(1, 2), (2, 1)])
async def test_a_charge_that_cannot_be_stopped_is_reported(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, lost: int, other: int
) -> None:
    """The other battery still stops, and the unload is not blocked."""
    entry, services = await _charging(hass, freezer, _battery(1), _battery(2))
    notes = async_mock_service(hass, "persistent_notification", "create")
    hass.states.async_set(f"select.m{lost}_mode", "unavailable")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert services.calls == [(f"select.m{other}_mode", "standby")]
    assert len(notes) == 1
    assert "still be charging" in notes[0].data["message"]


async def test_a_restart_takes_the_charge_back_at_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """No watchdog: a charge left running must not wait for the quarter."""
    hass.set_state(CoreState.starting)
    _entry, services = await _setup(hass, freezer, "00:05")
    assert services.calls == []  # the battery's entities may still be loading
    # The meter loads first. A battery reading of 0 here would look like a
    # 4.6 kW house, and the loop would hold the charge back for a minute.
    hass.states.async_set("sensor.m1_power", "unavailable")
    hass.states.async_set("sensor.grid_power", "4600")  # 2 kW house + 2.6 kW
    hass.states.async_set("sensor.m1_power", "-2500")
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert services.values("select.m1_mode") == ["charge"]
    assert services.values("number.m1_charge_power") == [2300.0]


async def test_a_meter_that_stops_reporting_ends_the_full_power_charge(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A frozen meter sends no events: a timer has to notice it."""
    entry, services = await _charging(hass, freezer)
    assert entry.runtime_data.charge_loop.last_setpoint_w == 2500.0
    for _ in range(13):  # over two minutes of silence
        freezer.tick(10)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
    assert services.values("number.m1_charge_power") == [2000.0]
    assert entry.runtime_data.charge_loop.fallback


async def test_the_soc_forecast_follows_the_real_hours_on_a_dst_day(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hour that repeats in October moves the clock, not the plan."""
    monkeypatch.setattr("tests.test_wiring.DAY", "2026-10-25")
    entry, _ = await _setup(hass, freezer, "00:50")
    # Start the day at the floor: the battery is still filling at quarter
    # 5 (the wall clock's) and full by quarter 9 (the right one).
    coordinator = entry.runtime_data.coordinator
    coordinator._midnight_soc = {"date": "2026-10-25", "soc_kwh": 1.35}  # noqa: SLF001
    entry.runtime_data.executor.plan_day = None  # build the day again
    await _at(hass, freezer, "01:00")  # the second 01:00: two hours in
    trajectory = entry.runtime_data.executor.planned_soc_trajectory()
    assert len(trajectory) == 101
    capacity = coordinator.battery_params.cap_usable_kwh
    right, wrong = (round(trajectory[i] / capacity * 100, 1) for i in (9, 5))
    assert right > wrong + 10.0
    state = hass.states.get("sensor.battery_opt_soc_forecast")
    assert state.attributes["source"] == "executor"
    assert float(state.state) == right
