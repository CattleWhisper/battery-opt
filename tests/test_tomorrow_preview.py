"""
Tests for the D+1 preview (plan Task 10 comfort, decision 9).

Once D+1's own Lisbon day builds, tomorrow's segments join the
multi-day `prices` list on `sensor.battery_opt_current_price` and the
`schedule` list on `sensor.battery_opt_plan` (seeded at the reserve
floor rather than chained from today's not-yet-executed plan).
Published only when market date D+1 is available at all —
structurally always tail-padded, since market date D+2 is never
published this far ahead.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.core import ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.battery_opt.const import (
    CONF_CAPACITY_KWH,
    CONF_PLAN_WEAR,
    CONF_RESERVE_FLOOR_PCT,
    CONF_WEAR_COST,
    DOMAIN,
)
from custom_components.battery_opt.core.calendar import quarters_in_day
from tests.omie_stub import market_day_rows

if TYPE_CHECKING:
    from freezegun.api import FrozenDateTimeFactory
    from homeassistant.core import HomeAssistant

PARAMETERS = {
    CONF_CAPACITY_KWH: 5.0,
    CONF_RESERVE_FLOOR_PCT: 27.0,
    CONF_WEAR_COST: 0.020,
    CONF_PLAN_WEAR: 0.0467,
}

_OMIE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("date"): cv.date,
        vol.Required("countries", default=["es", "pt"]): vol.All(
            cv.ensure_list, [vol.In(["es", "pt"])]
        ),
    }
)


def _register_core_omie_service(hass: HomeAssistant, days_available: int) -> None:
    """
    Stub HA core's omie.get_prices_for_date service.

    `days_available` market dates from today are served; requesting
    beyond that raises, exactly like the real integration before a
    date is published — used here to control whether D+2 "exists".
    """
    first_served = dt_util.now().date()

    async def handler(call: ServiceCall) -> dict:
        market_date = call.data["date"]
        if (market_date - first_served).days >= days_available:
            from homeassistant.exceptions import ServiceValidationError  # noqa: PLC0415

            msg = "data_not_available"
            raise ServiceValidationError(msg)
        return {"pt": market_day_rows(market_date)}

    hass.services.async_register(
        "omie",
        "get_prices_for_date",
        handler,
        schema=_OMIE_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def test_tomorrow_preview_published_when_d_plus_1_is_available(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """
    Market date D+1 published (D+2 is not, as always) -> preview builds.

    This is the normal daily case: by the time the 13:45 fetch runs,
    OMIE has published D+1 (tomorrow relative to today), which is
    exactly what tomorrow's OWN Lisbon day needs as ITS "D".

    Frozen mid-week: tomorrow (a Thursday) has ponta, so the greedy
    provably plans actions for it — without this, a real-world weekend
    tomorrow has no ponta, legitimately plans nothing, and the
    schedule assertion below would flake by calendar date.
    """
    freezer.move_to("2026-01-14T12:00:00+00:00")
    _register_core_omie_service(hass, days_available=2)  # today, today+1
    entry = MockConfigEntry(domain=DOMAIN, data=dict(PARAMETERS))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    assert coordinator.data["tomorrow_prices_eur_kwh"] is not None
    assert len(coordinator.data["tomorrow_prices_eur_kwh"]) == 96
    # Structurally always tail-padded: D+2 never exists this far ahead.
    assert coordinator.data["tomorrow_prices_padded"] is True
    assert coordinator.data["tomorrow_charge_w"] is not None
    assert coordinator.data["tomorrow_discharge_w"] is not None
    assert len(coordinator.data["tomorrow_charge_w"]) == 96

    price_state = hass.states.get("sensor.battery_opt_current_price")
    tomorrow = dt_util.now().date() + timedelta(days=1)
    tomorrow_segments = [
        s
        for s in price_state.attributes["prices"]
        if str(s["start"]).startswith(tomorrow.isoformat())
    ]
    assert tomorrow_segments  # tomorrow joined the multi-day list
    assert price_state.attributes["tomorrow_prices_padded"] is True
    # A flat OMIE spot still varies by TAR period once delivered, so
    # the greedy cycles — and tomorrow's actions join the same list.
    plan_state = hass.states.get("sensor.battery_opt_plan")
    schedule = plan_state.attributes["schedule"]
    assert any(str(s["start"]).startswith(tomorrow.isoformat()) for s in schedule)
    # The static baseline spans tomorrow too (winter static charges the
    # vazio night), so the comparison graph covers the full 48 h.
    static_schedule = plan_state.attributes["static_schedule"]
    assert any(
        str(s["start"]).startswith(tomorrow.isoformat()) for s in static_schedule
    )
    # Both SoC trajectories extend across the 48 h as well: today's 97
    # boundaries plus tomorrow's 96 (the midnight boundary deduped).
    soc_state = hass.states.get("sensor.battery_opt_soc_forecast")
    assert len(soc_state.attributes["greedy_trajectory_pct"]) == 193
    assert len(soc_state.attributes["static_trajectory_pct"]) == 193


async def test_tomorrow_preview_absent_when_d_plus_1_not_yet_published(
    hass: HomeAssistant,
) -> None:
    """Only today's own market date exists -> no tomorrow preview yet."""
    _register_core_omie_service(hass, days_available=1)  # today only
    entry = MockConfigEntry(domain=DOMAIN, data=dict(PARAMETERS))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    # Today itself is padded (no D+1 for today's tail either), but
    # tomorrow cannot build at all: it has zero data for its own "D".
    assert coordinator.data["tomorrow_prices_eur_kwh"] is None
    assert coordinator.data["tomorrow_charge_w"] is None
    assert coordinator.data["tomorrow_discharge_w"] is None

    price_state = hass.states.get("sensor.battery_opt_current_price")
    tomorrow = dt_util.now().date() + timedelta(days=1)
    assert not any(
        str(s["start"]).startswith(tomorrow.isoformat())
        for s in price_state.attributes["prices"]
    )
    assert price_state.attributes["tomorrow_prices_padded"] is None
    # Without the preview the SoC trajectories stay today-only.
    soc_state = hass.states.get("sensor.battery_opt_soc_forecast")
    boundaries = quarters_in_day(dt_util.now().date()) + 1  # 97 but on DST days
    assert len(soc_state.attributes["greedy_trajectory_pct"]) == boundaries
    assert len(soc_state.attributes["static_trajectory_pct"]) == boundaries


async def test_tomorrow_preview_absent_without_omie(hass: HomeAssistant) -> None:
    """No OMIE service at all -> no tomorrow preview, no crash."""
    entry = MockConfigEntry(domain=DOMAIN, data=dict(PARAMETERS))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    assert coordinator.data["tomorrow_prices_eur_kwh"] is None
    assert coordinator.data["tomorrow_charge_w"] is None


async def test_tomorrow_preview_survives_a_floor_with_more_decimals(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """
    Today's planned end is published rounded; the seed must not be.

    27% of 5.12 kWh is 1.3824: rounded to 1.382 it sits under the
    floor, and a plan seeded there fails validation.
    """
    freezer.move_to("2026-01-14T12:00:00+00:00")
    _register_core_omie_service(hass, days_available=2)
    entry = MockConfigEntry(domain=DOMAIN, data={**PARAMETERS, CONF_CAPACITY_KWH: 5.12})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    data = entry.runtime_data.coordinator.data
    assert data["fallback"] is None
    assert data["tomorrow_charge_w"] is not None
    assert data["tomorrow_plan_soc_kwh"] is not None
