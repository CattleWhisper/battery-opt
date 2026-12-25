"""
Optimal charge/discharge planner (docs/spec.md §7).

Pure function, no Home Assistant imports (ADR-0001). Works backwards
through the day: for each interval it knows what one more stored kWh is
worth from there on, given how much is already stored. That worth only
falls as the battery fills, so it is kept as (EUR/kWh, kWh) steps in
falling order, and one interval adds two options to the steps: buying
at this price or serving the house at it. The forward pass then charges
while stored energy is worth at least what it costs, and discharges
while it is worth less than it earns now (C-8 follows from this).

The result is exact, not a heuristic (ADR-0003 amendment, 2026-12-24).
The greedy it replaced filled the battery overnight for the evening
ponta, which left no room to serve the winter morning one: EUR 32/yr.
The names `greedy` elsewhere in the project now mean this plan.

Energy left at the end of the day has no value in `solve`, so energy
already stored at its start is used wherever the price beats the wear
cost. `solve_held` (ADR-0014) values it at what it costs to buy again.
A negative delivered price (never seen: K2 and the TAR are added) would
charge even with no use ahead, since that energy is paid for.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .cheap_period import hold_charge, lowest_priced
from .plan import (
    ARMED_CHARGE_KWH,
    ARMING_HEADROOM_KWH,
    BatteryParams,
    Plan,
    saving_vs_no_cycling,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

# Energy quantum below which an allocation is treated as zero (kWh).
_EPS_KWH = 1e-9
_MIN_MOVE_KWH = 1e-6

# What stored energy is worth: (EUR per kWh, kWh) steps, dearest first.
type _Steps = list[tuple[float, float]]


@dataclass(frozen=True)
class SolveResult:
    """The plan plus the saving it forecasts vs not cycling."""

    plan: Plan
    forecast_saving_eur: float


@dataclass
class _DayState:
    """One day: its limits, and the allocation the solve phases fill in."""

    prices: Sequence[float]
    params: BatteryParams
    discharge_cap: list[float]  # most meter kWh out, C-1/C-2
    charge_cap: list[float]  # most grid kWh in, C-3
    charge_e: list[float]
    discharge_e: list[float]
    end_value: float = 0.0  # EUR per kWh still stored at midnight


def _initial_state(
    prices: Sequence[float],
    load_w: Sequence[float],
    solar_w: Sequence[float],
    params: BatteryParams,
) -> _DayState:
    """Build per-interval capacities (C-1..C-3) and the empty allocation."""
    n = len(prices)
    dt = params.interval_hours
    return _DayState(
        prices=prices,
        params=params,
        discharge_cap=[
            min(params.p_discharge_max_w, max(0.0, load_w[i] - solar_w[i])) * dt / 1000
            for i in range(n)
        ],
        charge_cap=[
            max(0.0, min(params.p_charge_max_w, params.p_usable_w - load_w[i]))
            * dt
            / 1000
            for i in range(n)
        ],
        charge_e=[0.0] * n,
        discharge_e=[0.0] * n,
    )


def _buy_and_sell(price: float, params: BatteryParams) -> tuple[float, float]:
    """Return what 1 stored kWh costs to buy and earns when used, at `price`."""
    eta = params.eta_one_way
    return price / eta, (price - params.wear_cost_eur_kwh) * eta


def _worth_after(state: _DayState) -> list[_Steps]:
    """Return, per interval, what stored energy is worth once it is over."""
    params = state.params
    eta = params.eta_one_way
    room = params.cap_usable_kwh - params.cap_min_kwh
    steps: _Steps = [(state.end_value, room)]
    worth: list[_Steps] = []
    for i in range(len(state.prices) - 1, -1, -1):
        worth.append(steps)
        buy, sell = _buy_and_sell(state.prices[i], params)
        most_in = state.charge_cap[i] * eta
        options = [*steps, (buy, most_in)]
        # sell > buy needs a price so negative that burning energy pays:
        # charging is then the only choice offered (C-7).
        if sell <= buy:
            options.append((sell, state.discharge_cap[i] / eta))
        options.sort(key=lambda step: step[0], reverse=True)
        # Merged, the steps span [-most_in, room + most_out]; keep [0, room].
        below, left = most_in, room
        steps = []
        for value, width in options:
            cut = min(below, width)
            below -= cut
            kept = min(width - cut, left)
            if kept > 0.0:
                steps.append((value, kept))
                left -= kept
    worth.reverse()
    return worth


def _allocate(state: _DayState) -> None:
    """Charge or discharge each interval up to where it stops paying."""
    params = state.params
    eta = params.eta_one_way
    stored = params.start_soc_kwh - params.cap_min_kwh
    for i, steps in enumerate(_worth_after(state)):
        buy, sell = _buy_and_sell(state.prices[i], params)
        # Ties charge and discharge now rather than later: a shortfall
        # can then still recover.
        fill_to = sum(width for value, width in steps if value >= buy)
        drain_to = sum(width for value, width in steps if value > sell)
        if stored < fill_to:
            grid = min(state.charge_cap[i], (fill_to - stored) / eta)
            if grid > _MIN_MOVE_KWH:
                state.charge_e[i] = grid
                stored += grid * eta
        elif stored > drain_to and sell <= buy:
            meter = min(state.discharge_cap[i], (stored - drain_to) * eta)
            if meter > _MIN_MOVE_KWH:
                state.discharge_e[i] = meter
                stored -= meter / eta


def _arm_charge_extensions(state: _DayState) -> None:
    """
    Last step: hold the CHARGE state past each run while it stays useful.

    Owner decision 2026-08-13 (spec §7): every quarter after a charge
    run that could still profitably feed a remaining discharge (the
    C-8 condition against the cheapest discharge still ahead) is armed
    at ARMED_CHARGE_KWH — a state selector (ADR-0007), not an energy
    claim — shaved off the run's own allocation, latest quarters
    first, so totals and the modelled trajectory are conserved (the
    energy only moves later; C-5 can never be pushed up). Real
    shortfalls (anti-feed discharged a deeper-than-forecast load; the
    charge loop was throttled) then recover in the armed time: the
    loop charges at full power and the firmware percent-target stops
    at ACTUAL full. The plan may therefore model up to a few 1e-4 EUR
    of insurance cost.
    """
    params = state.params
    eta_rt = params.eta_roundtrip
    wear = params.wear_cost_eur_kwh
    n = len(state.prices)
    # Cheapest discharge price strictly after each index; None means
    # no discharge remains ahead, which blocks arming there. Prices
    # can be negative (never assume >= 0), so None is the sentinel.
    min_d_after: list[float | None] = [None] * n
    running: float | None = None
    for i in range(n - 1, -1, -1):
        min_d_after[i] = running
        if state.discharge_e[i] > _EPS_KWH:
            running = (
                state.prices[i] if running is None else min(running, state.prices[i])
            )
    i = 0
    while i < n:
        if state.charge_e[i] <= _EPS_KWH:
            i += 1
            continue
        run_start = i
        while i < n and state.charge_e[i] > _EPS_KWH:
            i += 1
        run_end = i  # exclusive
        candidates: list[int] = []
        q = run_end
        while (
            q < n
            and state.discharge_e[q] <= _EPS_KWH
            and state.charge_e[q] <= _EPS_KWH
            and state.charge_cap[q] > ARMED_CHARGE_KWH
            and (ahead := min_d_after[q]) is not None
            and ahead > state.prices[q] / eta_rt + wear
        ):
            candidates.append(q)
            q += 1
        i = max(i, q)  # never re-walk freshly armed quarters as a run
        if not candidates:
            continue
        # How many candidates the run can afford (donors keep at least
        # the armed quantum so they stay charge quarters themselves).
        available = sum(
            max(0.0, state.charge_e[d] - ARMED_CHARGE_KWH)
            for d in range(run_start, run_end)
        )
        candidates = candidates[: int(available / ARMED_CHARGE_KWH)]
        need = ARMED_CHARGE_KWH * len(candidates)
        for c in candidates:
            state.charge_e[c] = ARMED_CHARGE_KWH
        for d in range(run_end - 1, run_start - 1, -1):
            take = min(state.charge_e[d] - ARMED_CHARGE_KWH, need)
            if take <= 0.0:
                continue
            state.charge_e[d] -= take
            need -= take
            if need <= 0.0:
                break


def solve_held(
    prices: Sequence[float],
    load_w: Sequence[float],
    solar_w: Sequence[float],
    params: BatteryParams,
) -> SolveResult:
    """
    Plan a day that is held charged at its lowest price (ADR-0014).

    The low price comes back every day, so energy left at midnight is
    worth what it costs to buy then. With that value the exact solve
    fills the battery in the low-price period, never discharges in it,
    and never sells at a price that does not pay for the refill. The
    quarters it leaves idle there are then held in CHARGE.

    `params` needs a start SoC that leaves the arming headroom
    (`armable_soc_kwh`).
    """
    cheap = lowest_priced(prices)
    lowest = max(p for p, low in zip(prices, cheap, strict=True) if low)
    end_value, _ = _buy_and_sell(lowest, params)
    room_kept = dataclasses.replace(
        params, cap_usable_kwh=params.cap_usable_kwh - ARMING_HEADROOM_KWH
    )
    solved = solve(prices, load_w, solar_w, room_kept, end_value=end_value)
    plan = hold_charge(solved.plan, cheap, load_w, params)
    return SolveResult(plan, saving_vs_no_cycling(plan, prices, params))


def solve(
    prices: Sequence[float],
    load_w: Sequence[float],
    solar_w: Sequence[float],
    params: BatteryParams,
    *,
    end_value: float = 0.0,
) -> SolveResult:
    """
    Compute the day's plan for the given per-interval prices (EUR/kWh).

    `end_value` is what one kWh still stored at midnight is worth. It
    steers the plan and is not part of the forecast saving.
    """
    n = len(prices)
    if len(load_w) != n or len(solar_w) != n:
        msg = f"length mismatch: prices {n}, load {len(load_w)}, solar {len(solar_w)}"
        raise ValueError(msg)
    state = _initial_state(prices, load_w, solar_w, params)
    state.end_value = end_value
    _allocate(state)
    _arm_charge_extensions(state)
    dt = params.interval_hours
    plan = Plan(
        charge_w=tuple(e / dt * 1000 for e in state.charge_e),
        discharge_w=tuple(e / dt * 1000 for e in state.discharge_e),
    )
    saving = saving_vs_no_cycling(plan, prices, params)
    return SolveResult(plan=plan, forecast_saving_eur=saving)
