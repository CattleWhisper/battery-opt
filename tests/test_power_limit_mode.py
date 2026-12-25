"""
Power-limit mode end to end (ADR-0013): entities, meter events, writes.

`test_power_limit.py` proves the decisions; this proves a meter reading
reaches the battery's entities, and that the mode is offered only when
its sensors and the anti-feed cap are configured.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.battery_opt.const import DOMAIN

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant, ServiceCall

SWITCH = "switch.battery_opt_power_limit_mode"
LIMIT = "number.battery_opt_power_limit"
SUPPORT = "sensor.battery_opt_power_limit_support"
WRITES = "sensor.battery_opt_discharge_cap_writes_today"
CAP = "number.marstek_max_discharge_power"
# Lisbon == UTC in January.
WINTER_THURSDAY = "2026-01-15T08:00:00+00:00"

DATA = {
    "capacity_kwh": 5.0,
    "reserve_floor_pct": 27.0,
    "wear_cost_eur_kwh": 0.020,
    "plan_wear_eur_kwh": 0.0467,
    # Fixa needs no OMIE stub; simples forces UPS mode, so the plan can
    # never discharge and any discharge below is the limiter's.
    "tariff_pricing": "fixa",
    "tariff_option": "simples",
    "tariff_cycle": "semanal",
    "price_simples": 0.1086,
    "fixed_eur_day": 0.3,
    "grid_power_sensor": "sensor.grid_power",
}
BATTERY = {
    "capacity_kwh": 5.0,
    "self_discharge_w": 19.0,
    "mode_select": "select.marstek_force_mode",
    "charge_power_number": "number.marstek_set_charge_power",
    "rs485_switch": "switch.marstek_rs485",
    "work_mode_select": "select.marstek_work_mode",
    "max_discharge_power_number": CAP,
    "battery_power_sensor": "sensor.marstek_power",
}


async def _setup(
    hass: HomeAssistant, missing: str | None = None, *, meter: str = "500"
) -> MockConfigEntry:
    """Load a current-schema entry with one battery subentry."""
    await hass.config.async_set_time_zone("Europe/Lisbon")
    hass.states.async_set("sensor.grid_power", meter)
    hass.states.async_set("sensor.marstek_power", "0")
    hass.states.async_set(CAP, "2500")
    for key in (
        "mode_select",
        "charge_power_number",
        "rs485_switch",
        "work_mode_select",
    ):
        hass.states.async_set(BATTERY[key], "unknown")
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={k: v for k, v in DATA.items() if k != missing},
        subentries_data=[
            ConfigSubentryData(
                data={k: v for k, v in BATTERY.items() if k != missing},
                subentry_type="battery",
                title="Battery",
                unique_id=None,
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _enabled_at_3_kw(entry: MockConfigEntry) -> None:
    """Enable without the service call, which the mocks below replace."""
    limiter = entry.runtime_data.power_limiter
    limiter.limit_w = 3000.0
    limiter.enabled = True


def _values(calls: list[ServiceCall], entity_id: str) -> list[float]:
    return [c.data["value"] for c in calls if c.data["entity_id"] == entity_id]


async def test_the_meter_drives_support_and_charging(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """4.3 kW at a 3 kW limit caps anti-feed at 1.5 kW; 1 kW charges."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    _enabled_at_3_kw(entry)
    numbers = async_mock_service(hass, "number", "set_value")
    selects = async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")

    hass.states.async_set("sensor.grid_power", "1000")
    await hass.async_block_till_done()
    assert _values(numbers, "number.marstek_set_charge_power")[-1] == 2000.0
    assert selects[-1].data["option"] == "charge"

    # The battery's own 2 kW is not house load.
    hass.states.async_set("sensor.marstek_power", "-2000")
    hass.states.async_set("sensor.grid_power", "6300")
    await hass.async_block_till_done()
    assert _values(numbers, CAP) == [1500.0]
    assert selects[-1].data["option"] == "anti_feed"
    assert entry.runtime_data.executor.last_action == "discharge"


async def test_a_discharging_battery_counts_as_house_load(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """HA sign: +1000 W gives power, so 3.3 kW metered is a 4.3 kW house."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    _enabled_at_3_kw(entry)
    numbers = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("sensor.marstek_power", "1000")
    hass.states.async_set("sensor.grid_power", "3300")
    await hass.async_block_till_done()
    assert _values(numbers, CAP) == [1500.0]
    assert entry.runtime_data.power_limiter.house_load_w == 4300.0


async def test_a_battery_sensor_silent_at_zero_keeps_the_mode_working(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Template sensors do not report an unchanged 0 W (2026-12-24)."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    freezer.tick(600)
    _enabled_at_3_kw(entry)
    numbers = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("sensor.grid_power", "4300")
    await hass.async_block_till_done()
    assert _values(numbers, CAP) == [1500.0]
    assert entry.runtime_data.power_limiter.fallback is False


async def test_the_entities_control_the_limiter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Default 4400 W and off; both entities act on the limiter."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    limiter = entry.runtime_data.power_limiter
    assert hass.states.get(SWITCH).state == "off"
    assert float(hass.states.get(LIMIT).state) == 4400.0
    assert hass.states.get(SUPPORT).attributes["status"] == "off"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": LIMIT, "value": 3000}, blocking=True
    )
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": SWITCH}, blocking=True
    )
    assert (limiter.limit_w, limiter.enabled) == (3000.0, True)
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": SWITCH}, blocking=True
    )
    assert limiter.enabled is False


async def _polled(hass: HomeAssistant, entity_id: str) -> str:
    await async_update_entity(hass, entity_id)
    return hass.states.get(entity_id).state


async def test_cap_writes_are_counted_per_day(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """One write today; midnight starts again from zero."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    _enabled_at_3_kw(entry)
    for domain, service in (
        ("number", "set_value"),
        ("select", "select_option"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
        # The meter is silent until midnight, which the mode reports.
        ("persistent_notification", "create"),
    ):
        async_mock_service(hass, domain, service)
    assert await _polled(hass, WRITES) == "0"
    hass.states.async_set("sensor.grid_power", "4300")
    await hass.async_block_till_done()
    assert await _polled(hass, WRITES) == "1"

    freezer.move_to("2026-01-16T00:00:00+00:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(WRITES).state == "0"


@pytest.mark.parametrize(
    ("last_updated", "expected"),
    [("2026-01-15T07:00:00+00:00", "7"), ("2026-01-14T23:00:00+00:00", "0")],
)
async def test_the_write_count_survives_a_restart_on_the_same_day(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    last_updated: str,
    expected: str,
) -> None:
    """Yesterday's count does not leak into today."""
    freezer.move_to(WINTER_THURSDAY)
    when = datetime.fromisoformat(last_updated)
    mock_restore_cache(hass, [State(WRITES, "7", last_updated=when)])
    await _setup(hass)
    assert hass.states.get(WRITES).state == expected


async def test_a_restart_with_the_mode_on_does_not_touch_the_cap(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Restarting used to lift the cap to 2500 W and lower it again."""
    freezer.move_to(WINTER_THURSDAY)
    mock_restore_cache(hass, [State(SWITCH, "on")])
    entry = await _setup(hass)
    hass.states.async_set(CAP, "1500")
    numbers = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")
    await entry.runtime_data.executor.tick(datetime(2026, 1, 15, 8, 0))
    assert _values(numbers, CAP) == []


async def _seconds_pass(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int
) -> None:
    for _ in range(seconds // 10):
        freezer.tick(10)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("late", ["sensor.grid_power", "sensor.marstek_power"])
async def test_a_restart_during_a_peak_never_charges(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, late: str
) -> None:
    """
    The owner's restart, 2026-12-25: one sensor loads after the other.

    The plan charges all day here. Loading may take minutes, and only
    the time after HA has started counts towards the two minutes.
    """
    freezer.move_to(WINTER_THURSDAY)
    hass.set_state(CoreState.starting)
    mock_restore_cache(hass, [State(SWITCH, "on")])
    entry = await _setup(hass, meter="unavailable")
    # The battery first: the meter's event must not find its old 0 W.
    readings = {"sensor.marstek_power": "2000", "sensor.grid_power": "4700"}
    for entity_id, watts in readings.items():
        hass.states.async_set(entity_id, "unavailable" if entity_id == late else watts)
    async_mock_service(hass, "number", "set_value")
    selects = async_mock_service(hass, "select", "select_option")
    controls = async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    notes = async_mock_service(hass, "persistent_notification", "create")

    # 20 minutes of loading, across a quarter-hour.
    await _seconds_pass(hass, freezer, 1200)
    assert notes == []
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _seconds_pass(hass, freezer, 60)
    assert selects == []
    assert controls == []

    hass.states.async_set(late, readings[late])
    hass.states.async_set("sensor.grid_power", "4710")
    await hass.async_block_till_done()
    assert [c.data["option"] for c in selects] == ["standby", "anti_feed"]
    assert entry.runtime_data.executor.last_action == "discharge"


async def test_support_does_not_wait_for_the_start_to_finish(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Another integration may load for minutes: with readings, act."""
    freezer.move_to(WINTER_THURSDAY)
    hass.set_state(CoreState.starting)
    entry = await _setup(hass)
    _enabled_at_3_kw(entry)
    numbers = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("sensor.grid_power", "4300")
    await hass.async_block_till_done()
    assert _values(numbers, CAP) == [1500.0]
    assert entry.runtime_data.executor.last_action == "discharge"


async def test_a_meter_that_stays_away_ends_in_standby(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Two minutes after the start the battery rests, and is told once."""
    freezer.move_to(WINTER_THURSDAY)
    mock_restore_cache(hass, [State(SWITCH, "on")])
    async_mock_service(hass, "number", "set_value")
    selects = async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")
    notes = async_mock_service(hass, "persistent_notification", "create")
    await _setup(hass, meter="unavailable")
    await _seconds_pass(hass, freezer, 120)
    assert selects == []
    await _seconds_pass(hass, freezer, 1200)
    assert [c.data["option"] for c in selects] == ["standby"]
    assert len(notes) == 1
    assert "will not charge" in notes[0].data["message"]


async def test_the_charge_loop_stays_out_while_a_blind_charge_stops(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Its 2000 W fallback must not land while the stop is on the wire."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    _enabled_at_3_kw(entry)
    numbers = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "persistent_notification", "create")
    options: list[str] = []

    async def select(call: ServiceCall) -> None:
        options.append(call.data["option"])
        if len(options) < 3:  # the stop is the third order
            return
        # Another report from the lost meter while the write runs.
        hass.states.async_set("sensor.grid_power", "unknown")
        for _ in range(20):
            await asyncio.sleep(0)

    hass.services.async_register("select", "select_option", select)
    hass.states.async_set("sensor.grid_power", "1500")
    await hass.async_block_till_done()
    assert options == ["standby", "charge"]
    written = _values(numbers, "number.marstek_set_charge_power")
    assert written == [1500.0]
    hass.states.async_set("sensor.grid_power", "unavailable")
    await hass.async_block_till_done()
    assert options == ["standby", "charge", "standby"]
    assert _values(numbers, "number.marstek_set_charge_power") == written


async def test_the_mode_survives_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A restart must not silently drop the protection."""
    freezer.move_to(WINTER_THURSDAY)
    mock_restore_cache(hass, [State(SWITCH, "on")])
    entry = await _setup(hass)
    assert entry.runtime_data.power_limiter.enabled is True


@pytest.mark.parametrize(
    "missing",
    ["max_discharge_power_number", "battery_power_sensor", "grid_power_sensor"],
)
async def test_the_mode_is_absent_without_its_entities(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, missing: str
) -> None:
    """No half-working switch: every ingredient or nothing."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass, missing)
    assert entry.runtime_data.power_limiter is None
    for entity_id in (SWITCH, LIMIT, SUPPORT, WRITES):
        assert hass.states.get(entity_id) is None


CHARGE_NIGHT = "2026-01-15T03:00:00+00:00"


async def test_a_battery_that_rejects_orders_turns_healthy_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Real services: HA only logged these errors, and nobody noticed."""
    freezer.move_to(WINTER_THURSDAY)
    entry = await _setup(hass)
    notes = async_mock_service(hass, "persistent_notification", "create")

    async def reject(_call: ServiceCall) -> None:
        msg = "modbus write failed"
        raise HomeAssistantError(msg)

    for domain, service in (
        ("number", "set_value"),
        ("select", "select_option"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
    ):
        hass.services.async_register(domain, service, reject)
    executor = entry.runtime_data.executor
    for _ in range(3):
        await executor.tick(dt_util.now())
    await hass.async_block_till_done()
    assert executor.healthy is False
    assert len(notes) == 1
    assert "modbus write failed" in notes[0].data["message"]


async def test_the_charge_loop_obeys_the_executor_switch(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """With actuation off nothing may write, the charge setpoint included."""
    freezer.move_to(CHARGE_NIGHT)
    entry = await _setup(hass)
    numbers = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")
    executor = entry.runtime_data.executor
    # As if a charge had started; the plan itself is not under test.
    executor.last_action = "charge"
    executor.actuation_enabled = False
    hass.states.async_set("sensor.grid_power", "3000")
    await hass.async_block_till_done()
    assert numbers == []
    executor.actuation_enabled = True
    hass.states.async_set("sensor.grid_power", "3100")
    await hass.async_block_till_done()
    assert len(numbers) == 1


async def test_charge_loop_failures_reach_healthy(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Setpoint writes fail three times: the executor says so."""
    freezer.move_to(CHARGE_NIGHT)
    entry = await _setup(hass)
    async_mock_service(hass, "persistent_notification", "create")
    async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_on")

    async def reject(_call: ServiceCall) -> None:
        msg = "modbus write failed"
        raise HomeAssistantError(msg)

    hass.services.async_register("number", "set_value", reject)
    executor = entry.runtime_data.executor
    executor.last_action = "charge"
    executor.healthy = True
    for watts in ("3000", "3100", "3200"):
        hass.states.async_set("sensor.grid_power", watts)
        await hass.async_block_till_done()
    assert executor.healthy is False


async def test_the_limit_value_survives_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A limit set to 3 kW must not come back as the default."""
    freezer.move_to(WINTER_THURSDAY)
    stored = {
        "native_max_value": 6900.0,
        "native_min_value": 500.0,
        "native_step": 50.0,
        "native_unit_of_measurement": "W",
        "native_value": 3000.0,
    }
    mock_restore_cache_with_extra_data(hass, [(State(LIMIT, "3000"), stored)])
    entry = await _setup(hass)
    assert entry.runtime_data.power_limiter.limit_w == 3000.0
    assert float(hass.states.get(LIMIT).state) == 3000.0


@pytest.mark.parametrize(
    ("switch", "target"),
    [("executor_actuation", "executor"), ("charge_loop_actuation", "charge_loop")],
)
async def test_an_actuation_gate_switched_off_stays_off_after_a_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, switch: str, target: str
) -> None:
    """The owner took the battery out of our hands: a restart keeps it so."""
    freezer.move_to(WINTER_THURSDAY)
    entity_id = f"switch.battery_opt_{switch}"
    mock_restore_cache(hass, [State(entity_id, "off")])
    entry = await _setup(hass)
    assert hass.states.get(entity_id).state == "off"
    assert getattr(entry.runtime_data, target).actuation_enabled is False
