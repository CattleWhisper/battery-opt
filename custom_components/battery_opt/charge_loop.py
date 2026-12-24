"""
Charge-power control loop (ADR-0007, Task 15).

The plan carries states only; while the state machine is in CHARGE
this loop owns the `set_charge_power` setpoint, continuously driving
it to the highest value that keeps measured total grid import under
the contracted-power ceiling:

    other_load = measured_grid_import_w - battery_charge_w
    setpoint   = clamp(P_USABLE_W - other_load, 0, 2500)   # 50 W floor

Invariant #2 enforced against MEASUREMENT — the charge-side symmetric
of delegating zero-export to the firmware's anti-feed (ADR-0006).

HA-free like the executor and driver: the meter-event wiring lives in
the integration __init__, time is injected (monotonic seconds), and
tests drive `on_update()` directly. Failure policy: setpoint writes
share the driver's three-strike counter (a failing Modbus is a real
health signal). The loop never raises: repeated failures go to
`on_unavailable`, which latches the executor's health off.

The battery sensor lags the meter by up to its polling period, so the
load comes from `HouseLoad`, not from the plain difference: after a
cut, that difference would read as new headroom and breach the ceiling.

Fail safe (spec §8): either sensor unavailable, or the meter silent
for METER_TIMEOUT_S → fall back to the
conservative static 2000 W (the value proven safe under the old
static-margin regime), flagged via `fallback`; sensor recovery resumes
the loop automatically.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .driver import DriverError, DriverUnavailableError
from .house_load import HouseLoad

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .driver import BatteryDriver

P_DEVICE_MAX_W = 2500.0  # Venus E 3.0 charge limit (owner, 2026-08-07)
P_USABLE_W = 4400.0  # contracted 4.6 kVA minus the standing 200 W margin
CHARGE_FALLBACK_W = 2000.0  # proven-safe static value when sensors drop out
DEADBAND_W = 100.0  # meter noise must not chatter the register
MIN_WRITE_INTERVAL_S = 5.0
# A meter silent for this long is treated as lost (the power limiter's
# SENSOR_TIMEOUT_S, for the same reason).
METER_TIMEOUT_S = 120.0
_POWER_STEP_W = 50.0  # marstek_modbus number entities step in 50 W


def charge_setpoint_w(
    grid_import_w: float,
    battery_charge_w: float,
    *,
    p_usable_w: float = P_USABLE_W,
    p_max_w: float = P_DEVICE_MAX_W,
) -> float:
    """
    Compute the highest charge power under the contracted ceiling.

    Floored DOWN to the 50 W register step — rounding up could breach
    the margin (C-3).
    """
    other_load = grid_import_w - battery_charge_w
    target = min(p_max_w, max(0.0, p_usable_w - other_load))
    return int(target // _POWER_STEP_W) * _POWER_STEP_W


class ChargePowerLoop:
    """Drives the charge setpoint from grid-import measurements."""

    def __init__(  # noqa: PLR0913 - one wiring surface, keyword hooks
        self,
        driver: BatteryDriver,
        get_inputs: Callable[[], tuple[float | None, float | None, float]],
        is_charging: Callable[[], bool],
        *,
        p_max_w: float = P_DEVICE_MAX_W,
        clock: Callable[[], float] | None = None,
        on_unavailable: Callable[[DriverUnavailableError], None] | None = None,
        on_recovered: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """
        Wire the driver and the measurement/state sources.

        `get_inputs` returns (grid_import_w, battery_charge_w,
        battery_age_s): a power is None when its sensor is unavailable,
        and the age says how old the battery reading is — for a fleet
        (ADR-0009) the SUM over every unit and the OLDEST reading.
        `is_charging` reports whether the state machine is currently in
        CHARGE. `p_max_w` is the fleet's total device ceiling (N x unit
        max); the loop computes TOTALS only — the FleetDriver splits
        them in capacity-proportional shares. `clock` (monotonic) times
        the end of a write, which takes seconds. `on_unavailable` hears
        of repeated write failures and `on_recovered` of the first
        success after them.
        """
        self._driver = driver
        self._get_inputs = get_inputs
        self._is_charging = is_charging
        self._p_max_w = p_max_w
        self._clock = clock
        self._on_unavailable = on_unavailable
        self._on_recovered = on_recovered
        self._load = HouseLoad()
        self._writing = False
        self._unavailable = False
        self._last_written_w: float | None = None
        self._last_write_monotonic: float | None = None
        self.fallback = False
        # Manual override (switch.battery_opt_charge_loop_actuation):
        # False = keep computing (fallback flag stays live), skip the
        # setpoint writes.
        self.actuation_enabled = True

    @property
    def last_setpoint_w(self) -> float | None:
        """The last setpoint written this CHARGE window, if any."""
        return self._last_written_w

    def entry_setpoint_w(self, now: float) -> float:
        """
        Return the setpoint the executor writes on CHARGE entry.

        The loop's current computed value when both sensors read, the
        conservative fallback otherwise. The caller (executor) hands
        it to the driver inside the transition sequence; `mark_written`
        must follow so the loop's deadband baseline matches reality.
        """
        target = self._compute(now)
        if target is None:
            target = CHARGE_FALLBACK_W
        self._load.mark_command(now, target)
        return target

    def mark_written(self, watts: float, now: float) -> None:
        """Record a setpoint that has landed on the battery."""
        self._last_written_w = watts
        self._last_write_monotonic = now
        self._load.mark_command(now, watts)

    def _compute(self, now: float) -> float | None:
        grid_import_w, battery_charge_w, battery_age_s = self._get_inputs()
        if grid_import_w is None or battery_charge_w is None:
            self.fallback = True
            self._load.clear()
            return None
        self.fallback = False
        self._load.observe(now, grid_import_w, battery_charge_w, now - battery_age_s)
        # The recent PEAK load: the setpoint falls at once and rises
        # after a minute, and a lagging battery sensor cannot raise it.
        return charge_setpoint_w(self._load.peak_w, 0.0, p_max_w=self._p_max_w)

    def _due(self, target: float, now: float) -> bool:
        """Whether `target` is worth a write now: deadband and rate limit."""
        if self._last_written_w is None or self._last_write_monotonic is None:
            return True
        return (
            abs(target - self._last_written_w) >= DEADBAND_W
            and now - self._last_write_monotonic >= MIN_WRITE_INTERVAL_S
        )

    async def on_update(self, now: float) -> None:
        """
        Recompute on a meter update; write when it matters.

        `now` is monotonic seconds (injected for testability). Every
        update feeds the load estimate. Writes are skipped outside
        CHARGE, under the manual override, while another write is still
        running, inside the deadband, or before the minimum interval
        since the last write has passed.
        """
        target = self._compute(now)
        if not self._is_charging() or not self.actuation_enabled:
            # The next CHARGE entry, or re-enabling, starts from a
            # fresh baseline and writes at once.
            self._last_written_w = None
            self._last_write_monotonic = None
            return
        if target is None:
            target = CHARGE_FALLBACK_W
        if self._writing or not self._due(target, now):
            return
        self._writing = True
        # Pending from the start: the battery follows before the write
        # returns, and the meter shows it.
        self._load.mark_command(now, target)
        try:
            await self._driver.set_charge_power(target)
        except DriverUnavailableError as err:
            self._unavailable = True
            if self._on_unavailable is not None:
                self._on_unavailable(err)
            return
        except DriverError:
            # A single failure. The value is not recorded, so the next
            # event retries.
            return
        finally:
            self._writing = False
        self.mark_written(target, now if self._clock is None else self._clock())
        if self._unavailable:
            self._unavailable = False
            if self._on_recovered is not None:
                await self._on_recovered()
