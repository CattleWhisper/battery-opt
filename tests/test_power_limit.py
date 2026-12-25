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
    """Limit 3 kW, house 4.3 kW: 1.3 kW, rounded up to the 250 W step."""
    rig = _Rig()
    rig.see(4300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1500.0)


def test_below_the_limit_a_planned_charge_uses_the_spare_power() -> None:
    """House at 1.2 kW under a 3 kW limit leaves 1.8 kW to charge."""
    rig = _Rig()
    rig.see(1200.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 1800.0)


def test_below_the_limit_a_planned_hold_waits_for_the_cheap_period() -> None:
    """Owner 2026-12-24: after a peak, recharge when the plan does."""
    rig = _Rig()
    rig.see(4300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1500.0)
    rig.now += 61
    rig.see(1200.0)
    assert rig.limiter.decide("hold") == LimitDecision("hold")


def test_rounding_always_favours_the_limit() -> None:
    """Support rounds up to 250 W and charging rounds down to 50 W."""
    for house_w, cap_w in ((3010.0, 250.0), (4250.0, 1250.0), (4260.0, 1500.0)):
        rig = _Rig()
        rig.see(house_w)
        assert rig.limiter.decide("hold") == LimitDecision("discharge", cap_w)
    rig = _Rig()
    rig.see(1210.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 1750.0)


def test_a_sliver_of_spare_power_holds() -> None:
    """Under 100 W of room, and exactly at the limit, the battery rests."""
    for house_w in (2950.0, 3000.0):
        rig = _Rig()
        rig.see(house_w)
        assert rig.limiter.decide("charge") == LimitDecision("hold")


def test_both_directions_clamp_to_the_device() -> None:
    """An 8 kW peak asks for 2.5 kW, an idle house charges at 2.5 kW."""
    rig = _Rig()
    rig.see(8300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2500.0)
    rig = _Rig()
    rig.see(100.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 2500.0)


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
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2000.0)
    rig.now += 30
    rig.see(1000.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2000.0)
    rig.now += 31
    rig.see(1000.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 2000.0)


def test_running_support_is_added_back_to_the_meter() -> None:
    """Meter at 3 kW with the battery giving 1.3 kW is a 4.3 kW house."""
    rig = _Rig()
    rig.limiter.mark_command(-1300.0)
    rig.now += 100
    rig.see(3000.0, -1300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1500.0)


def test_own_charging_is_not_mistaken_for_house_load() -> None:
    """The battery sensor lags: the meter shows the charge first."""
    rig = _Rig()
    rig.see(1000.0)
    rig.limiter.mark_command(2000.0)
    rig.now += 8
    rig.see(3000.0, 0.0, age=10.0)  # last polled before the command
    assert rig.limiter.decide("charge") == LimitDecision("charge", 2000.0)


def test_a_spike_while_charging_turns_into_support() -> None:
    """House 1 -> 3.6 kW during a 2 kW charge: support straight away."""
    rig = _Rig()
    rig.limiter.mark_command(2000.0)
    rig.now += 60
    rig.see(5600.0, 2000.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 750.0)


def test_a_lagging_sensor_does_not_drop_support() -> None:
    """The meter falls to the limit before the battery sensor catches up."""
    rig = _Rig()
    rig.see(4300.0)
    rig.limiter.mark_command(-1300.0)
    rig.now += 8
    rig.see(3000.0, 0.0, age=10.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1500.0)


def test_sensor_loss_changes_nothing_notifies_once_and_recovers() -> None:
    """Without readings the battery is left as it is; the owner hears once."""
    rig = _Rig()
    rig.see(4300.0)
    rig.see(None)
    rig.see(4300.0, None)
    assert rig.limiter.decide("hold") == LimitDecision("keep")
    assert rig.limiter.fallback is True
    assert len(rig.notices) == 1
    rig.see(4300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1500.0)
    assert rig.limiter.fallback is False


def test_a_frozen_meter_counts_as_lost() -> None:
    """House load always moves: a meter silent for two minutes is dead."""
    rig = _Rig()
    rig.limiter.observe(PowerSample(4300.0, 0.0, rig.now - 121.0, rig.now))
    assert rig.limiter.decide("hold") == LimitDecision("keep")
    assert len(rig.notices) == 1


def test_disabled_it_decides_nothing() -> None:
    """Off, the plan runs untouched, with readings or without."""
    rig = _Rig()
    rig.limiter.enabled = False
    assert rig.limiter.decide("charge") is None
    rig.see(4300.0)
    assert rig.limiter.decide("hold") is None


def test_without_readings_it_never_charges() -> None:
    """
    The owner's restart, 2026-12-25: 2 kW of support became a charge.

    The plan charges all day on a flat tariff, and the meter came back
    25 s after the battery. Import reached 7950 W with a 4400 W limit.
    """
    rig = _Rig()
    assert rig.limiter.decide("charge") == LimitDecision("keep")  # unfed
    rig.see(None, -2000.0)
    rig.now += 120.0
    rig.see(None, -2000.0)
    assert rig.limiter.decide("charge") == LimitDecision("keep")
    rig.now += 1.0
    rig.see(None, -2000.0)
    assert rig.limiter.decide("charge") == LimitDecision("hold")
    assert rig.limiter.decide("hold") == LimitDecision("hold")


def test_a_reading_restarts_the_two_minutes() -> None:
    """Two short losses are not one long one."""
    rig = _Rig()
    rig.see(None)
    rig.now += 100.0
    rig.see(4300.0)
    rig.now += 4.0
    rig.see(None)
    rig.now += 100.0
    rig.see(None)
    assert rig.limiter.decide("charge") == LimitDecision("keep")


def test_without_readings_a_planned_discharge_still_runs() -> None:
    """It covers the whole house, so it can only lower the import."""
    rig = _Rig()
    rig.see(None)
    rig.now += 600.0
    rig.see(None)
    assert rig.limiter.decide("discharge") is None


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


def test_an_idle_battery_that_stops_reporting_is_not_a_dead_sensor() -> None:
    """
    The owner's install, 2026-12-24: a full battery behind a template.

    A template sensor reports only when its value CHANGES, so 0 W stays
    silent for as long as the battery rests.
    """
    rig = _Rig(limit_w=1500.0)
    rig.see(3782.0, 0.0, age=600.0)
    assert rig.limiter.decide("charge") == LimitDecision("discharge", 2500.0)
    assert rig.limiter.fallback is False
    assert rig.notices == []


def test_steady_charging_that_stops_reporting_is_still_believed() -> None:
    """Same install: 896 W of charging, unchanged for six minutes."""
    rig = _Rig()
    rig.limiter.mark_command(900.0)
    rig.now += 360.0
    rig.see(2996.0, 896.0, age=350.0)
    assert rig.limiter.house_load_w == 2100.0
    assert rig.limiter.fallback is False


def test_an_unchanged_reading_settles_after_a_while() -> None:
    """A full battery refuses the charge: its 0 W must count in the end."""
    rig = _Rig(limit_w=1500.0)
    rig.limiter.mark_command(500.0)
    rig.now += 10.0
    rig.see(1900.0, 0.0, age=600.0)
    assert rig.limiter.house_load_w == 1400.0  # may still be ramping
    rig.now += 90.0
    rig.see(1900.0, 0.0, age=700.0)
    assert rig.limiter.house_load_w == 1900.0
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 500.0)


def test_a_battery_reading_that_ignores_commands_suspends_the_mode() -> None:
    """Stuck at 2 kW of charging after an order to discharge: not credible."""
    rig = _Rig()
    rig.see(2000.0, 2000.0)
    rig.limiter.mark_command(-1300.0)
    rig.now += 60.0
    rig.see(4300.0, 2000.0, age=60.0)
    assert rig.limiter.fallback is False
    rig.now += 61.0
    rig.see(4300.0, 2000.0, age=122.0)
    assert rig.limiter.fallback is True
    assert rig.limiter.decide("charge") == LimitDecision("keep")
    # A new reading brings the mode back.
    rig.see(4300.0, 0.0)
    assert rig.limiter.fallback is False


def test_the_cap_rises_at_once_and_falls_after_two_minutes() -> None:
    """
    An easing load must not rewrite the register each time.

    Nor may it wait long: with ten minutes the owner's battery gave
    2670 W for an excess of 1100 W (2026-12-25).
    """
    rig = _Rig()
    rig.see(5000.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2000.0)
    for _ in range(2):  # 118 s at the lower load
        rig.now += 59.0
        rig.see(3900.0)
        assert rig.limiter.decide("hold") == LimitDecision("discharge", 2000.0)
    rig.now += 3.0
    rig.see(3900.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1000.0)
    rig.now += 4.0
    rig.see(4400.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 1500.0)


def test_a_held_cap_does_not_delay_charging() -> None:
    """Only the cap is slow to fall; support itself still ends in a minute."""
    rig = _Rig()
    rig.see(5000.0)
    rig.now += 61.0
    rig.see(1000.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 2000.0)


def test_a_cycling_load_reuses_the_same_cap() -> None:
    """Support that comes back within two minutes needs no new value."""
    rig = _Rig()
    rig.see(5000.0)
    rig.now += 61.0
    rig.see(1000.0)
    assert rig.limiter.decide("hold") == LimitDecision("hold")
    rig.now += 50.0
    rig.see(4300.0)
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2000.0)


def test_a_sensor_loss_does_not_forget_the_cap() -> None:
    """A flapping sensor must not turn into register writes."""
    rig = _Rig()
    rig.see(5000.0)
    rig.now += 50.0
    rig.see(None)
    rig.now += 50.0
    rig.see(4300.0)
    assert rig.limiter.house_load_w == 4300.0
    assert rig.limiter.decide("hold") == LimitDecision("discharge", 2000.0)


def _full_battery_rig() -> _Rig:
    """
    Return a full battery refusing 850 W, just adjusted to 800 W.

    The owner's install, 2026-12-25 10:36: 4400 W limit, 3.5 kW house.
    """
    rig = _Rig(limit_w=4400.0)
    rig.limiter.mark_command(850.0)
    rig.now += 60.0
    rig.see(3530.0, -20.0)  # its own electronics
    rig.limiter.mark_command(800.0)
    return rig


def test_a_peak_right_after_adjusting_a_full_battery_gets_support() -> None:
    """The refused 800 W must not be taken off the house load."""
    rig = _full_battery_rig()
    rig.now += 8.0
    rig.see(4517.0, 0.0, age=10.0)
    assert rig.limiter.decide("charge") == LimitDecision("discharge", 250.0)


def test_a_growing_peak_on_a_full_battery_raises_the_support() -> None:
    """The refused order stays out of the sum once support is ordered."""
    rig = _full_battery_rig()
    rig.now += 8.0
    rig.see(4517.0, 0.0, age=10.0)
    rig.limiter.mark_command(-250.0)
    rig.now += 4.0
    rig.see(5500.0, 0.0, age=14.0)
    assert rig.limiter.decide("charge") == LimitDecision("discharge", 1250.0)


def test_a_full_battery_topping_itself_up_is_not_house_load() -> None:
    """Its own charge fits under the limit: keep charging."""
    rig = _full_battery_rig()
    rig.now += 8.0
    rig.see(4330.0, 0.0, age=10.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 850.0)


def test_an_adjusted_charge_that_runs_is_still_taken_off() -> None:
    """A battery that follows its orders is only turned down."""
    rig = _Rig(limit_w=4400.0)
    rig.limiter.mark_command(500.0)
    rig.now += 60.0
    rig.see(4000.0, 500.0)
    rig.limiter.mark_command(850.0)
    rig.now += 8.0
    rig.see(4430.0, 500.0, age=10.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 800.0)


def test_a_battery_that_starts_charging_is_no_longer_refusing() -> None:
    """Refusal ends with the first reading that shows a charge."""
    rig = _full_battery_rig()
    rig.now += 8.0
    rig.see(4330.0, 790.0)
    rig.limiter.mark_command(850.0)
    rig.now += 4.0
    rig.see(4430.0, 790.0, age=4.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 800.0)


def test_a_charge_after_support_is_expected_to_run() -> None:
    """Support emptied the battery a little: the old refusal is over."""
    rig = _full_battery_rig()
    rig.limiter.mark_command(-250.0)
    rig.now += 61.0
    rig.see(3530.0)
    rig.limiter.mark_command(850.0)
    rig.now += 8.0
    rig.see(4430.0, 0.0, age=10.0)
    assert rig.limiter.decide("charge") == LimitDecision("charge", 800.0)
