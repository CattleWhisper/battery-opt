"""
15-minute executor: applies the current interval's battery state.

Phase 1 runs the static seasonal plan. Task 12 (shipped 2026-08-13,
dry-run default ON): with `dynamic_enabled`, the executor instead
adopts the coordinator's validated capped-greedy plan for the day
(`DynamicDayPlan` — the plan together with the params and load/solar
vectors it was built with, so re-validation cannot produce false
violations), falling back to the chained static whenever no dynamic
plan exists yet; a fallback day upgrades to the greedy on the first
tick after the coordinator publishes it, and every later tick takes
the newest published plan (the coordinator solves again through the
day). An invalid dynamic plan is
demoted to static, never actuated (decision 6 fail-closed). Every
tick re-validates the whole plan against C-1..C-7 before touching the
battery (spec §11) — an invalid plan means no actuation at all.

ADR-0006 state machine, ADR-0007 states-only plan: each interval maps
to CHARGE, HOLD or DISCHARGE — the plan's power vectors are pure
state selectors. Both run-time magnitudes are closed loops: discharge
is the firmware's anti-feed, charge power is owned by the
charge-power loop (charge_loop.py) from CHARGE entry to exit; the
executor only supplies the entry setpoint the loop hands it.
Transition sequences live in the driver; the executor issues
`set_state` only on decision changes (spec §8: write once, rewrite on
change).

The reserve floor is the battery's to manage (owner decision
2026-08-07): the plan honours C-4 in its model, but at run time the
floor is enforced by the firmware discharge cutoff where the register
exists — on the Venus E V3 (register MISSING upstream) by the
device's own internal minimum. The executor reads no SoC and runs no
floor guard.

Health policy (spec §9): the driver's third consecutive failure
(DriverUnavailableError) flips `healthy` off and notifies once; a
later fully-successful tick restores it. Transient failures below the
limit keep `healthy` on — the next tick retries, and the commanded
state is forgotten so the full transition replays. The plan rebuilds
at date change, seeded at the previous weekday's PLANNED end SoC
(virtual day-chaining, `core.static_schedule.chained_start_soc`) —
without it the summer schedule could never discharge, since its
charge window sits after the morning ponta. The plan stays a
schedule, not a tracker: the seed is the model rolled forward, and
no SoC is ever read.

UPS mode (ADR-0011) overrides all of the above while its switch is
on: the executor actuates a plan that charges on the day's cheapest
energy and NEVER discharges, so the pack stays available as backup.
The flag is read live on every tick, and the fallback when no UPS
plan has been published is another UPS plan — never the static
schedule, which discharges.

Power limit (ADR-0013): when the limiter has a decision it replaces the
planned state for that tick, UPS mode included. The plan itself is
untouched and resumes as soon as the limiter steps aside. Without
sensor readings the limiter says "keep": the battery is left as it is,
except that a running charge stops.

This module is HA-free like the driver: the quarter-hour timer and
the notification service live in the integration __init__; tests
drive tick() directly.
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
from typing import TYPE_CHECKING, Literal

from .charge_loop import CHARGE_FALLBACK_W
from .const import BASE_LOAD_W
from .core.calendar import quarter_index, quarters_in_day
from .core.plan import (
    BatteryParams,
    Plan,
    armable_soc_kwh,
    soc_trajectory,
    validate_plan,
)
from .core.static_schedule import chained_start_soc, static_plan
from .core.tariff import DEFAULT_TARIFF
from .core.ups import ups_plan, ups_start_soc_kwh
from .driver import DriverError, DriverUnavailableError
from .power_limit import LimitDecision

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import date, datetime

    from .core.tariff import Tariff
    from .driver import BatteryDriver, BatteryState
    from .power_limit import PowerLimiter

    PlanFactory = Callable[
        [date, Sequence[float], Sequence[float], BatteryParams], Plan
    ]

# charge_to_soc backstop margin: slightly above the planned end-of-
# window SoC so the firmware stop never truncates the plan itself.
BACKSTOP_MARGIN_PCT = 2.0

Action = Literal["charge", "discharge", "hold", "unknown"]

# What the executor is actuating: the fixed seasonal schedule
# (dry-run / Phase 1), the coordinator's greedy (Task 12 live), or
# static because no trustworthy greedy exists for today. The two ups*
# sources are ADR-0011: the coordinator's price-ranked UPS plan, or
# the executor's own TAR-ranked one when no published plan applies.
PlanSource = Literal["static", "greedy", "static-fallback", "ups", "ups-fallback"]

# Sources that carry the ADR-0011 guarantee of never discharging.
UPS_SOURCES: frozenset[PlanSource] = frozenset({"ups", "ups-fallback"})


@dataclasses.dataclass(frozen=True)
class DynamicDayPlan:
    """
    A day's validated greedy plan with the inputs it was built with.

    The coordinator publishes this (Task 12); the executor validates
    against the SAME params and load/solar vectors — validating a
    greedy plan against the executor's own flat load would produce
    false C-1 violations wherever the forecast exceeds it.
    """

    day: date
    plan: Plan
    params: BatteryParams
    load_w: tuple[float, ...]
    solar_w: tuple[float, ...]
    # ADR-0011: True when this is a UPS plan. The executor adopts a
    # published plan only when this MATCHES its own live UPS flag —
    # without the check, the gap between flipping the switch and the
    # coordinator's next refresh would actuate the arbitrage plan
    # that is still published, discharging the reserve.
    ups: bool = False


class BatteryOptExecutor:
    """Applies the day's plan interval by interval through the driver."""

    # The two ADR-0007 hooks push the count past the limit; grouping
    # them into a config object would obscure a simple wiring surface.
    def __init__(  # noqa: PLR0913
        self,
        driver: BatteryDriver,
        get_params: Callable[[], BatteryParams],
        plan_factory: PlanFactory | None = None,
        notify: Callable[[str], None] | None = None,
        get_charge_entry_w: Callable[[], float] | None = None,
        on_charge_entry: Callable[[float], None] | None = None,
        get_dynamic_plan: Callable[[], DynamicDayPlan | None] | None = None,
        get_measured_start_soc: Callable[[date], float | None] | None = None,
        get_ups_mode: Callable[[], bool] | None = None,
        *,
        dynamic_enabled: bool = False,
        tariff: Tariff = DEFAULT_TARIFF,
    ) -> None:
        """
        Wire the driver and the coordinator-backed data sources.

        ADR-0007: the plan carries states only. `get_charge_entry_w`
        supplies the setpoint written on CHARGE entry — the charge-power
        loop's current value when the loop is wired, the conservative
        static fallback otherwise; `on_charge_entry` tells the loop what
        was written so its deadband baseline matches reality.

        Task 12: `dynamic_enabled` (config `dry_run` inverted; dry-run
        is the default) makes the executor actuate the coordinator's
        greedy plan from `get_dynamic_plan`, with static as fallback.

        ADR-0010: `get_measured_start_soc` returns the day's measured
        midnight seed, or None to keep the modelled chain. Injected
        rather than read here so the SoC lives in exactly one place
        (`soc_sync.py`) and the executor stays unit-testable without
        a live sensor.

        ADR-0011: `get_ups_mode` is read LIVE on every tick, never
        cached at construction — the switch must take effect on the
        next tick whatever the coordinator has published.

        ADR-0012: `tariff` shapes the offline plans — the static
        schedule's calendar and discharge periods, and the UPS ranking.
        `get_ups_mode` must already fold in a flat tariff (the
        coordinator's `ups_active`).
        """
        self._driver = driver
        self._get_params = get_params
        self._tariff = tariff
        self._plan_factory: PlanFactory = plan_factory or (
            lambda day, load, solar, params: static_plan(
                day, load, solar, params, tariff=tariff
            )
        )
        self._notify = notify or (lambda _message: None)
        self._get_charge_entry_w = get_charge_entry_w or (lambda: CHARGE_FALLBACK_W)
        self._on_charge_entry = on_charge_entry or (lambda _watts: None)
        self._get_dynamic_plan = get_dynamic_plan or (lambda: None)
        self._get_measured_start_soc = get_measured_start_soc or (lambda _day: None)
        self._get_ups_mode = get_ups_mode or (lambda: False)
        self.dynamic_enabled = dynamic_enabled
        self._listeners: list[Callable[[], None]] = []
        self.healthy = False
        self.status = "no tick yet"
        self._unhealthy_notified = False
        self.last_action: Action = "unknown"
        self.plan: Plan | None = None
        self.plan_day: date | None = None
        self.plan_source: PlanSource = "static"
        self._plan_params: BatteryParams | None = None
        # The vectors the CURRENT plan was built with — validation must
        # use these (a dynamic plan carries its own).
        self._plan_load_w: list[float] = []
        self._plan_solar_w: list[float] = []
        # A dynamic plan demoted by tick-time validation; the identity
        # check stops re-adopting the same object every tick while the
        # coordinator's next refresh (a new object) retries cleanly.
        self._rejected_dynamic: Plan | None = None
        self._demote_notified_day: date | None = None
        # Last state the driver confirmed; None forces a full apply.
        self._commanded_state: BatteryState | None = None
        # Manual override (switch.battery_opt_executor_actuation):
        # False = keep computing everything, skip the driver writes.
        self._actuation_enabled = True
        # ADR-0013: set by the shell when its entities are configured.
        self.power_limiter: PowerLimiter | None = None
        # Net charge last commanded for the limiter (charge-positive);
        # None = the plan is in control.
        self._limit_command_w: float | None = None
        # Ticks also come from meter events now, so they can overlap.
        self._tick_lock = asyncio.Lock()
        self._stopped = False

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a state-change callback; returns the remover."""
        self._listeners.append(listener)

        def _remove() -> None:
            self._listeners.remove(listener)

        return _remove

    @property
    def actuation_enabled(self) -> bool:
        """Whether the driver may write (the manual override switch)."""
        return self._actuation_enabled

    @actuation_enabled.setter
    def actuation_enabled(self, enabled: bool) -> None:
        self._actuation_enabled = enabled
        if not enabled:
            # The owner may now change anything on the battery: forget
            # what it was told, so re-enabling replays the FULL
            # transition even if no tick runs in between.
            self._commanded_state = None
            self._limit_command_w = None
            self._driver.invalidate()

    def report_unavailable(self, err: DriverUnavailableError) -> None:
        """Take in repeated write failures seen by the charge loop."""
        self._commanded_state = None  # unknown: replay next tick
        self._set_health(healthy=False, status=f"driver unavailable: {err}")

    def _set_health(self, *, healthy: bool, status: str) -> None:
        # Notify once per stretch of bad health, including one that
        # starts before the first healthy tick.
        went_unhealthy = not healthy and not self._unhealthy_notified
        self._unhealthy_notified = not healthy
        changed = (healthy, status) != (self.healthy, self.status)
        self.healthy = healthy
        self.status = status
        if went_unhealthy:
            self._notify(f"battery_opt unhealthy: {status}")
        if changed:
            for listener in self._listeners:
                listener()

    def _ensure_plan(self, now: datetime) -> tuple[Plan, BatteryParams]:
        today = now.date()
        ups = self._get_ups_mode()
        cached = (
            self.plan is not None
            and self._plan_params is not None
            and self.plan_day == today
            # A regime change invalidates today's cache outright: the
            # switch must not wait for the date to roll over.
            and (self.plan_source in UPS_SOURCES) == ups
        )
        if ups:
            return self._ensure_ups(today, cached=cached)
        if cached and not self.dynamic_enabled:
            return self.plan, self._plan_params
        if self.dynamic_enabled:
            # Asked on every tick, like the UPS plan: the coordinator
            # solves again through the day and the battery must follow
            # what the sensors show.
            dynamic = self._get_dynamic_plan()
            if (
                dynamic is not None
                and dynamic.day == today
                and dynamic.plan is not self._rejected_dynamic
            ):
                self.plan = dynamic.plan
                self.plan_day = today
                self._plan_params = dynamic.params
                self._plan_load_w = list(dynamic.load_w)
                self._plan_solar_w = list(dynamic.solar_w)
                self.plan_source = "greedy"
                return dynamic.plan, dynamic.params
            if cached:
                # Keep today's plan: the static fallback until the
                # coordinator publishes a greedy (the 00:00 tick comes
                # before the 00:00:30 refresh), or the greedy in use
                # when nothing newer is on offer.
                return self.plan, self._plan_params
        return self._build_static(today)

    def _ensure_ups(self, today: date, *, cached: bool) -> tuple[Plan, BatteryParams]:
        """Adopt the published UPS plan, else build the offline one."""
        dynamic = self._get_dynamic_plan()
        # `ups` must match: a plan published before the switch was
        # flipped is an arbitrage plan and would discharge. The
        # identity check is the greedy path's: without it a published
        # plan that tick-time validation rejected would be re-adopted
        # and re-demoted on every tick, while the coordinator's next
        # refresh (a new object) still retries cleanly.
        if (
            dynamic is not None
            and dynamic.day == today
            and dynamic.ups
            and dynamic.plan is not self._rejected_dynamic
        ):
            self.plan = dynamic.plan
            self.plan_day = today
            self._plan_params = dynamic.params
            self._plan_load_w = list(dynamic.load_w)
            self._plan_solar_w = list(dynamic.solar_w)
            self.plan_source = "ups"
            return dynamic.plan, dynamic.params
        if cached:
            # Today's offline plan stands; it upgrades to the
            # price-ranked one on the first tick after the coordinator
            # publishes it.
            return self.plan, self._plan_params
        return self._build_ups(today)

    @staticmethod
    def _flat_day(day: date) -> tuple[list[float], list[float]]:
        """Load and solar for the offline plans, as long as the day is."""
        n = quarters_in_day(day)
        return [BASE_LOAD_W] * n, [0.0] * n

    def _build_ups(self, today: date) -> tuple[Plan, BatteryParams]:
        """
        Build the offline UPS plan: TAR-ranked, no prices needed.

        Seeded by `ups_start_soc_kwh` — the measured midnight SoC when
        ADR-0010 has one, else the reserve floor — the same rule the
        coordinator applies, so the two paths cannot disagree about
        where the battery is.
        """
        base = self._get_params()
        params = dataclasses.replace(
            base,
            soc_start_kwh=ups_start_soc_kwh(self._get_measured_start_soc(today), base),
        )
        load_w, solar_w = self._flat_day(today)
        self.plan = ups_plan(today, load_w, params, tariff=self._tariff)
        self.plan_day = today
        self._plan_params = params
        self._plan_load_w = load_w
        self._plan_solar_w = solar_w
        self.plan_source = "ups-fallback"
        return self.plan, params

    def _build_static(self, today: date) -> tuple[Plan, BatteryParams]:
        # Virtual day-chaining: seed today from the previous weekday's
        # PLANNED end SoC — the summer schedule can only discharge in
        # its morning ponta if yesterday's midday charge carries over
        # (in winter the previous day ends drained, so the seed IS the
        # floor). Still a schedule, not a tracker: this rolls the
        # plan's own model forward, no SoC readback (ADR-0008). The
        # seeded params are kept so validation and the published SoC
        # trajectory use the same start the plan was built with.
        # Under DYNAMIC actuation (Task 12 follow-up, owner 2026-08-13)
        # the fallback seeds at the floor instead: the greedy that
        # actuated yesterday ends its day at the floor by construction,
        # so the static chain's "full" seed would model energy the
        # battery does not have.
        base = self._get_params()
        load_w, solar_w = self._flat_day(today)
        # ADR-0010: the measured midnight seed outranks both regime
        # defaults. Under static actuation this is what stops the
        # ponta discharge ending on modelled-empty while the real
        # battery still holds usable charge above the floor. None
        # (no sensor, stale reading, past the capture window) keeps
        # the modelled chain exactly as before.
        start = self._get_measured_start_soc(today)
        if start is None:
            start = (
                base.cap_min_kwh
                if self.dynamic_enabled
                else chained_start_soc(
                    today, load_w, solar_w, base, tariff=self._tariff
                )
            )
        if not self._tariff.is_dynamic:
            start = armable_soc_kwh(start, base)  # ADR-0014: held quarters
        params = dataclasses.replace(base, soc_start_kwh=start)
        self.plan = self._plan_factory(today, load_w, solar_w, params)
        self.plan_day = today
        self._plan_params = params
        self._plan_load_w = load_w
        self._plan_solar_w = solar_w
        self.plan_source = "static-fallback" if self.dynamic_enabled else "static"
        return self.plan, params

    def planned_soc_trajectory(self) -> list[float] | None:
        """
        Planned SoC in kWh at interval boundaries (97 values).

        Display only (the SoC forecast sensor): includes the measured
        standby drain so the line tracks the real battery. The
        firmware backstop target below stays flow-only — lowering the
        charge-to-SoC ceiling by the drain would under-charge.
        """
        if self.plan is None or self._plan_params is None:
            return None
        return soc_trajectory(self.plan, self._plan_params, include_self_discharge=True)

    def current_action(self, now: datetime) -> Action:
        """Return what the plan does in the interval containing `now`."""
        if self.plan is None or self.plan_day != now.date():
            return "unknown"
        index = quarter_index(now)
        if index >= len(self.plan):
            return "unknown"
        # ADR-0007: the plan's power vectors are pure state selectors.
        if self.plan.charge_w[index] > 0:
            return "charge"
        if self.plan.discharge_w[index] > 0:
            return "discharge"
        return "hold"

    def _charge_window_target_pct(
        self, plan: Plan, params: BatteryParams, index: int
    ) -> float:
        """
        Planned end-of-window SoC as a firmware backstop target.

        A window that reaches midnight goes on into tomorrow's plan, and
        the target is written only on entry: aim for a full battery, or
        the rest of the window would stop at today's part.
        """
        end = index
        while end < len(plan) and plan.charge_w[end] > 0:
            end += 1
        if end == len(plan):
            return 100.0
        soc_end_kwh = soc_trajectory(plan, params)[end]
        pct = math.ceil(soc_end_kwh / params.cap_usable_kwh * 100.0)
        return min(100.0, pct + BACKSTOP_MARGIN_PCT)

    @property
    def limit_charging(self) -> bool:
        """Whether the power limiter, not the charge loop, owns the setpoint."""
        return self._limit_command_w is not None and self._limit_command_w > 0

    async def _apply_plan(
        self, desired: Action, plan: Plan, params: BatteryParams, index: int
    ) -> None:
        """Apply the planned state; a planned discharge runs uncapped."""
        if self.limit_charging and self._commanded_state == desired == "charge":
            await self._pause_charge()
        self._limit_command_w = None
        if desired != self._commanded_state:
            # ADR-0007: entry power comes from the charge-power
            # loop (or its fallback), never from the plan; within
            # CHARGE the loop owns every subsequent setpoint.
            entry_w = self._get_charge_entry_w() if desired == "charge" else None
            target = (
                self._charge_window_target_pct(plan, params, index)
                if desired == "charge"
                else None
            )
            await self._driver.set_state(
                desired,
                charge_power_w=entry_w,
                target_soc_pct=target,
            )
            self._commanded_state = desired
            if entry_w is not None:
                self._on_charge_entry(entry_w)
        limiter = self.power_limiter
        if limiter is not None and (desired == "discharge" or not limiter.enabled):
            # Last, so a support that just ended is stopped before its
            # cap is lifted. With the mode on, a charge or hold leaves
            # the cap for the next support: every write may wear flash.
            await self._driver.set_discharge_limit(limiter.p_max_w)

    @property
    def discharge_limit_writes(self) -> int:
        """Anti-feed cap writes sent since startup."""
        return self._driver.discharge_limit_writes

    async def _apply_limit(
        self,
        decision: LimitDecision,
        plan: Plan,
        params: BatteryParams,
        index: int,
    ) -> None:
        """
        Apply a power-limit decision (ADR-0013).

        It charges only where the plan does, to the plan's own target.
        The cap lands before anti-feed engages, so the battery never
        serves the whole house in between.
        """
        limiter = self.power_limiter
        state, watts = decision.state, decision.power_w
        net_charge_w = watts if state == "charge" else -watts
        # Meter events arrive every few seconds: only a CHANGE is a new
        # command, or the battery reading would never count as settled.
        changed = (
            state != self._commanded_state or net_charge_w != self._limit_command_w
        )
        if not changed:
            return
        # Marked before and after: a write takes seconds, and readings
        # keep coming while the battery is already following it.
        limiter.mark_command(net_charge_w)
        adjusting = self._commanded_state == "charge" and self.limit_charging
        # Owned from here on: the writes below take seconds, and the
        # charge loop must not put its own setpoint on top of them.
        self._limit_command_w = net_charge_w
        if state == "charge":
            if adjusting:
                await self._driver.set_charge_power(watts)
            else:
                # Through HOLD: the driver skips a repeated CHARGE, which
                # after a failed write would lose the new setpoint, and
                # it writes the SoC target only on entry.
                await self._pause_charge()
                await self._driver.set_state(
                    "charge",
                    charge_power_w=watts,
                    target_soc_pct=self._charge_window_target_pct(plan, params, index),
                )
        else:
            if state == "discharge":
                await self._driver.set_discharge_limit(watts)
            if state != self._commanded_state:
                await self._driver.set_state(state)
        self._commanded_state = state
        limiter.mark_command(net_charge_w)

    def _forget_commands(self) -> None:
        """
        Replay the next order in full, on every unit.

        In a fleet the units that did obey would otherwise skip the
        replay and keep the setpoint of the failed attempt.
        """
        self._commanded_state = None
        self._driver.invalidate()

    async def _pause_charge(self) -> None:
        """
        Drop to HOLD so the next CHARGE entry is written in full.

        The driver skips a repeated CHARGE, so the setpoint and the SoC
        target of a new owner reach the battery only through an entry.
        """
        await self._driver.set_state("hold")
        self._commanded_state = "hold"

    async def tick(self, now: datetime) -> None:
        """Validate, then apply the current interval's battery state."""
        async with self._tick_lock:
            if not self._stopped:
                await self._tick(now)

    async def async_stop(self) -> bool:
        """
        End a running charge and send nothing more (the entry unloads).

        The battery has no watchdog: left alone it would charge on to
        its target with nobody matching the power to the house load.
        Any other state is safe to leave. True if it was charging.
        """
        async with self._tick_lock:
            self._stopped = True
            self.last_action = "hold"  # silences the charge loop
            if not self.actuation_enabled:
                return False  # the owner drives the battery
            try:
                return await self._driver.stop_charge()
            except DriverError as err:
                self._notify(
                    "battery_opt was unloaded but could not stop the charge "
                    f"({err}); the battery may still be charging, check it"
                )
                return True

    async def _tick(self, now: datetime) -> None:
        plan, plan_params = self._ensure_plan(now)
        violations = validate_plan(
            plan, self._plan_load_w, self._plan_solar_w, plan_params
        )
        if violations and self.plan_source in {"greedy", "ups"}:
            # Task 12 fail-closed (decision 6): an invalid published
            # plan is demoted to one this executor built itself, never
            # actuated. Cannot happen by construction — the
            # coordinator only publishes validated plans — so it is
            # belt-and-braces; notify at most once a day to avoid a
            # chatty pathological loop. ADR-0011: a UPS plan demotes
            # to the offline UPS plan, NOT to the static schedule —
            # falling out of the mode would discharge the reserve the
            # owner asked to keep.
            self._rejected_dynamic = plan
            ups = self.plan_source == "ups"
            if self._demote_notified_day != now.date():
                self._demote_notified_day = now.date()
                self._notify(
                    f"battery_opt: dynamic plan invalid ({violations[0]}); "
                    f"falling back to the {'offline UPS' if ups else 'static'} "
                    "schedule"
                )
            plan, plan_params = (
                self._build_ups(now.date()) if ups else self._build_static(now.date())
            )
            violations = validate_plan(
                plan, self._plan_load_w, self._plan_solar_w, plan_params
            )
        if violations:
            self._set_health(healthy=False, status=f"invalid plan: {violations[0]}")
            return
        index = quarter_index(now)
        desired: Action = (
            "charge"
            if plan.charge_w[index] > 0
            else "discharge"
            if plan.discharge_w[index] > 0
            else "hold"
        )
        limiter = self.power_limiter
        decision = None if limiter is None else limiter.decide(desired)
        keep = decision is not None and decision.state == "keep"
        # Not `_commanded_state`: a failed stop forgets that one.
        if keep and self.last_action == "charge":
            keep, decision = False, LimitDecision("hold")
        if not self.actuation_enabled:
            # Manual override: everything above still ran (plan and
            # validation) — only the driver write is skipped. A tick
            # already running when the switch went off may have set the
            # commanded state again: forget it here too.
            self._commanded_state = None
            self._limit_command_w = None
            self._driver.invalidate()
            if not keep:
                self.last_action = desired if decision is None else decision.state
            self._set_health(healthy=True, status="ok (actuation disabled)")
            return
        if keep:
            return
        try:
            if decision is not None:
                await self._apply_limit(decision, plan, plan_params, index)
                desired = decision.state
            else:
                await self._apply_plan(desired, plan, plan_params, index)
        except DriverUnavailableError as err:
            self._forget_commands()
            self._set_health(healthy=False, status=f"driver unavailable: {err}")
            return
        except DriverError as err:
            # Below the three-strike limit: retry next tick, stay as-is.
            self._forget_commands()
            self.status = f"transient driver error: {err}"
            return
        self.last_action = desired
        self._set_health(healthy=True, status="ok")
