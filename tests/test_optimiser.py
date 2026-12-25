"""
Tests for the optimiser (core/optimiser.py, spec §7).

The property tests are the heart of this file: over many random days
no plan may violate C-1..C-7, none may lose to the static baseline, and
on days small enough to try every plan, none may lose to the best one.
"""

import dataclasses
import random
from datetime import date, timedelta

import pytest

from custom_components.battery_opt.core.optimiser import solve
from custom_components.battery_opt.core.plan import (
    BatteryParams,
    saving_vs_no_cycling,
    soc_trajectory,
    validate_plan,
)
from custom_components.battery_opt.core.static_schedule import static_plan

PARAMS = BatteryParams()
N = 96


def _random_day(seed: int) -> tuple[date, list[float], list[float], list[float]]:
    """
    Deterministic random day: date, prices, load, solar.

    Prices span -0.05..0.45 EUR/kWh (OMIE can go negative), loads
    0..3 kW, solar 0..800 W — deliberately wilder than reality.
    """
    rng = random.Random(seed)
    day = date(2026, 1, 1) + timedelta(days=rng.randrange(365))
    prices = [rng.uniform(-0.05, 0.45) for _ in range(N)]
    load = [rng.uniform(0.0, 3000.0) for _ in range(N)]
    solar = [rng.uniform(0.0, 800.0) for _ in range(N)]
    return day, prices, load, solar


def test_tracer_single_pair() -> None:
    """
    Two intervals, cheap then expensive: one fully-sized pair.

    Charge cap 2000 W x 15 min = 0.5 kWh grid; the pair delivers
    q = 0.5 * eta_rt = 0.45 kWh at the meter in interval 1.
    saving = 0.45 * (0.40 - 0.10/0.9 - 0.02).
    """
    result = solve([0.10, 0.40], [2000.0, 2000.0], [0.0, 0.0], PARAMS)
    assert result.plan.charge_w == pytest.approx((2000.0, 0.0))
    assert result.plan.discharge_w == pytest.approx((0.0, 1800.0))
    expected = 0.45 * (0.40 - 0.10 / 0.9 - 0.02)
    assert result.forecast_saving_eur == pytest.approx(expected)
    assert result.forecast_saving_eur == pytest.approx(
        saving_vs_no_cycling(result.plan, [0.10, 0.40], PARAMS)
    )


def test_charge_state_armed_through_profitable_quarters() -> None:
    """
    Owner decision 2026-08-13: the CHARGE state stays armed past the run.

    Quarters between a charge run and the discharges it feeds carry a
    marginal state-selector power while the C-8 condition holds against
    the cheapest discharge still ahead; nothing arms past the last
    discharge. Energy and the modelled saving are conserved exactly
    (the armed energy is shaved off the run itself).
    """
    prices = [0.08] * 40 + [0.35] * 8 + [0.08] * 48
    load = [1000.0] * N
    solar = [0.0] * N
    result = solve(prices, load, solar, PARAMS)
    charge = result.plan.charge_w
    armed = [i for i in range(N) if 0 < charge[i] < 1.0]
    assert armed  # the run extends toward the discharge block
    assert max(armed) < 40  # never into or past the discharges
    assert not any(charge[i] > 0 for i in range(48, N))  # none after the last
    assert validate_plan(result.plan, load, solar, PARAMS) == []
    assert result.forecast_saving_eur == pytest.approx(
        saving_vs_no_cycling(result.plan, prices, PARAMS)
    )


def test_flat_prices_no_cycling() -> None:
    """Degenerate case: no spread, no cycling (efficiency eats any pair)."""
    result = solve([0.20] * N, [1040.0] * N, [0.0] * N, PARAMS)
    assert sum(result.plan.charge_w) == 0
    assert sum(result.plan.discharge_w) == 0
    assert result.forecast_saving_eur == 0


def test_causality_descending_prices_no_cycling() -> None:
    """Expensive morning, cheap evening: nothing to pair (charge must precede)."""
    prices = [0.45 - 0.004 * i for i in range(N)]
    result = solve(prices, [1040.0] * N, [0.0] * N, PARAMS)
    assert sum(result.plan.discharge_w) == 0


def test_wear_zero_cycles_at_least_as_much() -> None:
    """WEAR_COST = 0 -> throughput >= the default 0.02 EUR/kWh case."""
    _, prices, load, solar = _random_day(7)
    free = solve(
        prices, load, solar, dataclasses.replace(PARAMS, wear_cost_eur_kwh=0.0)
    )
    worn = solve(prices, load, solar, PARAMS)
    assert sum(free.plan.discharge_w) >= sum(worn.plan.discharge_w) - 1e-9


def test_wear_above_max_spread_no_cycling() -> None:
    """
    A wear cost above any achievable spread stops all cycling.

    Only a negative price still charges: that energy is paid for.
    """
    _, prices, load, solar = _random_day(11)
    max_spread = max(prices) - min(prices) / PARAMS.eta_roundtrip
    params = dataclasses.replace(PARAMS, wear_cost_eur_kwh=max_spread + 0.01)
    result = solve(prices, load, solar, params)
    charged = [i for i in range(N) if result.plan.charge_w[i] > 0]
    assert all(prices[i] < 0 for i in charged)
    assert sum(result.plan.discharge_w) == 0


def test_zero_export_no_discharge_into_zero_load() -> None:
    """C-1: intervals with zero net load get zero discharge."""
    _, prices, load, solar = _random_day(13)
    for i in range(0, N, 3):
        load[i] = 0.0
    result = solve(prices, load, solar, PARAMS)
    for i in range(0, N, 3):
        assert result.plan.discharge_w[i] == 0


def test_contracted_power_margin_respected() -> None:
    """C-3: house load + charge never exceeds P_USABLE."""
    _, prices, load, solar = _random_day(17)
    result = solve(prices, load, solar, PARAMS)
    for i in range(N):
        assert load[i] + result.plan.charge_w[i] <= PARAMS.p_usable_w + 1e-6


def test_soc_stays_within_floor_and_ceiling() -> None:
    """C-4/C-5 hold across the whole trajectory, from both start states."""
    _, prices, load, solar = _random_day(19)
    for start in (None, 5.0):
        params = dataclasses.replace(PARAMS, soc_start_kwh=start)
        result = solve(prices, load, solar, params)
        soc = soc_trajectory(result.plan, params)
        assert min(soc) >= params.cap_min_kwh - 1e-9
        assert max(soc) <= params.cap_usable_kwh + 1e-9


def test_property_no_constraint_violations_over_1000_days() -> None:
    """
    PROPERTY: 1000 random days, zero C-1..C-7 violations.

    The reported forecast saving must also equal the evaluator run on
    the same plan, and never be negative (doing nothing is always an
    option).
    """
    for seed in range(1000):
        _, prices, load, solar = _random_day(seed)
        start = 5.0 if seed % 5 == 0 else None
        params = dataclasses.replace(PARAMS, soc_start_kwh=start)
        result = solve(prices, load, solar, params)
        assert validate_plan(result.plan, load, solar, params) == [], f"seed {seed}"
        evaluated = saving_vs_no_cycling(result.plan, prices, params)
        assert result.forecast_saving_eur == pytest.approx(evaluated), f"seed {seed}"
        assert result.forecast_saving_eur >= -1e-9, f"seed {seed}"


def test_property_never_loses_to_static() -> None:
    """
    PROPERTY: optimised saving >= static saving, always, same conditions.

    The highest-value test in the suite: it catches wear-cost sign
    errors and SoC-repair bugs that produce plausible-looking plans.
    Both strategies run from both start states (floor and full).
    """
    for seed in range(300):
        day, prices, load, solar = _random_day(seed)
        for start in (None, 5.0):
            params = dataclasses.replace(PARAMS, soc_start_kwh=start)
            best = solve(prices, load, solar, params)
            static = static_plan(day, load, solar, params)
            static_saving = saving_vs_no_cycling(static, prices, params)
            assert best.forecast_saving_eur >= static_saving - 1e-9, (
                f"seed {seed} start {start}: optimised {best.forecast_saving_eur:.4f}"
                f" < static {static_saving:.4f} on {day}"
            )


def test_doubling_capacity_never_decreases_saving() -> None:
    """
    PROPERTY: cap_usable 10 kWh saves at least as much as 5 kWh.

    This is the Checkpoint B second-unit lever: more capacity only
    relaxes the C-5 ceiling, so an optimal saving cannot fall. The
    slack covers the armed quarters' cost (a few 1e-4 EUR).
    """
    doubled_params = dataclasses.replace(PARAMS, cap_usable_kwh=10.0)
    for seed in range(200):
        _, prices, load, solar = _random_day(seed)
        single = solve(prices, load, solar, PARAMS).forecast_saving_eur
        doubled = solve(prices, load, solar, doubled_params).forecast_saving_eur
        assert doubled >= single - 1e-3, f"seed {seed}"


def test_a_winter_day_serves_both_pontas() -> None:
    """
    The night charge must not fill the battery for the evening ponta.

    The evening is dearest and the night cheapest, but one full charge
    held all day serves 3.46 kWh. Emptying into the morning ponta and
    recharging at midday serves all 5.2 kWh of both.
    """
    prices = [0.10] * 28 + [0.18] * 10 + [0.32] * 10
    prices += [0.15] * 26 + [0.36] * 10 + [0.18] * 12
    result = solve(prices, [1040.0] * N, [0.0] * N, PARAMS)
    served = [w / 4000 for w in result.plan.discharge_w]
    assert sum(served[38:48]) == pytest.approx(2.6)
    assert sum(served[74:84]) == pytest.approx(2.6)


def _best_saving(
    prices: list[float],
    steps: list[tuple[int, int]],
    room: int,
    params: BatteryParams,
    end_value: float = 0.0,
) -> float:
    """
    Try every plan that moves whole kWh in and out of the battery.

    `steps` holds each interval's (charge, discharge) limit. With whole
    limits some best plan moves whole kWh, so this is the true optimum.
    """
    eta = params.eta_one_way
    best = {round(params.start_soc_kwh - params.cap_min_kwh): 0.0}
    for price, (most_in, most_out) in zip(prices, steps, strict=True):
        reached: dict[int, float] = {}
        for soc, saving in best.items():
            for move in range(-min(most_out, soc), min(most_in, room - soc) + 1):
                cash = (
                    -move * price / eta
                    if move > 0
                    else -move * eta * (price - params.wear_cost_eur_kwh)
                )
                key = soc + move
                reached[key] = max(reached.get(key, -1e9), saving + cash)
        best = reached
    return max(saving + end_value * soc for soc, saving in best.items())


def test_property_no_plan_saves_more() -> None:
    """PROPERTY: the saving equals the best of every possible plan."""
    for seed in range(300):
        rng = random.Random(seed)
        n = rng.randint(2, 14)
        room = rng.randint(1, 6)
        base = BatteryParams(
            cap_min_kwh=1.0,
            cap_usable_kwh=1.0 + room,
            soc_start_kwh=1.0 + rng.randint(0, room),
            p_usable_w=1e6,
            p_discharge_max_w=1e6,
            wear_cost_eur_kwh=rng.choice([0.0, 0.02, 0.0467]),
            interval_hours=1.0,
        )
        eta = base.eta_one_way
        most_in = rng.randint(1, 3)
        params = dataclasses.replace(base, p_charge_max_w=most_in * 1000 / eta)
        # Few distinct prices, so that ties are common. The negative one
        # is small enough that burning energy never pays.
        lowest = -0.02 if base.wear_cost_eur_kwh else 0.0
        prices = [rng.choice([lowest, 0.05, 0.1, 0.12, 0.2, 0.35]) for _ in range(n)]
        most_out = [rng.randint(0, 3) for _ in range(n)]
        load = [kwh * eta * 1000 for kwh in most_out]
        result = solve(prices, load, [0.0] * n, params)
        assert validate_plan(result.plan, load, [0.0] * n, params) == []
        best = _best_saving(prices, [(most_in, out) for out in most_out], room, params)
        assert result.forecast_saving_eur == pytest.approx(best, abs=1e-4), seed


@pytest.mark.parametrize("end_value", [0.0, 0.11, 0.3])
def test_property_no_plan_is_worth_more_with_an_end_value(end_value: float) -> None:
    """PROPERTY: still the best plan when stored energy keeps its value."""
    for seed in range(200):
        rng = random.Random(seed)
        n = rng.randint(2, 10)
        room = rng.randint(1, 5)
        params = BatteryParams(
            cap_min_kwh=1.0,
            cap_usable_kwh=1.0 + room,
            soc_start_kwh=1.0 + rng.randint(0, room),
            p_usable_w=1e6,
            p_discharge_max_w=1e6,
            wear_cost_eur_kwh=rng.choice([0.0, 0.0467]),
            interval_hours=1.0,
        )
        eta = params.eta_one_way
        most_in = rng.randint(1, 3)
        params = dataclasses.replace(params, p_charge_max_w=most_in * 1000 / eta)
        prices = [rng.choice([0.05, 0.1, 0.12, 0.2, 0.35]) for _ in range(n)]
        steps = [(most_in, rng.randint(0, 3)) for _ in range(n)]
        load = [out * eta * 1000 for _, out in steps]
        idle = [0.0] * n
        result = solve(prices, load, idle, params, end_value=end_value)
        left = soc_trajectory(result.plan, params)[-1] - params.cap_min_kwh
        best = _best_saving(prices, steps, room, params, end_value)
        worth = result.forecast_saving_eur + end_value * left
        assert worth == pytest.approx(best, abs=1e-4), seed


def test_equal_prices_charge_early() -> None:
    """At one price the charge runs first, so a shortfall can recover."""
    prices = [0.08] * 40 + [0.35] * 8
    charge = solve(prices, [1000.0] * 48, [0.0] * 48, PARAMS).plan.charge_w
    assert charge[0] == pytest.approx(PARAMS.p_charge_max_w)


def test_a_very_negative_price_never_charges_and_discharges() -> None:
    """C-7 holds even where burning energy in the round trip would pay."""
    prices = [-0.5, 0.1, -0.5, -0.6, 0.3, -0.5]
    load = [1040.0] * 6
    for start in (None, 3.0, 5.0):
        params = dataclasses.replace(PARAMS, soc_start_kwh=start)
        plan = solve(prices, load, [0.0] * 6, params).plan
        assert validate_plan(plan, load, [0.0] * 6, params) == []
        assert all(plan.discharge_w[i] == 0 for i in (0, 2, 3, 5))


def test_equal_prices_discharge_early() -> None:
    """At one price stored energy is used first come, first served."""
    params = dataclasses.replace(PARAMS, soc_start_kwh=1.85)
    discharge = solve([0.3] * 8, [1000.0] * 8, [0.0] * 8, params).plan.discharge_w
    assert discharge[0] == pytest.approx(1000.0)
    assert discharge[7] == 0


def test_very_negative_prices_still_get_the_best_plan() -> None:
    """Where only charging is allowed, the rest of the day still fits it."""
    params = BatteryParams(
        cap_min_kwh=1.0,
        cap_usable_kwh=4.0,
        p_usable_w=1e6,
        p_discharge_max_w=1e6,
        interval_hours=1.0,
    )
    eta = params.eta_one_way
    params = dataclasses.replace(params, p_charge_max_w=1000 / eta)
    for seed in range(300):
        rng = random.Random(seed)
        prices = [rng.choice([-0.6, -0.5, 0.1, 0.3]) for _ in range(8)]
        load = [rng.randint(0, 2) * eta * 1000 for _ in range(8)]
        steps = [
            (1, 0 if price < 0 else round(w / eta / 1000))
            for price, w in zip(prices, load, strict=True)
        ]
        result = solve(prices, load, [0.0] * 8, params)
        assert result.forecast_saving_eur == pytest.approx(
            _best_saving(prices, steps, 3, params), abs=1e-4
        ), seed
