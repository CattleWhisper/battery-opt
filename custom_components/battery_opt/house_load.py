"""
House load behind the meter, robust to a lagging battery sensor.

    house load = grid import - battery charge

The meter reports every few seconds, the battery much more slowly. Right
after an order the meter already shows the battery's new power and the
battery sensor does not, so the plain difference is wrong by the whole
change. Until a reading can reflect an order, the load is taken at its
LOWER bound, and `peak_w` (the highest load of the last `RELEASE_S`)
keeps the last trustworthy value in the meantime.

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


class HouseLoad:
    """Tracks the recent peak house load across battery orders."""

    def __init__(self) -> None:
        """Start with no readings and no orders."""
        self._loads: deque[tuple[float, float]] = deque()
        self._commands: deque[tuple[float, float]] = deque()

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

    def observe(
        self, now: float, grid_w: float, charge_w: float, battery_read_at: float
    ) -> float:
        """Take in a reading and return the load it stands for."""
        settled_at = max(battery_read_at, now - SETTLE_S) - RAMP_S
        while self._commands and self._commands[0][0] <= settled_at:
            self._commands.popleft()
        charge_w = max(charge_w, *(watts for _, watts in self._commands), -math.inf)
        load_w = grid_w - charge_w
        self._loads.append((now, load_w))
        while self._loads[0][0] < now - RELEASE_S:
            self._loads.popleft()
        return load_w

    def clear(self) -> None:
        """Forget the readings; orders still pending stay pending."""
        self._loads.clear()
