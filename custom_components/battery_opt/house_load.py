"""
House load behind the meter, robust to a lagging battery sensor.

    house load = grid import - battery charge

The meter reports every few seconds, the battery much more slowly. Right
after an order the meter already shows the battery's new power and the
battery sensor does not, so the plain difference is wrong by the whole
change. Until a reading can reflect an order, the load is taken at its
LOWER bound, and `peak_w` (the highest load of the last `RELEASE_S`)
keeps the last trustworthy value in the meantime.

A full battery refuses its charge order, and every adjustment of that
order would hide as much house load again. The power limiter keeps the
battery's charge under its limit, so a meter ABOVE it while the battery
refuses is house load: the refused orders then stop counting.

HA-free; the callers pass monotonic times. Shared by the charge-power
loop (ADR-0007) and the power limiter (ADR-0013).
"""

from __future__ import annotations

import math
from collections import deque

RELEASE_S = 60.0
# How long the battery takes to follow a command, before a reading of
# its power can be trusted to include it.
RAMP_S = 5.0
# A battery sensor may report only when its value changes (template
# sensors do). This long after a command, an unchanged reading is taken
# as the battery's real response.
SETTLE_S = 30.0
# A settled reading this small means a charge order was refused.
_IDLE_W = 50.0


class HouseLoad:
    """Tracks the recent peak house load across battery orders."""

    def __init__(self) -> None:
        """Start with no readings and no orders."""
        self._loads: deque[tuple[float, float]] = deque()
        self._commands: deque[tuple[float, float]] = deque()
        self._ordered_w = 0.0
        self._refusing = False

    @property
    def peak_w(self) -> float | None:
        """The highest load of the last `RELEASE_S`; None without readings."""
        return max((load for _, load in self._loads), default=None)

    @property
    def settled(self) -> bool:
        """Whether the last reading reflects every order given."""
        return not self._commands

    def mark_command(self, now: float, net_charge_w: float) -> None:
        """Record what the battery was told (charge-positive)."""
        self._commands.append((now, net_charge_w))
        self._ordered_w = net_charge_w

    def observe(
        self,
        now: float,
        grid_w: float,
        charge_w: float,
        battery_read_at: float,
        *,
        limit_w: float = math.inf,
    ) -> float:
        """
        Take in a reading and return the load it stands for.

        `limit_w` is the import the caller keeps the battery's own
        charge under, if it does.
        """
        settled_at = max(battery_read_at, now - SETTLE_S) - RAMP_S
        while self._commands and self._commands[0][0] <= settled_at:
            self._commands.popleft()
        if charge_w > _IDLE_W:
            self._refusing = False
        elif self.settled:
            self._refusing = self._ordered_w > 0
        if self._refusing and grid_w > limit_w:
            self._commands.clear()
        charge_w = max(charge_w, *(watts for _, watts in self._commands), -math.inf)
        load_w = grid_w - charge_w
        self._loads.append((now, load_w))
        while self._loads[0][0] < now - RELEASE_S:
            self._loads.popleft()
        return load_w

    def clear(self) -> None:
        """Forget the readings; orders still pending stay pending."""
        self._loads.clear()
