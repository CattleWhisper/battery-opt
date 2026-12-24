"""
The power limit's value in watts (ADR-0013).

number.battery_opt_power_limit is the exact grid import the power-limit
mode holds: no margin is added. It takes effect immediately and is
restored across restarts. Present only when the mode itself is.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.util import dt as dt_util

from .entity import device_info_for

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from . import BatteryOptConfigEntry
    from .executor import BatteryOptExecutor
    from .power_limit import PowerLimiter


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - HA-required signature
    entry: BatteryOptConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the limit when the power-limit mode is available."""
    runtime = entry.runtime_data
    if runtime.power_limiter is not None and runtime.executor is not None:
        async_add_entities(
            [PowerLimitNumber(entry.entry_id, runtime.power_limiter, runtime.executor)]
        )


class PowerLimitNumber(RestoreNumber):
    """The most the house may draw from the grid."""

    _attr_has_entity_name = True
    _attr_name = "Power limit"
    _attr_icon = "mdi:transmission-tower-import"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_native_min_value = 500.0
    _attr_native_max_value = 20700.0  # the largest BTN contract
    _attr_native_step = 50.0

    def __init__(
        self, entry_id: str, limiter: PowerLimiter, executor: BatteryOptExecutor
    ) -> None:
        """Bind to the limiter that owns the value."""
        self._attr_unique_id = f"{entry_id}_power_limit"
        self._attr_device_info = device_info_for(entry_id)
        self._limiter = limiter
        self._executor = executor

    @property
    def native_value(self) -> float:
        """The limit in force."""
        return self._limiter.limit_w

    async def async_added_to_hass(self) -> None:
        """Restore the last value."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._limiter.limit_w = last.native_value

    async def async_set_native_value(self, value: float) -> None:
        """Change the limit and act on it now."""
        self._limiter.limit_w = value
        self.async_write_ha_state()
        if self._limiter.enabled:
            await self._executor.tick(dt_util.now())
