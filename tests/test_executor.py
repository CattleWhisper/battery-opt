"""
Tests for the 15-minute executor (custom_components/battery_opt/executor.py).

Pure-logic tests: the executor module is HA-free (the timer wiring
lives in __init__), so these drive tick() directly with the
FakeDriver and assert the exact call sequences the driver tests
promised. Spec §9/§11: validate C-1..C-7 before every actuation,
never actuate when unhealthy, three driver failures set healthy off
with a notification.

ADR-0006: intervals map to CHARGE/HOLD/DISCHARGE states; set_state is
issued only on decision changes and DISCHARGE never carries a power
setpoint. The executor reads no SoC (owner decision 2026-08-07): the
reserve floor is the battery's to manage.
"""

import asyncio
import dataclasses
import math
from datetime import date, datetime

import pytest

from custom_components.battery_opt.charge_loop import ChargePowerLoop
from custom_components.battery_opt.core.calendar import TZ_PORTUGAL, quarter_index
from custom_components.battery_opt.core.plan import BatteryParams, Plan
from custom_components.battery_opt.core.prices import tri_table
from custom_components.battery_opt.core.tariff import Tariff
from custom_components.battery_opt.driver import (
    DriverError,
    DriverUnavailableError,
    FakeDriver,
    FleetDriver,
    MarstekDriver,
    MarstekEntities,
)
from custom_components.battery_opt.executor import BatteryOptExecutor, DynamicDayPlan
from custom_components.battery_opt.power_limit import PowerLimiter, PowerSample
from tests.test_driver import ENTITIES, _hass

PARAMS = BatteryParams()


def _dynamic_payload(day: date) -> DynamicDayPlan:
    """
    Build a valid greedy-like plan that visibly differs from the static.

    Charges 00:00-01:00, discharges 13:00-13:30 — winter 13:00 is HOLD
    on the static schedule, so a discharge command proves adoption.
    """
    n = 96
    charge = [0.0] * n
    discharge = [0.0] * n
    for i in range(4):
        charge[i] = 2000.0
    discharge[52] = 500.0
    discharge[53] = 500.0
    return DynamicDayPlan(
        day=day,
        plan=Plan(charge_w=tuple(charge), discharge_w=tuple(discharge)),
        params=BatteryParams(),
        load_w=(1040.0,) * n,
        solar_w=(0.0,) * n,
    )


class FlakyDriver(FakeDriver):
    """FakeDriver that can be told to fail state changes."""

    fail_with: type[Exception] | None = None

    async def set_state(
        self,
        state: str,
        *,
        charge_power_w: float | None = None,
        target_soc_pct: float | None = None,
    ) -> None:
        """Raise the configured error, or record the call."""
        if self.fail_with is not None:
            msg = "injected failure"
            raise self.fail_with(msg)
        await super().set_state(
            state, charge_power_w=charge_power_w, target_soc_pct=target_soc_pct
        )


def _executor(
    driver: FakeDriver,
    plan_factory: object = None,
    notifications: list[str] | None = None,
) -> BatteryOptExecutor:
    return BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        plan_factory=plan_factory,
        notify=(notifications.append if notifications is not None else None),
    )


def test_charge_interval_transitions_with_power_and_backstop() -> None:
    """
    Winter weekday 00:00: the vazio charge window opens.

    One set_state carries the ENTRY setpoint (ADR-0007: from the
    charge-power loop's fallback here — never from the plan) and the
    charge-to-SoC backstop — the static plan fills to 100 %.
    """
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    assert driver.calls == [("set_state", ("charge", 2000.0, 100.0))]
    assert executor.healthy is True
    assert executor.last_action == "charge"


def test_charge_entry_uses_the_loop_setpoint_and_reports_it() -> None:
    """ADR-0007: entry power comes from the loop; the loop is told."""
    written: list[float] = []
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_charge_entry_w=lambda: 2500.0,
        on_charge_entry=written.append,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    assert driver.calls == [("set_state", ("charge", 2500.0, 100.0))]
    assert written == [2500.0]


def test_discharge_interval_is_a_mode_switch_never_a_setpoint() -> None:
    """
    Ponta: DISCHARGE delegates magnitude to the firmware's anti-feed.

    ADR-0006: force-discharge exports when house load drops below the
    setpoint, so the executor must never send a discharge power. The
    floor-seeded plan charged 00:00-07:00, so 10:00 ponta discharges.
    """
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 0)))
    assert driver.calls == [("set_state", ("discharge", None, None))]
    assert executor.last_action == "discharge"


def test_hold_interval_commands_hold_only() -> None:
    """Winter 13:00 is cheias with no window: HOLD, nothing else."""
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert driver.calls == [("set_state", ("hold", None, None))]
    assert executor.last_action == "hold"


def test_unchanged_state_issues_no_calls() -> None:
    """Spec §8: write once, rewrite only on decision changes."""
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 15)))
    assert len(driver.calls) == 1


def test_executor_never_touches_power_within_charge() -> None:
    """
    ADR-0007: the charge-power loop owns the setpoint inside CHARGE.

    Even when the plan's internal power values differ per quarter,
    consecutive CHARGE ticks issue no driver calls at all.
    """

    def factory(_day: object, load: list, _solar: list, _params: object) -> Plan:
        n = len(load)
        charge = [0.0] * n
        charge[0] = 2000.0
        charge[1] = 1500.0  # a state selector only, never a setpoint
        return Plan(charge_w=tuple(charge), discharge_w=(0.0,) * n)

    driver = FakeDriver()
    executor = _executor(driver, plan_factory=factory)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 15)))
    assert len(driver.calls) == 1
    assert driver.calls[0][0] == "set_state"


def test_actuation_disabled_computes_everything_but_writes_nothing() -> None:
    """
    Manual override: the tick runs fully, only driver writes skip.

    last_action still reflects the decision (the plan sensor keeps
    showing what the plan wants), health stays managed, and status
    carries the disabled marker.
    """
    driver = FakeDriver()
    executor = _executor(driver)
    executor.actuation_enabled = False
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    assert driver.calls == []
    assert executor.healthy is True
    assert executor.last_action == "charge"
    assert "actuation disabled" in executor.status


def test_reenabling_actuation_replays_the_full_transition() -> None:
    """
    After a manual period the battery state is unknown: full replay.

    Even if the decision never changed while disabled, the first
    enabled tick must issue set_state again.
    """
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))  # hold, commanded
    executor.actuation_enabled = False
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 15)))  # manual period
    executor.actuation_enabled = True
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 30)))  # same decision
    assert driver.calls == [
        ("set_state", ("hold", None, None)),
        ("set_state", ("hold", None, None)),
    ]
    assert executor.status == "ok"


def test_invalid_plan_never_actuates() -> None:
    """A plan violating C-1..C-7 blocks all actuation (spec §11)."""

    def broken_factory(
        _day: object, _load: object, _solar: object, _params: object
    ) -> Plan:
        return Plan(charge_w=(0.0,) * 96, discharge_w=(5000.0,) * 96)

    driver = FakeDriver()
    notifications: list[str] = []
    executor = _executor(
        driver, plan_factory=broken_factory, notifications=notifications
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 3, 0)))
    assert driver.calls == []
    assert executor.healthy is False
    assert "invalid plan" in executor.status
    assert notifications  # the human is told


def test_driver_unavailable_goes_unhealthy_then_recovers() -> None:
    """
    Three-strike failure: healthy off, notified once, then recovery.

    The failure hits a state CHANGE after a successful command: an
    unchanged state makes no driver call to fail. The battery's state
    is unknown from then on, so even the state commanded before the
    failure is sent again.
    """
    driver = FlakyDriver()
    notifications: list[str] = []
    executor = _executor(driver, notifications=notifications)
    hold = ("set_state", ("hold", None, None))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 23, 45)))
    assert driver.calls == [hold]
    driver.fail_with = DriverUnavailableError
    asyncio.run(executor.tick(datetime(2026, 1, 16, 0, 0)))  # to charge
    asyncio.run(executor.tick(datetime(2026, 1, 16, 0, 15)))
    assert executor.healthy is False
    assert len(notifications) == 1
    assert "injected failure" in notifications[0]
    driver.fail_with = None
    asyncio.run(executor.tick(datetime(2026, 1, 16, 13, 0)))  # hold again
    assert executor.healthy is True
    assert driver.calls == [hold, hold]
    # A second failure after recovery notifies again.
    driver.fail_with = DriverUnavailableError
    asyncio.run(executor.tick(datetime(2026, 1, 17, 0, 0)))
    asyncio.run(executor.tick(datetime(2026, 1, 19, 0, 0)))
    assert len(notifications) == 2


def test_a_failure_on_the_very_first_tick_notifies() -> None:
    """Health that was never on can still be lost."""
    driver = FlakyDriver()
    driver.fail_with = DriverUnavailableError
    notifications: list[str] = []
    executor = _executor(driver, notifications=notifications)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.healthy is False
    assert len(notifications) == 1


def test_transient_driver_error_stays_healthy_and_replays() -> None:
    """One or two failures (below the driver's limit) do not flip health."""
    driver = FlakyDriver()
    executor = _executor(driver)
    hold = ("set_state", ("hold", None, None))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 23, 45)))
    driver.fail_with = DriverError
    asyncio.run(executor.tick(datetime(2026, 1, 16, 0, 0)))  # to charge
    assert driver.calls == [hold]
    assert executor.healthy is True  # retry next tick; the driver counts
    driver.fail_with = None
    # Commanded state was forgotten on the failure → full replay.
    asyncio.run(executor.tick(datetime(2026, 1, 16, 13, 0)))
    assert driver.calls == [hold, hold]


def test_plan_rebuilds_on_date_change_with_the_chained_seed() -> None:
    """
    Midnight rollover: a fresh plan, seeded by virtual day-chaining.

    In winter the previous weekday ends drained, so the chained seed
    IS the reserve floor.
    """
    seen: list[tuple[object, float]] = []

    def spy_factory(
        day: object, load: list, _solar: list, params: BatteryParams
    ) -> Plan:
        seen.append((day, params.start_soc_kwh))
        n = len(load)
        return Plan(charge_w=(0.0,) * n, discharge_w=(0.0,) * n)

    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        plan_factory=spy_factory,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 23, 45)))
    asyncio.run(executor.tick(datetime(2026, 1, 16, 0, 0)))
    assert [day for day, _ in seen] == [
        datetime(2026, 1, 15).date(),
        datetime(2026, 1, 16).date(),
    ]
    assert all(soc == pytest.approx(PARAMS.cap_min_kwh) for _, soc in seen)


def test_current_action_reflects_the_active_interval() -> None:
    """The plan sensor's state source follows the tick."""
    driver = FakeDriver()
    executor = _executor(driver)
    assert executor.current_action(datetime(2026, 1, 15, 0, 0)) == "unknown"
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    assert executor.current_action(datetime(2026, 1, 15, 0, 0)) == "charge"
    assert executor.current_action(datetime(2026, 1, 15, 13, 0)) == "hold"


def test_summer_ponta_discharges_via_day_chaining() -> None:
    """
    Summer Monday 10:00 ponta commands DISCHARGE.

    The floor-seeded single-day plan used to sit in HOLD through every
    summer ponta (charge window after it, nothing above the floor to
    serve it) — with virtual day-chaining, Friday's midday charge
    carries over the weekend and the morning ponta actually runs.
    """
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 8, 10, 10, 0)))
    assert driver.calls == [("set_state", ("discharge", None, None))]
    assert executor.healthy is True
    assert executor.last_action == "discharge"


def test_day_chaining_soc_trajectory_starts_at_the_chained_seed() -> None:
    """The published trajectory uses the same seeded start as the plan."""
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 8, 10, 10, 0)))
    trajectory = executor.planned_soc_trajectory()
    assert trajectory is not None
    assert trajectory[0] == pytest.approx(PARAMS.cap_usable_kwh)  # full


def test_charge_state_holds_through_the_armed_window_tail() -> None:
    """
    Winter 05:00 — hours past model-full — still commands CHARGE.

    Owner decision 2026-08-13: the window stays armed at a marginal
    state-selector power, so the run-time pair (charge loop at full
    power + the firmware percent-target) owns the stop. Real
    shortfalls (deeper-than-forecast discharge, a throttled loop)
    recover in the remaining window time.
    """
    driver = FakeDriver()
    executor = _executor(driver)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 5, 0)))
    assert executor.last_action == "charge"
    assert len(driver.calls) == 1  # unchanged state: no rewrite


def test_dynamic_static_fallback_seeds_at_the_floor() -> None:
    """
    Dry-run off: the fallback must not model the static chain's seed.

    Under dynamic actuation yesterday's greedy ended the day at the
    floor, so a summer morning ponta genuinely has nothing to serve it
    — the fallback plan holds instead of claiming a discharge the
    battery cannot deliver.
    """
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        dynamic_enabled=True,
    )
    asyncio.run(executor.tick(datetime(2026, 8, 10, 10, 0)))  # summer ponta
    assert executor.plan_source == "static-fallback"
    assert executor.last_action == "hold"
    trajectory = executor.planned_soc_trajectory()
    assert trajectory is not None
    assert trajectory[0] == pytest.approx(PARAMS.cap_min_kwh)


def test_dynamic_plan_adopted_and_actuated() -> None:
    """
    Task 12: with dynamic enabled, the executor actuates the greedy.

    Winter 13:00 is HOLD on the static schedule; the dynamic payload
    discharges there, so a discharge command proves adoption.
    """
    day = date(2026, 1, 15)
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_dynamic_plan=lambda: _dynamic_payload(day),
        dynamic_enabled=True,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "greedy"
    assert driver.calls == [("set_state", ("discharge", None, None))]
    assert executor.healthy is True


def test_dry_run_ignores_the_dynamic_plan() -> None:
    """Task 12 dry-run (the default): greedy advisory, static actuates."""
    day = date(2026, 1, 15)
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_dynamic_plan=lambda: _dynamic_payload(day),
        # dynamic_enabled stays at its default: False (dry-run).
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "static"
    assert driver.calls == [("set_state", ("hold", None, None))]


def test_dynamic_missing_falls_back_then_upgrades_same_day() -> None:
    """
    No greedy yet: the chained static actuates, marked as fallback.

    The first tick after the coordinator publishes the greedy adopts
    it — e.g. the 00:00 tick precedes the 00:00:30 refresh.
    """
    holder: list[DynamicDayPlan | None] = [None]
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_dynamic_plan=lambda: holder[0],
        dynamic_enabled=True,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "static-fallback"
    assert executor.last_action == "hold"  # winter 13:00 static
    holder[0] = _dynamic_payload(date(2026, 1, 15))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 15)))
    assert executor.plan_source == "greedy"
    assert executor.last_action == "discharge"  # 13:15 in the payload


def test_invalid_dynamic_plan_demotes_to_static() -> None:
    """
    Task 12 fail-closed (decision 6): an invalid greedy never actuates.

    The executor demotes to the chained static, stays healthy, notifies
    once, and never re-adopts the same rejected object.
    """
    n = 96
    bad = DynamicDayPlan(
        day=date(2026, 1, 15),
        plan=Plan(charge_w=(0.0,) * n, discharge_w=(5000.0,) * n),  # C-1
        params=BatteryParams(),
        load_w=(1040.0,) * n,
        solar_w=(0.0,) * n,
    )
    notifications: list[str] = []
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        notify=notifications.append,
        get_dynamic_plan=lambda: bad,
        dynamic_enabled=True,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.healthy is True
    assert executor.plan_source == "static-fallback"
    assert executor.last_action == "hold"  # the static schedule's 13:00
    assert len(notifications) == 1
    assert "dynamic plan invalid" in notifications[0]
    # The same rejected object is not re-adopted: no notification spam,
    # and the static keeps actuating.
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 15)))
    assert executor.plan_source == "static-fallback"
    assert len(notifications) == 1


# --- UPS mode (ADR-0011) -------------------------------------------
#
# 2026-01-15 is a winter Thursday: 00:00-07:00 vazio (the static
# charge window, and the cheapest TAR band), 09:30-12:00 ponta (where
# the static plan discharges). Those two facts make every assertion
# below a statement about the mode rather than about the clock.


def _ups_executor(
    driver: FakeDriver,
    ups: list[bool],
    dynamic: DynamicDayPlan | None = None,
    notifications: list[str] | None = None,
    *,
    dynamic_enabled: bool = False,
) -> BatteryOptExecutor:
    """Build an executor whose UPS flag is a mutable cell the test owns."""
    return BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        notify=(notifications.append if notifications is not None else None),
        get_dynamic_plan=lambda: dynamic,
        get_ups_mode=lambda: ups[0],
        dynamic_enabled=dynamic_enabled,
    )


def test_ups_mode_holds_through_the_ponta_the_static_plan_would_sell() -> None:
    """
    The whole point: 10:00 ponta discharges normally, and must not here.

    Same tick as test_discharge_interval_is_a_mode_switch_never_a_setpoint,
    with the switch on.
    """
    driver = FakeDriver()
    executor = _ups_executor(driver, ups=[True])
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 0)))
    assert driver.calls == [("set_state", ("hold", None, None))]
    assert executor.last_action == "hold"
    assert executor.plan_source == "ups-fallback"


def test_ups_mode_still_charges_on_the_cheapest_band() -> None:
    """
    Backup, not paralysis: the reserve is still refilled in vazio.

    With no published plan the TAR ranking picks 00:00-07:00, and the
    firmware backstop targets a full pack.
    """
    driver = FakeDriver()
    executor = _ups_executor(driver, ups=[True])
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    assert driver.calls == [("set_state", ("charge", 2000.0, 100.0))]
    assert executor.last_action == "charge"


def test_ups_mode_applies_on_the_next_tick_not_the_next_day() -> None:
    """
    Flipping the switch invalidates today's cached plan immediately.

    A storm warning arriving at 10:00 must stop the 10:15 discharge,
    not the one after midnight.
    """
    driver = FakeDriver()
    ups = [False]
    executor = _ups_executor(driver, ups=ups)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 0)))
    assert executor.last_action == "discharge"
    ups[0] = True
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 15)))
    assert executor.last_action == "hold"
    assert driver.calls[-1] == ("set_state", ("hold", None, None))


def test_leaving_ups_mode_resumes_arbitrage_on_the_next_tick() -> None:
    """The switch is symmetric: turning it off restores the plan too."""
    driver = FakeDriver()
    ups = [True]
    executor = _ups_executor(driver, ups=ups)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 0)))
    assert executor.last_action == "hold"
    ups[0] = False
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 15)))
    assert executor.last_action == "discharge"
    assert executor.plan_source == "static"


def test_ups_mode_adopts_the_coordinators_price_ranked_plan() -> None:
    """A published plan flagged `ups` is preferred over the offline one."""
    day = date(2026, 1, 15)
    n = 96
    charge = [0.0] * n
    charge[52] = 2000.0  # 13:00 — cheias, so never the offline choice
    published = DynamicDayPlan(
        day=day,
        plan=Plan(charge_w=tuple(charge), discharge_w=(0.0,) * n),
        params=PARAMS,
        load_w=(1040.0,) * n,
        solar_w=(0.0,) * n,
        ups=True,
    )
    driver = FakeDriver()
    executor = _ups_executor(driver, ups=[True], dynamic=published)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "ups"
    assert executor.last_action == "charge"


def test_ups_mode_refuses_a_published_plan_that_is_not_a_ups_plan() -> None:
    """
    The toggle race: the greedy is still published when the switch flips.

    Until the coordinator refreshes, `executor_plan` holds an
    arbitrage plan that discharges at 13:00. Adopting it would spend
    the reserve seconds after the owner asked to keep it.
    """
    driver = FakeDriver()
    executor = _ups_executor(
        driver,
        ups=[True],
        dynamic=_dynamic_payload(date(2026, 1, 15)),  # ups defaults False
        dynamic_enabled=True,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "ups-fallback"
    assert executor.last_action == "hold"


def test_ups_mode_overrides_dry_run() -> None:
    """
    Dry-run means "actuate the static plan", which discharges.

    So it cannot survive UPS mode: the regime that keeps the reserve
    has to win over the regime that decides WHICH arbitrage plan runs.
    """
    driver = FakeDriver()
    executor = _ups_executor(driver, ups=[True], dynamic_enabled=False)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 10, 0)))
    assert executor.plan_source == "ups-fallback"
    assert executor.last_action == "hold"


def test_an_invalid_ups_plan_demotes_to_ups_not_to_static() -> None:
    """
    Fail-closed WITHIN the mode.

    The generic demotion path falls back to the static schedule — and
    the static schedule discharges. A UPS plan that somehow fails
    validation must land on the offline UPS plan instead, or the
    failure handling would itself empty the reserve.
    """
    day = date(2026, 1, 15)
    n = 96
    discharge = [0.0] * n
    discharge[52] = 5000.0  # above both the net load (C-1) and P_DIS_MAX (C-2)
    published = DynamicDayPlan(
        day=day,
        plan=Plan(charge_w=(0.0,) * n, discharge_w=tuple(discharge)),
        params=PARAMS,
        load_w=(1040.0,) * n,
        solar_w=(0.0,) * n,
        ups=True,
    )
    notifications: list[str] = []
    driver = FakeDriver()
    executor = _ups_executor(
        driver, ups=[True], dynamic=published, notifications=notifications
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "ups-fallback"
    assert executor.last_action == "hold"
    assert executor.healthy is True
    assert "offline UPS" in notifications[0]


def test_ups_mode_seeds_from_the_measured_soc_when_one_exists() -> None:
    """
    ADR-0010's midnight sync is what keeps the published line honest here.

    A pack measured nearly full books no real charge energy; one
    measured empty books a full window. Either way the CHARGE state
    still spans the cheap band (core/ups.py), so this changes the
    trajectory, not the actuation.
    """
    driver = FakeDriver()
    full = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_measured_start_soc=lambda _day: PARAMS.cap_usable_kwh,
        get_ups_mode=lambda: True,
    )
    asyncio.run(full.tick(datetime(2026, 1, 15, 0, 0)))
    charged = sum(full.plan.charge_w) * PARAMS.interval_hours / 1000

    empty = BatteryOptExecutor(
        driver=FakeDriver(),
        get_params=lambda: PARAMS,
        get_measured_start_soc=lambda _day: PARAMS.cap_min_kwh,
        get_ups_mode=lambda: True,
    )
    asyncio.run(empty.tick(datetime(2026, 1, 15, 0, 0)))
    assert sum(empty.plan.charge_w) * PARAMS.interval_hours / 1000 > charged
    # Both still command CHARGE at 00:00 — the window is seed-independent.
    assert full.last_action == "charge"
    assert empty.last_action == "charge"


def test_a_rejected_ups_plan_is_not_re_adopted_every_tick() -> None:
    """
    Demotion has to stick until the coordinator publishes something new.

    Without the identity check the executor would re-adopt the same
    invalid published plan on the next tick, demote it again, and
    flip-flop `plan_source` all day.
    """
    day = date(2026, 1, 15)
    n = 96
    discharge = [0.0] * n
    discharge[52] = 5000.0
    published = DynamicDayPlan(
        day=day,
        plan=Plan(charge_w=(0.0,) * n, discharge_w=tuple(discharge)),
        params=PARAMS,
        load_w=(1040.0,) * n,
        solar_w=(0.0,) * n,
        ups=True,
    )
    executor = _ups_executor(FakeDriver(), ups=[True], dynamic=published)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan_source == "ups-fallback"
    demoted = executor.plan

    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 15)))
    # Object identity is what separates "stayed demoted" from
    # "re-adopted and demoted again": both leave plan_source at
    # ups-fallback, but only the thrash rebuilds the plan.
    assert executor.plan is demoted
    assert executor.last_action == "hold"


# --- power limit (ADR-0013) ------------------------------------------
#
# Same winter Thursday: 08:00 is HOLD and 10:00 DISCHARGE on the static
# plan, 00:00 is CHARGE.

HOLD_AT = datetime(2026, 1, 15, 8, 0)
CHARGE_AT = datetime(2026, 1, 15, 0, 0)
PONTA_AT = datetime(2026, 1, 15, 10, 0)


def _limited(
    driver: FakeDriver, *, ups: bool = False
) -> tuple[BatteryOptExecutor, PowerLimiter, list[float]]:
    """Build an executor with an enabled 3 kW limiter and its clock."""
    clock = [1000.0]
    executor = _ups_executor(driver, ups=[ups])
    limiter = PowerLimiter(lambda: clock[0], p_max_w=2500.0)
    limiter.limit_w = 3000.0
    limiter.enabled = True
    executor.power_limiter = limiter
    return executor, limiter, clock


def _see(
    limiter: PowerLimiter, clock: list[float], house_w: float, charge_w: float = 0.0
) -> None:
    """Feed a reading taken well after the last command settled."""
    clock[0] += 10
    limiter.observe(PowerSample(house_w + charge_w, charge_w, clock[0], clock[0]))


@pytest.mark.parametrize("ups", [False, True])
def test_excess_is_capped_before_anti_feed_engages(ups: bool) -> None:  # noqa: FBT001
    """Cap first, or the battery briefly serves the whole house; UPS too."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver, ups=ups)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(HOLD_AT))
    assert driver.calls == [
        ("set_discharge_limit", 1500.0),
        ("set_state", ("discharge", None, None)),
    ]
    assert executor.last_action == "discharge"


def test_spare_power_charges_in_a_charge_quarter() -> None:
    """Below the limit the planned charge follows the headroom."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[-1] == ("set_state", ("charge", 1800.0, 100.0))
    assert executor.limit_charging is True
    _see(limiter, clock, 1500.0, charge_w=1800.0)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[-1] == ("set_charge_power", 1500.0)


def test_spare_power_is_left_alone_in_a_hold_quarter() -> None:
    """Support ends in HOLD: the refill waits for the cheap period."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(HOLD_AT))
    clock[0] += 61
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(HOLD_AT))
    assert driver.calls[-1] == ("set_state", ("hold", None, None))
    assert executor.last_action == "hold"


def test_the_limiter_stops_at_the_plans_target() -> None:
    """Charging under the limit buys no more than the plan asked for."""
    driver = FakeDriver()
    clock = [1000.0]
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        dynamic_enabled=True,
        get_dynamic_plan=lambda: _dynamic_payload(date(2026, 1, 15)),
    )
    limiter = PowerLimiter(lambda: clock[0], p_max_w=2500.0)
    limiter.limit_w = 3000.0
    limiter.enabled = True
    executor.power_limiter = limiter
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(CHARGE_AT))
    state, watts, target = driver.calls[-1][1]
    assert (state, watts) == ("charge", 1800.0)
    assert 60.0 < target < 75.0  # one planned hour, as in the test below


def test_a_window_that_runs_past_midnight_targets_a_full_battery() -> None:
    """
    The target is written once, on entry, and the charge does not stop at 0:00.

    22:00-24:00 alone would end near 60%, and tomorrow's part of the
    same window would then be stuck there.
    """
    charge = [0.0] * 88 + [500.0] * 8
    published = dataclasses.replace(
        _dynamic_payload(date(2026, 1, 15)),
        plan=Plan(charge_w=tuple(charge), discharge_w=(0.0,) * 96),
    )
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        dynamic_enabled=True,
        get_dynamic_plan=lambda: published,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 22, 0)))
    assert driver.calls == [("set_state", ("charge", 2000.0, 100.0))]


@pytest.mark.parametrize("dynamic_enabled", [False, True])
def test_a_battery_measured_full_still_actuates(dynamic_enabled: bool) -> None:  # noqa: FBT001
    """100% at midnight on a fixed tariff: holding must not fail C-5."""
    tri = Tariff(
        pricing="fixa", option="tri", energy_by_period=tri_table(0.11, 0.14, 0.28)
    )
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_measured_start_soc=lambda _day: PARAMS.cap_usable_kwh,
        dynamic_enabled=dynamic_enabled,
        tariff=tri,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 3, 0)))
    assert executor.healthy is True
    assert driver.calls == [("set_state", ("charge", 2000.0, 100.0))]


def test_steady_readings_write_nothing() -> None:
    """A tick every few seconds must not become a write every few seconds."""
    for house_w in (1200.0, 3000.0, 4300.0):
        driver = FakeDriver()
        executor, limiter, clock = _limited(driver)
        _see(limiter, clock, house_w)
        asyncio.run(executor.tick(HOLD_AT))
        written = len(driver.calls)
        for _ in range(5):
            clock[0] += 4
            asyncio.run(executor.tick(HOLD_AT))
        assert len(driver.calls) == written


def test_an_unchanged_command_settles() -> None:
    """
    Repeated ticks do not restart the battery reading's settling.

    The battery gives 1700 W, a little over its 1500 W cap: a settled
    reading shows the 4300 W house, a pending order only 4100 W.
    """
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(HOLD_AT))
    for _ in range(25):  # past the 60 s in which the first peak holds
        clock[0] += 4
        limiter.observe(PowerSample(2600.0, -1700.0, clock[0], clock[0]))
        asyncio.run(executor.tick(HOLD_AT))
    assert limiter.house_load_w == 4300.0


def test_switching_off_stops_support_then_lifts_the_cap() -> None:
    """Nothing the mode wrote may outlive it."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(HOLD_AT))
    limiter.enabled = False
    asyncio.run(executor.tick(HOLD_AT))
    assert driver.calls[-2:] == [
        ("set_state", ("hold", None, None)),
        ("set_discharge_limit", 2500.0),
    ]


def test_charging_and_sensor_loss_leave_the_cap_alone() -> None:
    """The register wears: 2500 W returns only when something needs it."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(HOLD_AT))
    clock[0] += 61
    _see(limiter, clock, 1000.0)
    asyncio.run(executor.tick(HOLD_AT))
    limiter.observe(PowerSample(None, 0.0, clock[0], clock[0]))
    assert limiter.fallback is True
    asyncio.run(executor.tick(HOLD_AT))
    asyncio.run(executor.tick(CHARGE_AT))
    caps = [value for name, value in driver.calls if name == "set_discharge_limit"]
    assert caps == [1500.0]
    # The plan's own discharge does need the full power, sensors or not.
    asyncio.run(executor.tick(PONTA_AT))
    assert driver.calls[-2:] == [
        ("set_state", ("discharge", None, None)),
        ("set_discharge_limit", 2500.0),
    ]


def _lose_the_meter(limiter: PowerLimiter, clock: list[float], after: float) -> None:
    """Feed a reading without the meter, `after` seconds later."""
    clock[0] += after
    limiter.observe(PowerSample(None, 0.0, clock[0], clock[0]))


def test_a_start_without_the_meter_leaves_the_battery_alone() -> None:
    """A restart must not turn running support into a charge (2026-12-25)."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    asyncio.run(executor.tick(CHARGE_AT))  # before any reading at all
    _lose_the_meter(limiter, clock, 10)
    asyncio.run(executor.tick(CHARGE_AT))
    _lose_the_meter(limiter, clock, 120)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls == []
    _lose_the_meter(limiter, clock, 1)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls == [("set_state", ("hold", None, None))]


def test_support_outlives_a_short_meter_loss() -> None:
    """The house is still over the limit: a flap must not drop the help."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(CHARGE_AT))
    written = list(driver.calls)
    _lose_the_meter(limiter, clock, 4)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls == written
    assert executor.last_action == "discharge"
    _lose_the_meter(limiter, clock, 121)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[len(written) :] == [("set_state", ("hold", None, None))]


@pytest.mark.parametrize("limited", [False, True])
def test_a_running_charge_stops_when_the_meter_is_lost(limited: bool) -> None:  # noqa: FBT001
    """Nobody can match it to the house: the limiter's own or the loop's."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    limiter.enabled = limited
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(CHARGE_AT))
    assert executor.last_action == "charge"
    limiter.enabled = True
    _lose_the_meter(limiter, clock, 4)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[-1] == ("set_state", ("hold", None, None))
    assert executor.last_action == "hold"


def test_a_failed_stop_is_tried_again_without_the_meter() -> None:
    """After a failed write nothing is known, but the charge may still run."""

    class StopFails(FakeDriver):
        fail = False

        async def set_state(self, state: str, **kwargs: float | None) -> None:
            if self.fail:
                self.fail = False
                msg = "injected"
                raise DriverError(msg)
            await super().set_state(state, **kwargs)  # type: ignore[arg-type]

    driver = StopFails()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(CHARGE_AT))
    driver.fail = True
    _lose_the_meter(limiter, clock, 4)
    asyncio.run(executor.tick(CHARGE_AT))
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[-1] == ("set_state", ("hold", None, None))


def test_leaving_the_battery_alone_does_not_report_health() -> None:
    """Nothing was written, so a failing driver is still failing."""
    executor, limiter, clock = _limited(FakeDriver())
    executor.report_unavailable(DriverUnavailableError("injected"))
    _lose_the_meter(limiter, clock, 4)
    asyncio.run(executor.tick(CHARGE_AT))
    assert executor.healthy is False


def test_the_override_reports_no_action_it_does_not_know() -> None:
    """Off and without the meter: nothing written, nothing made up."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    executor.actuation_enabled = False
    _lose_the_meter(limiter, clock, 4)
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls == []
    assert executor.last_action == "unknown"
    assert executor.status == "ok (actuation disabled)"


def test_planned_discharge_is_uncapped() -> None:
    """Ponta arbitrage keeps covering the whole house."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(PONTA_AT))
    assert driver.calls == [
        ("set_discharge_limit", 2500.0),
        ("set_state", ("discharge", None, None)),
    ]


def test_handing_a_charge_back_restores_the_plans_target() -> None:
    """The loop's setpoint takes over through a full new CHARGE entry."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(CHARGE_AT))
    limiter.enabled = False
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[-3] == ("set_state", ("hold", None, None))
    assert driver.calls[-2][1][:2] == ("charge", 2000.0)
    assert executor.limit_charging is False


def test_a_failed_setpoint_is_written_again() -> None:
    """The real driver skips a repeated CHARGE; the retry must not rely on it."""

    class SetpointFails(FakeDriver):
        fail = False

        async def set_charge_power(self, watts: float) -> None:
            if self.fail:
                msg = "injected"
                raise DriverError(msg)
            await super().set_charge_power(watts)

    driver = SetpointFails()
    executor, limiter, clock = _limited(driver)
    _see(limiter, clock, 1200.0)
    asyncio.run(executor.tick(CHARGE_AT))
    driver.fail = True
    _see(limiter, clock, 1500.0, charge_w=1800.0)
    asyncio.run(executor.tick(CHARGE_AT))
    asyncio.run(executor.tick(CHARGE_AT))
    assert driver.calls[-2:] == [
        ("set_state", ("hold", None, None)),
        ("set_state", ("charge", 1500.0, 100.0)),
    ]


def test_actuation_off_keeps_the_limiter_from_writing() -> None:
    """The manual override outranks the power limit."""
    driver = FakeDriver()
    executor, limiter, clock = _limited(driver)
    executor.actuation_enabled = False
    _see(limiter, clock, 4300.0)
    asyncio.run(executor.tick(HOLD_AT))
    assert driver.calls == []


# --- the switch, day lengths and reported failures --------------------


@pytest.mark.parametrize("tick_while_off", [True, False])
def test_reenabling_replays_through_the_real_driver(tick_while_off: bool) -> None:  # noqa: FBT001
    """FakeDriver records repeats; the real one skips them unless told."""
    hass = _hass()
    executor = _executor(MarstekDriver(hass, ENTITIES))
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    first = list(hass.services.calls)
    hass.services.calls.clear()
    executor.actuation_enabled = False
    if tick_while_off:
        asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 15)))
    assert hass.services.calls == []
    executor.actuation_enabled = True
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 30)))
    assert hass.services.calls == first


def test_a_reported_write_failure_turns_healthy_off_until_a_replay() -> None:
    """The charge loop's failures count like the executor's own."""
    driver = FakeDriver()
    notes: list[str] = []
    executor = _executor(driver, notifications=notes)
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    executor.report_unavailable(DriverUnavailableError("3 failures"))
    assert executor.healthy is False
    assert len(notes) == 1
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 15)))
    assert executor.healthy is True
    assert len(driver.calls) == 2


@pytest.mark.parametrize(
    ("day", "n", "clock", "index"),
    [
        (date(2026, 3, 29), 92, "00:45", 3),
        (date(2026, 3, 29), 92, "02:00", 4),
        (date(2026, 3, 29), 92, "23:45", 91),
        (date(2026, 10, 25), 100, "00:45", 3),
        (date(2026, 10, 25), 100, "02:00", 12),
        (date(2026, 10, 25), 100, "23:45", 99),
        (date(2026, 1, 15), 96, "23:45", 95),
    ],
)
def test_the_tick_reads_the_plan_by_elapsed_quarters(
    day: date, n: int, clock: str, index: int
) -> None:
    """A switch day has 92 or 100 quarters, and the plan has them all."""
    charge = [0.0] * n
    charge[index] = 1000.0
    published = DynamicDayPlan(
        day=day,
        plan=Plan(charge_w=tuple(charge), discharge_w=(0.0,) * n),
        params=PARAMS,
        load_w=(1040.0,) * n,
        solar_w=(0.0,) * n,
    )
    executor = BatteryOptExecutor(
        driver=FakeDriver(),
        get_params=lambda: PARAMS,
        get_dynamic_plan=lambda: published,
        dynamic_enabled=True,
    )
    now = datetime.fromisoformat(f"{day}T{clock}")
    asyncio.run(executor.tick(now))
    assert executor.last_action == "charge"
    assert executor.current_action(now) == "charge"


@pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)])
@pytest.mark.parametrize("ups", [True, False])
def test_offline_plans_cover_the_whole_switch_day(day: date, ups: bool) -> None:  # noqa: FBT001
    """No prices published: the plans built here have the right length."""
    executor = _ups_executor(FakeDriver(), ups=[ups])
    asyncio.run(executor.tick(datetime(day.year, day.month, day.day, 23, 45)))
    assert executor.healthy is True
    assert len(executor.plan) == (92 if day.month == 3 else 100)


def test_a_repeated_autumn_hour_is_told_apart() -> None:
    """01:30 happens twice; the timestamps carry which one it is."""
    first = datetime(2026, 10, 25, 1, 30, tzinfo=TZ_PORTUGAL)
    assert quarter_index(first) == 6
    assert quarter_index(first.replace(fold=1)) == 10


def _unit(n: int) -> MarstekEntities:
    return MarstekEntities(
        mode_select=f"select.m{n}_mode",
        charge_power_number=f"number.m{n}_charge_power",
        rs485_switch=f"switch.m{n}_rs485",
        work_mode_select=f"select.m{n}_work_mode",
    )


def test_a_fleet_replays_every_unit_after_one_fails() -> None:
    """
    The unit that did enter CHARGE must get the replay's new setpoint.

    Otherwise it keeps the old one while the loop is told the new total.
    """
    hass = _hass()
    fleet = FleetDriver(
        [MarstekDriver(hass, _unit(1)), MarstekDriver(hass, _unit(2))],
        [5.0, 5.0],
        unit_max_w=2500.0,
    )
    entry_w = [2500.0]
    told: list[float] = []
    executor = BatteryOptExecutor(
        driver=fleet,
        get_params=lambda: PARAMS,
        get_charge_entry_w=lambda: entry_w[0],
        on_charge_entry=told.append,
    )
    send = hass.services.async_call
    failing = ["select.m2_mode"]

    async def flaky(domain: str, service: str, data: dict, *, blocking: bool) -> None:
        if data["entity_id"] in failing:
            msg = "modbus write failed"
            raise RuntimeError(msg)
        await send(domain, service, data, blocking=blocking)

    hass.services.async_call = flaky
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    assert executor.status.startswith("transient")
    failing.clear()
    entry_w[0] = 1800.0  # the house load rose meanwhile
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 15)))
    assert executor.status == "ok"
    setpoints = {
        data["entity_id"]: data["value"]
        for _domain, _service, data in hass.services.calls
        if "charge_power" in data["entity_id"]
    }
    assert told == [1800.0]
    assert sum(setpoints.values()) == 1800.0


class _SlowDriver(FakeDriver):
    """Each write takes a few turns of the loop, like a real Modbus write."""

    setpoint: float | None = None

    async def set_state(
        self,
        state: str,
        *,
        charge_power_w: float | None = None,
        target_soc_pct: float | None = None,
    ) -> None:
        """Record the transition, slowly, as the real sequence does."""
        for _ in range(5):
            await asyncio.sleep(0)
        if state == "charge":
            self.setpoint = charge_power_w
        await super().set_state(
            state, charge_power_w=charge_power_w, target_soc_pct=target_soc_pct
        )
        for _ in range(5):  # the SoC target and the mode are still to go
            await asyncio.sleep(0)

    async def set_charge_power(self, watts: float) -> None:
        """Record the setpoint that now holds."""
        self.setpoint = watts
        await super().set_charge_power(watts)


def test_the_loop_stays_out_while_the_limiter_takes_the_charge_over() -> None:
    """
    ADR-0013: once the limiter decides, the setpoint is its own.

    The handover takes seconds of writes. A meter event in the middle
    must not let the charge loop write its own, higher value last.
    """
    driver = _SlowDriver()
    clock = [1000.0]
    inputs = [(4400.0, 1400.0)]  # a 3 kW house, charging at 1400 W
    holder: dict[str, ChargePowerLoop] = {}
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        get_charge_entry_w=lambda: holder["loop"].entry_setpoint_w(clock[0]),
        on_charge_entry=lambda watts: holder["loop"].mark_written(watts, clock[0]),
    )
    loop = ChargePowerLoop(
        driver,
        get_inputs=lambda: (*inputs[0], 0.0),
        is_charging=lambda: (  # as wired in __init__.py
            executor.actuation_enabled
            and executor.last_action == "charge"
            and not executor.limit_charging
        ),
        clock=lambda: clock[0],
    )
    holder["loop"] = loop
    limiter = PowerLimiter(lambda: clock[0], p_max_w=2500.0)
    limiter.limit_w = 3000.0
    executor.power_limiter = limiter
    now = datetime(2026, 1, 15, 0, 0)

    async def scenario() -> None:
        await loop.on_update(clock[0])
        await executor.tick(now)
        assert driver.setpoint == 1400.0
        clock[0] += 70  # the house eases to 1 kW
        inputs[0] = (2400.0, 1400.0)
        limiter.observe(PowerSample(2400.0, 1400.0, clock[0], clock[0]))
        limiter.enabled = True
        tick = asyncio.ensure_future(executor.tick(now))
        for _ in range(17):  # the handover is on the wire
            await asyncio.sleep(0)
        await loop.on_update(clock[0])
        await tick

    asyncio.run(scenario())
    assert driver.setpoint == 2000.0  # 3000 W limit less the 1 kW house


def test_a_newer_dynamic_plan_replaces_the_one_in_use() -> None:
    """The coordinator re-solves through the day: actuate what it publishes."""

    def payload(discharge_at: int) -> DynamicDayPlan:
        base = _dynamic_payload(date(2026, 1, 15))
        discharge = [0.0] * 96
        discharge[discharge_at] = 500.0
        plan = Plan(charge_w=base.plan.charge_w, discharge_w=tuple(discharge))
        return dataclasses.replace(base, plan=plan)

    published = [payload(52)]  # discharge at 13:00
    executor = BatteryOptExecutor(
        driver=FakeDriver(),
        get_params=lambda: PARAMS,
        get_dynamic_plan=lambda: published[0],
        dynamic_enabled=True,
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 12, 45)))
    published[0] = payload(53)  # a refresh moves it to 13:15
    asyncio.run(executor.tick(datetime(2026, 1, 15, 13, 0)))
    assert executor.plan is published[0].plan
    assert executor.last_action == "hold"


def test_the_backstop_target_is_the_end_of_the_charge_window() -> None:
    """
    The battery has no watchdog: register 42011 is what stops a charge.

    One hour at 2000 W from the 27% floor: 2 kWh into the cells less the
    one-way loss, rounded up to a whole percent, plus the 2% margin.
    Anything higher lets a charge that lost its controller run on.
    """
    day = date(2026, 1, 15)
    driver = FakeDriver()
    executor = BatteryOptExecutor(
        driver=driver,
        get_params=lambda: PARAMS,
        dynamic_enabled=True,
        get_dynamic_plan=lambda: _dynamic_payload(day),
    )
    asyncio.run(executor.tick(datetime(2026, 1, 15, 0, 0)))
    end_kwh = PARAMS.cap_min_kwh + 2.0 * PARAMS.eta_one_way
    expected = math.ceil(end_kwh / PARAMS.cap_usable_kwh * 100) + 2.0
    assert 60.0 < expected < 75.0
    assert driver.calls == [("set_state", ("charge", 2000.0, expected))]
