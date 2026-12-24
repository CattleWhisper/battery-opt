"""
Tests for the power-limit controller (ADR-0013).

Pure logic, like test_charge_loop.py: power_limit.py is HA-free, and a
fake clock stands in for monotonic time.
"""

from __future__ import annotations

from custom_components.battery_opt.power_limit import (
    LimitDecision,
    PowerLimiter,
    PowerSample,
)


class _Rig:
    """A limiter with a hand-cranked clock and fresh readings."""

    def __init__(self, limit_w: float = 3000.0) -> None:
        self.now = 1000.0
        self.notices: list[str] = []
        self.limiter = PowerLimiter(
            clock=lambda: self.now, notify=self.notices.append, p_max_w=2500.0
        )
        self.limiter.limit_w = limit_w
        self.limiter.enabled = True

    def see(
        self, grid_w: float | None, charge_w: float | None = 0.0, *, age: float = 0.0
    ) -> None:
        self.limiter.observe(
            PowerSample(grid_w, charge_w, self.now, self.now - age),
        )


def test_the_owners_example_covers_only_the_excess() -> None:
    """Limit 3 kW, house 4.3 kW: the battery supplies exactly 1.3 kW."""
    rig = _Rig()
    rig.see(4300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1300.0)


def test_below_the_limit_the_spare_power_charges() -> None:
    """The owner's addition: house at 1.2 kW leaves 1.8 kW to charge."""
    rig = _Rig()
    rig.see(1200.0)
    assert rig.limiter.decide("hold") == LimitDecision("charge", 1800.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 1800.0)


def test_rounding_always_favours_the_limit() -> None:
    """Support rounds up and charging rounds down to the 50 W step."""
    rig = _Rig()
    rig.see(4310.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1350.0)
    rig = _Rig()
    rig.see(1210.0)
    assert rig.limiter.decide("hold") == LimitDecision("charge", 1750.0)


def test_a_sliver_of_spare_power_holds() -> None:
    """Under 100 W of room, and exactly at the limit, the battery rests."""
    for house_w in (2950.0, 3000.0):
        rig = _Rig()
        rig.see(house_w)
        assert rig.limiter.decide("hold") == LimitDecision("hold")


def test_both_directions_clamp_to_the_device() -> None:
    """An 8 kW peak asks for 2.5 kW, an idle house charges at 2.5 kW."""
    rig = _Rig()
    rig.see(8300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2500.0)
    rig = _Rig()
    rig.see(100.0)
    assert rig.limiter.decide("hold") == LimitDecision("charge", 2500.0)


def test_a_planned_discharge_is_left_uncapped() -> None:
    """Arbitrage already covers the whole house, above or below the limit."""
    for house_w in (1000.0, 4300.0):
        rig = _Rig()
        rig.see(house_w)
        assert rig.limiter.decide("discharge") == LimitDecision("discharge", 2500.0)


def test_support_rises_at_once_and_falls_after_a_minute() -> None:
    """A cycling hob must not flap the battery."""
    rig = _Rig()
    rig.see(4300.0)
    rig.now += 4
    rig.see(4800.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1800.0)
    rig.now += 30
    rig.see(1000.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1800.0)
    rig.now += 31
    rig.see(1000.0)
    assert rig.limiter.decide("hold") == LimitDecision("charge", 2000.0)


def test_running_support_is_added_back_to_the_meter() -> None:
    """Meter at 3 kW with the battery giving 1.3 kW is a 4.3 kW house."""
    rig = _Rig()
    rig.limiter.mark_command(-1300.0)
    rig.now += 100
    rig.see(3000.0, -1300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1300.0)


def test_own_charging_is_not_mistaken_for_house_load() -> None:
    """The battery sensor lags: the meter shows the charge first."""
    rig = _Rig()
    rig.see(1000.0)
    rig.limiter.mark_command(2000.0)
    rig.now += 8
    rig.see(3000.0, 0.0, age=10.0)  # last polled before the command
    assert rig.limiter.decide("hold") == LimitDecision("charge", 2000.0)


def test_a_spike_while_charging_turns_into_support() -> None:
    """House 1 -> 3.6 kW during a 2 kW charge: support straight away."""
    rig = _Rig()
    rig.limiter.mark_command(2000.0)
    rig.now += 60
    rig.see(5600.0, 2000.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 600.0)


def test_a_lagging_sensor_does_not_drop_support() -> None:
    """The meter falls to the limit before the battery sensor catches up."""
    rig = _Rig()
    rig.see(4300.0)
    rig.limiter.mark_command(-1300.0)
    rig.now += 8
    rig.see(3000.0, 0.0, age=10.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1300.0)


def test_sensor_loss_steps_aside_notifies_once_and_recovers() -> None:
    """Without readings the normal plan runs; the owner hears once."""
    rig = _Rig()
    rig.see(4300.0)
    rig.see(None)
    rig.see(4300.0, None)
    assert rig.limiter.decide("hold") is None
    assert rig.limiter.fallback is True
    assert len(rig.notices) == 1
    rig.see(4300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1300.0)
    assert rig.limiter.fallback is False


def test_a_frozen_reading_counts_as_lost() -> None:
    """A battery sensor silent for over two minutes is not trusted."""
    rig = _Rig()
    rig.see(4300.0, 0.0, age=121.0)
    assert rig.limiter.decide("hold") is None
    assert len(rig.notices) == 1


def test_disabled_or_unfed_it_decides_nothing() -> None:
    """Off, or before the first reading, the plan runs untouched."""
    rig = _Rig()
    assert rig.limiter.decide("hold") is None
    rig.see(4300.0)
    rig.limiter.enabled = False
    assert rig.limiter.decide("hold") is None


def test_shortfall_reports_what_the_battery_cannot_cover() -> None:
    """Meter still over the limit with settled readings: say by how much."""
    rig = _Rig()
    rig.limiter.mark_command(-2500.0)
    rig.now += 60
    rig.see(5800.0, -2500.0)
    assert rig.limiter.shortfall_w == 2800.0
    assert rig.limiter.support_w == 2500.0
    rig.see(2900.0, -1300.0)
    assert rig.limiter.shortfall_w == 0.0
