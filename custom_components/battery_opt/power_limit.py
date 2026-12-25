"""
Power-limit controller (ADR-0013).

Keeps grid import at or under an owner-chosen limit. Above it the
battery covers ONLY the excess, through the firmware's anti-feed with a
discharge cap. Below it the plan decides: a planned charge uses the
spare power, a planned hold rests. A planned discharge is left alone: it
already covers the whole house.

The controller only decides. The executor applies the decision, so one
component owns every battery transition.

One quantity drives both directions: the highest house load of the
last minute (house_load.py). Support therefore rises at once and falls
slowly, and charging falls at once and rises slowly.

The cap's register may be flash-backed and wear out, so the cap moves
in coarse steps and falls only after `CAP_RELEASE_S` of lower load. A
cap above the excess costs some battery energy, never the limit.

Without readings nothing says what the house uses, so nothing charges:
the battery is left as it is for `BLIND_GRACE_S`, then rests.

HA-free like the executor and the driver: readings are pushed in and
the clock is injected.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .const import DEFAULT_POWER_LIMIT_W
from .house_load import HouseLoad

if TYPE_CHECKING:
    from collections.abc import Callable

    from .driver import BatteryState

# The meter's. A silent battery sensor is no fault by itself: it may
# report only when its value changes (see house_load.py).
SENSOR_TIMEOUT_S = 120.0
# How far a silent reading may sit outside what was commanded.
_COMMAND_TOLERANCE_W = 100.0
MIN_CHARGE_W = 100.0
_POWER_STEP_W = 50.0  # marstek_modbus number entities step in 50 W
CAP_STEP_W = 250.0
# Until the cap falls, the battery gives more than the excess. Ten
# minutes wasted 1.8 kWh in 3.5 h of close peaks (owner 2026-12-25).
CAP_RELEASE_S = 120.0
# How long the battery is left as it is without readings. The meter came
# back 25 s after the battery on the owner's restart of 2026-12-25.
BLIND_GRACE_S = 120.0


@dataclass(frozen=True)
class PowerSample:
    """One reading of the meter and the fleet; times are monotonic."""

    grid_import_w: float | None
    battery_charge_w: float | None  # charge-positive, summed over units
    grid_read_at: float
    battery_read_at: float  # the OLDEST unit's reading


@dataclass(frozen=True)
class LimitDecision:
    """
    What the battery should do; `power_w` is the charge or the cap.

    "keep" sends nothing: there are no readings to decide on.
    """

    state: BatteryState | Literal["keep"]
    power_w: float = 0.0


class PowerLimiter:
    """Turns power readings into battery decisions around the limit."""

    def __init__(
        self,
        clock: Callable[[], float],
        notify: Callable[[str], None] | None = None,
        *,
        p_max_w: float,
    ) -> None:
        """Bind the clock and the fleet's total device limit."""
        self._clock = clock
        self._notify = notify or (lambda _message: None)
        self._p_max_w = p_max_w
        self.enabled = False
        self.limit_w = DEFAULT_POWER_LIMIT_W
        self.fallback = False
        self.support_w = 0.0
        self.shortfall_w = 0.0
        self._load = HouseLoad()
        # Falling peaks of the last CAP_RELEASE_S, the highest first.
        self._cap_peaks: deque[tuple[float, float]] = deque()
        self._last_command: tuple[float, float] | None = None
        self._blind_since: float | None = None

    @property
    def p_max_w(self) -> float:
        """The cap that means "no cap": the fleet's device limit."""
        return self._p_max_w

    @property
    def house_load_w(self) -> float | None:
        """The recent peak house load the decisions are based on."""
        return self._load.peak_w

    def mark_command(self, net_charge_w: float) -> None:
        """Record what the battery was just told (charge-positive)."""
        self._last_command = (self._clock(), net_charge_w)
        self._load.mark_command(*self._last_command)

    def observe(self, sample: PowerSample) -> None:
        """Take in a reading; note when sensors are missing or implausible."""
        now = self._clock()
        if (
            sample.grid_import_w is None
            or sample.battery_charge_w is None
            or now - sample.grid_read_at > SENSOR_TIMEOUT_S
            or self._battery_ignores_command(sample, now)
        ):
            self._lose_sensors(now)
            return
        self.fallback = False
        self._blind_since = None
        load_w = self._load.observe(
            now,
            sample.grid_import_w,
            sample.battery_charge_w,
            sample.battery_read_at,
            limit_w=self.limit_w,
        )
        while self._cap_peaks and self._cap_peaks[-1][1] <= load_w:
            self._cap_peaks.pop()
        self._cap_peaks.append((now, load_w))
        while self._cap_peaks[0][0] < now - CAP_RELEASE_S:
            self._cap_peaks.popleft()
        self.support_w = max(0.0, -sample.battery_charge_w)
        if self._load.settled:
            self.shortfall_w = max(0.0, sample.grid_import_w - self.limit_w)

    def _battery_ignores_command(self, sample: PowerSample, now: float) -> bool:
        """
        Whether a silent battery reading contradicts the last command.

        Between zero and the command is always plausible: a full or
        empty battery refuses, and anti-feed only follows the house.
        """
        if self._last_command is None or sample.battery_charge_w is None:
            return False
        commanded_at, watts = self._last_command
        if (
            sample.battery_read_at >= commanded_at
            or now - commanded_at <= SENSOR_TIMEOUT_S
        ):
            return False
        low = min(0.0, watts) - _COMMAND_TOLERANCE_W
        high = max(0.0, watts) + _COMMAND_TOLERANCE_W
        return not low <= sample.battery_charge_w <= high

    def _lose_sensors(self, now: float) -> None:
        self._load.clear()
        if self._blind_since is None:
            self._blind_since = now
        self.support_w = 0.0
        self.shortfall_w = 0.0
        if not self.enabled:
            self.fallback = False
        elif not self.fallback:
            self._notify(
                "battery_opt: power limit suspended, the grid or battery "
                "power sensor is not reporting; the battery will not charge "
                "until it does"
            )
            self.fallback = True

    def decide(self, planned: BatteryState) -> LimitDecision | None:
        """Return the battery's orders, or None to run the plan as is."""
        if not self.enabled:
            return None
        house_w = self.house_load_w
        if house_w is None:
            return self._decide_blind(planned)
        if planned == "discharge":
            return LimitDecision("discharge", self._p_max_w)
        spare_w = self.limit_w - house_w
        if spare_w < 0:
            excess_w = self._cap_peaks[0][1] - self.limit_w
            cap_w = math.ceil(excess_w / CAP_STEP_W) * CAP_STEP_W
            return LimitDecision("discharge", min(self._p_max_w, cap_w))
        charge_w = min(self._p_max_w, spare_w // _POWER_STEP_W * _POWER_STEP_W)
        # Owner 2026-12-24: refill in the plan's cheap period, not right
        # after a peak at whatever the price is.
        if planned != "charge" or charge_w < MIN_CHARGE_W:
            return LimitDecision("hold")
        return LimitDecision("charge", charge_w)

    def _decide_blind(self, planned: BatteryState) -> LimitDecision | None:
        """
        Decide without knowing the house load.

        A planned charge could breach the limit, and a rest could end
        support the house still needs. A planned discharge covers the
        whole house, so it runs.
        """
        if planned == "discharge":
            return None
        since = self._blind_since
        if since is None or self._clock() - since <= BLIND_GRACE_S:
            return LimitDecision("keep")
        return LimitDecision("hold")
