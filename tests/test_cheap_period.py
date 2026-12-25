"""
Held charge through the low-price period (ADR-0014).

On a tariff that does not follow the hourly market the battery stays in
CHARGE for the WHOLE low-price period, every day, so the firmware makes
up the standby loss. These tests pin which quarters those are and that
every plan builder honours them.
"""

from __future__ import annotations

import dataclasses
import random
from datetime import date, timedelta

import pytest

from custom_components.battery_opt.core.calendar import (
    interval_starts,
    period,
    quarters_in_day,
)
from custom_components.battery_opt.core.cheap_period import cheap_period, hold_charge
from custom_components.battery_opt.core.optimiser import solve_held
from custom_components.battery_opt.core.plan import (
    ARMED_CHARGE_KWH,
    ARMING_HEADROOM_KWH,
    BatteryParams,
    Plan,
    armable_soc_kwh,
    soc_trajectory,
    validate_plan,
)
from custom_components.battery_opt.core.prices import bi_table, flat_table, tri_table
from custom_components.battery_opt.core.static_schedule import (
    chained_start_soc,
    static_plan,
)
from custom_components.battery_opt.core.tariff import DEFAULT_TARIFF, Tariff
from custom_components.battery_opt.core.ups import ups_plan

PARAMS = BatteryParams(self_discharge_w=19.0)
FULL_KWH = PARAMS.cap_usable_kwh - ARMING_HEADROOM_KWH

FLAT = Tariff(pricing="fixa", option="simples", energy_by_period=flat_table(0.142))
BI = Tariff(pricing="fixa", option="bi", energy_by_period=bi_table(0.10, 0.18))
TRI = Tariff(pricing="fixa", option="tri", energy_by_period=tri_table(0.11, 0.14, 0.28))
TRI_DAILY = dataclasses.replace(TRI, cycle="diario", name="")
MEDIA = Tariff(pricing="indexada_media", option="tri")
HELD_TARIFFS = [FLAT, BI, TRI, TRI_DAILY, MEDIA]
PERIODIC = [BI, TRI, TRI_DAILY, MEDIA]

WEEKDAY = date(2026, 1, 14)
SUNDAY = date(2026, 1, 18)
# Winter, summer, a weekend and both DST switches (92 and 100 quarters).
DAYS = [
    WEEKDAY,
    date(2026, 1, 17),
    SUNDAY,
    date(2026, 6, 16),
    date(2026, 3, 29),
    date(2026, 10, 25),
]


def _load(day: date, watts: float = 1040.0) -> list[float]:
    return [watts] * quarters_in_day(day)


def _seeded(soc_kwh: float) -> BatteryParams:
    return dataclasses.replace(PARAMS, soc_start_kwh=armable_soc_kwh(soc_kwh, PARAMS))


def _prices(day: date, tariff: Tariff) -> list[float]:
    rates = tariff.rates(day)
    n = quarters_in_day(day)
    return [rates[period(w, tariff.calendars)] for w in interval_starts(day, n)]


def _hours(day: date, cheap: list[bool]) -> set[int]:
    return {
        when.hour
        for when, low in zip(interval_starts(day, len(cheap)), cheap, strict=True)
        if low
    }


# --- which quarters are cheap ---------------------------------------------


@pytest.mark.parametrize(
    ("tariff", "day", "hours"),
    [
        (FLAT, WEEKDAY, set(range(24))),
        (TRI, WEEKDAY, set(range(7))),
        (BI, WEEKDAY, set(range(7))),
        (TRI, SUNDAY, set(range(24))),
        (TRI_DAILY, WEEKDAY, {22, 23, *range(8)}),
        (MEDIA, WEEKDAY, set(range(7))),
    ],
)
def test_the_cheap_period_is_the_whole_lowest_price_group(
    tariff: Tariff, day: date, hours: set[int]
) -> None:
    """All of vazio, or the whole day when every quarter costs the same."""
    assert _hours(day, cheap_period(day, 96, PARAMS, tariff)) == hours


def test_real_prices_outrank_the_tar_ranking() -> None:
    """A Média month can make cheias the cheapest group."""
    prices = [0.12] * 28 + [0.09] * 68
    cheap = cheap_period(WEEKDAY, 96, PARAMS, MEDIA, prices)
    assert cheap == [False] * 28 + [True] * 68


def test_an_hourly_market_tariff_has_no_cheap_period() -> None:
    """Horária moves every quarter: its plans stay as they were."""
    assert not any(cheap_period(WEEKDAY, 96, PARAMS, DEFAULT_TARIFF))
    assert DEFAULT_TARIFF.is_dynamic
    assert not any(tariff.is_dynamic for tariff in HELD_TARIFFS)


def test_holding_skips_discharges_and_quarters_without_room() -> None:
    """C-7 and C-3: only an idle quarter with room to charge is held."""
    plan = Plan(charge_w=(0.0, 0.0, 500.0, 0.0), discharge_w=(0.0, 300.0, 0.0, 0.0))
    held = hold_charge(plan, [True] * 4, [1000.0, 1000.0, 1000.0, 4400.0], PARAMS)
    armed_w = ARMED_CHARGE_KWH / PARAMS.interval_hours * 1000
    assert held.charge_w == (armed_w, 0.0, 500.0, 0.0)
    assert held.discharge_w == plan.discharge_w
    assert hold_charge(plan, [False] * 4, [1000.0] * 4, PARAMS) == plan


def test_a_seed_leaves_room_for_the_held_quarters() -> None:
    """A measured 100% must not fail C-5 on the first held quarter."""
    assert armable_soc_kwh(5.0, PARAMS) == FULL_KWH
    assert armable_soc_kwh(3.0, PARAMS) == 3.0
    assert armable_soc_kwh(0.5, PARAMS) == PARAMS.cap_min_kwh


# --- every plan holds it --------------------------------------------------


@pytest.mark.parametrize("tariff", HELD_TARIFFS)
@pytest.mark.parametrize("start_kwh", [PARAMS.cap_min_kwh, 3.0, 5.0])
def test_ups_charges_through_the_whole_cheap_period(
    tariff: Tariff, start_kwh: float
) -> None:
    """Every cheap quarter is CHARGE, nothing else is, and none discharges."""
    for day in DAYS:
        load = _load(day)
        params = _seeded(start_kwh)
        plan = ups_plan(day, load, params, tariff=tariff)
        cheap = cheap_period(day, len(load), params, tariff)
        assert [w > 0 for w in plan.charge_w] == cheap, day
        assert set(plan.discharge_w) == {0.0}
        assert validate_plan(plan, load, [0.0] * len(load), params) == []
        assert soc_trajectory(plan, params)[-1] == pytest.approx(5.0, abs=2e-3)


def test_ups_goes_past_the_cheap_period_when_it_cannot_refill_in_it() -> None:
    """A full reserve matters more than the price of the last kWh."""
    load = [4200.0] * 28 + [1040.0] * 68  # 200 W of room all through vazio
    params = _seeded(PARAMS.cap_min_kwh)
    plan = ups_plan(WEEKDAY, load, params, tariff=TRI)
    assert all(w > 0 for w in plan.charge_w[:28])
    assert soc_trajectory(plan, params)[-1] == pytest.approx(5.0, abs=2e-3)


@pytest.mark.parametrize("tariff", PERIODIC)
@pytest.mark.parametrize("start_kwh", [PARAMS.cap_min_kwh, 3.0, 5.0])
def test_the_static_schedule_holds_the_whole_cheap_period(
    tariff: Tariff, start_kwh: float
) -> None:
    """Weekends and summer too: full at the end of every cheap stretch."""
    for day in DAYS:
        load = _load(day)
        params = _seeded(start_kwh)
        plan = static_plan(day, load, [0.0] * len(load), params, tariff=tariff)
        cheap = cheap_period(day, len(load), params, tariff)
        assert [w > 0 for w in plan.charge_w] == cheap, day
        assert validate_plan(plan, load, [0.0] * len(load), params) == []
        soc = soc_trajectory(plan, params)
        last = max(i for i, low in enumerate(cheap) if low)
        assert soc[last + 1] == pytest.approx(5.0, abs=2e-3), day


def test_the_static_schedule_still_discharges_in_the_dear_periods() -> None:
    """Holding must not cost the arbitrage the schedule exists for."""
    for day in (WEEKDAY, date(2026, 6, 16)):
        load = _load(day)
        params = _seeded(5.0)
        plan = static_plan(day, load, [0.0] * 96, params, tariff=TRI)
        served = {
            period(when, TRI.calendars)
            for when, w in zip(interval_starts(day, 96), plan.discharge_w, strict=True)
            if w > 0
        }
        assert served == {"ponta"}
        assert sum(plan.discharge_w) * 0.25 / 1000 > 3.0


def test_one_price_all_day_is_never_discharged_into() -> None:
    """A bi contract with equal prices has nothing to sell into."""
    equal = Tariff(pricing="fixa", option="bi", energy_by_period=bi_table(0.15, 0.15))
    plan = static_plan(WEEKDAY, _load(WEEKDAY), [0.0] * 96, _seeded(5.0), tariff=equal)
    assert all(w > 0 for w in plan.charge_w)
    assert set(plan.discharge_w) == {0.0}


def test_days_chain_from_the_night_before() -> None:
    """Held on Sunday, so Monday opens full: no weekend drain, no floor."""
    monday = date(2026, 1, 19)
    for tariff in (TRI, FLAT):
        seed = chained_start_soc(
            monday, _load(monday), [0.0] * 96, PARAMS, tariff=tariff
        )
        assert seed == pytest.approx(FULL_KWH, abs=1e-6), tariff.key
    # A Tuesday follows a day that ended with ponta: the floor, drained.
    tuesday = monday + timedelta(days=1)
    seed = chained_start_soc(tuesday, _load(tuesday), [0.0] * 96, PARAMS, tariff=TRI)
    assert seed < 3.0


# --- the optimiser --------------------------------------------------------


@pytest.mark.parametrize("tariff", PERIODIC)
@pytest.mark.parametrize("start_kwh", [PARAMS.cap_min_kwh, 3.0, 5.0])
def test_the_optimiser_holds_and_refills_in_the_cheap_period(
    tariff: Tariff, start_kwh: float
) -> None:
    """Also on a day with nothing to serve, and never discharging in it."""
    for day in DAYS:
        load = _load(day)
        params = dataclasses.replace(_seeded(start_kwh), wear_cost_eur_kwh=0.0467)
        cheap = cheap_period(day, len(load), params, tariff)
        prices = _prices(day, tariff)
        plan = solve_held(prices, load, [0.0] * len(load), params).plan
        assert validate_plan(plan, load, [0.0] * len(load), params) == []
        for i, low in enumerate(cheap):
            if low:
                assert plan.charge_w[i] > 0, (day, i)
                assert plan.discharge_w[i] == 0
        first_dear = cheap.index(False) if False in cheap else len(cheap)
        soc = soc_trajectory(plan, params)
        assert soc[first_dear] == pytest.approx(5.0, abs=2e-3), day


def test_the_optimiser_never_sells_below_the_refill_price() -> None:
    """
    Energy left after ponta stays: cheias pays less than buying it back.

    A plain solve gives stored energy no value at midnight and would
    empty the battery into cheias at 0.14, to refill at 0.11 plus losses.
    """
    load = _load(WEEKDAY, 300.0)  # too small a house to empty it in ponta
    params = dataclasses.replace(_seeded(5.0), wear_cost_eur_kwh=0.0467)
    prices = _prices(WEEKDAY, TRI)
    plan = solve_held(prices, load, [0.0] * 96, params).plan
    sold = {p for p, w in zip(prices, plan.discharge_w, strict=True) if w > 0}
    assert sold == {0.28}


def test_the_reported_saving_is_the_days_own_cash_flow() -> None:
    """The value given to stored energy steers the plan, not the figure."""
    prices = _prices(SUNDAY, TRI)
    params = _seeded(PARAMS.cap_min_kwh)
    result = solve_held(prices, _load(SUNDAY), [0.0] * 96, params)
    bought = sum(result.plan.charge_w) * 0.25 / 1000
    assert result.forecast_saving_eur == pytest.approx(-bought * 0.11)


def test_property_every_held_plan_keeps_the_invariants() -> None:
    """PROPERTY: C-1..C-7 on wild days, one or two units, full or empty."""
    for seed in range(400):
        rng = random.Random(seed)
        tariff = rng.choice(HELD_TARIFFS)
        day = date(2026, 1, 1) + timedelta(days=rng.randrange(365))
        n = quarters_in_day(day)
        load = [rng.uniform(0.0, 6000.0) for _ in range(n)]
        solar = [rng.uniform(0.0, 1500.0) for _ in range(n)]
        units = rng.choice([1, 2])
        base = BatteryParams(
            cap_usable_kwh=5.0 * units,
            cap_min_kwh=1.35 * units,
            p_charge_max_w=2500.0 * units,
            p_discharge_max_w=2500.0 * units,
            wear_cost_eur_kwh=0.0467,
        )
        start = armable_soc_kwh(rng.uniform(0.0, 6.0 * units), base)
        params = dataclasses.replace(base, soc_start_kwh=start)
        plans = [
            ups_plan(day, load, params, tariff=tariff),
            static_plan(day, load, solar, params, tariff=tariff),
            solve_held(_prices(day, tariff), load, solar, params).plan,
        ]
        for plan in plans:
            assert validate_plan(plan, load, solar, params) == [], (seed, day)


# --- the published trajectory ---------------------------------------------


def test_a_charging_battery_does_not_drain() -> None:
    """Measured 2026-12-24: held in CHARGE the firmware tops itself up."""
    params = dataclasses.replace(PARAMS, soc_start_kwh=4.0)
    armed_w = ARMED_CHARGE_KWH / params.interval_hours * 1000
    plan = Plan(charge_w=(armed_w, 0.0), discharge_w=(0.0, 0.0))
    soc = soc_trajectory(plan, params, include_self_discharge=True)
    assert soc[1] == pytest.approx(4.0, abs=1e-4)
    assert soc[2] == pytest.approx(4.0 - 0.019 * 0.25, abs=1e-4)
