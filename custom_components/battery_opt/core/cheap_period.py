"""
The low-price period, and holding the battery charged through it (ADR-0014).

Under a tariff that does not follow the hourly market the cheapest
price covers one long stretch: vazio, or the whole day when every
quarter costs the same. There is nothing to choose inside it, so the
battery stays in CHARGE for all of it. The firmware stops at the
percent target and starts again when the standby loss has taken about
1% (measured 2026-12-24); in HOLD it loses about 6% a day instead.

A held quarter carries `ARMED_CHARGE_KWH`: a state selector (ADR-0007),
not an energy claim. A whole day of them needs `ARMING_HEADROOM_KWH` of
free capacity, so every plan built here fills to just under full, from
a seed clamped by `armable_soc_kwh`.

Pure module: no I/O, no clock reads, no Home Assistant imports
(ADR-0001).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .calendar import CALENDARS, Calendars, interval_starts, period
from .plan import ARMED_CHARGE_KWH, BatteryParams, Plan
from .prices import tar_energia_for

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import date

    from .tariff import Tariff

# Prices of one group are computed alike; this only absorbs rounding.
_SAME_PRICE_EUR_KWH = 1e-9


def tar_rank(
    day: date,
    n: int,
    params: BatteryParams,
    calendars: Calendars = CALENDARS,
    *,
    tariff: Tariff | None = None,
) -> list[float]:
    """
    Per-interval TAR energia (EUR/kWh) — a RANKING proxy, not a price.

    Deliberately not the delivered price: it omits the OMIE
    commodity, K1/K2 and the losses, so it must never reach a cost
    calculation. Its only use is ordering intervals cheapest-first
    when no real price vector exists, and for that it is exact — the
    TAR spread (0.0158 vazio to 0.2452 ponta) dominates the intraday
    commodity spread, which is why this project arbitrages TAR in the
    first place.

    With a `tariff` (ADR-0012) the ranking uses its calendar and its
    `rates`: the TAR of its option when indexed, the contract prices
    when fixa — on a flat tariff every interval ties, and the tie-break
    toward the earlier interval charges as soon as the day starts.
    """
    if tariff is not None:
        calendars = tariff.calendars
        tar = tariff.rates(day)
    else:
        tar = tar_energia_for(day)
    return [
        tar[period(when, calendars)]
        for when in interval_starts(day, n, params.interval_hours)
    ]


def lowest_priced(prices_eur_kwh: Sequence[float]) -> list[bool]:
    """Return, per interval, whether it costs the day's lowest price."""
    lowest = min(prices_eur_kwh)
    return [price <= lowest + _SAME_PRICE_EUR_KWH for price in prices_eur_kwh]


def cheap_period(
    day: date,
    n: int,
    params: BatteryParams,
    tariff: Tariff | None,
    prices_eur_kwh: Sequence[float] | None = None,
) -> list[bool]:
    """
    Return, per interval, whether it is in the day's low-price period.

    All False under a dynamic tariff (or none, which means the default
    dynamic one). Without prices `tar_rank` stands in for them.
    """
    if tariff is None or tariff.is_dynamic:
        return [False] * n
    return lowest_priced(
        prices_eur_kwh
        if prices_eur_kwh is not None
        else tar_rank(day, n, params, tariff=tariff)
    )


def hold_charge(
    plan: Plan,
    cheap: Sequence[bool],
    load_w: Sequence[float],
    params: BatteryParams,
) -> Plan:
    """
    Put every idle quarter of the low-price period in the CHARGE state.

    Quarters that discharge (C-7) or have no room to charge (C-3) are
    left as they are.
    """
    armed_w = ARMED_CHARGE_KWH / params.interval_hours * 1000
    charge = [
        armed_w
        if low
        and planned <= 0.0
        and discharge <= 0.0
        and min(params.p_charge_max_w, params.p_usable_w - load) > armed_w
        else planned
        for planned, discharge, low, load in zip(
            plan.charge_w, plan.discharge_w, cheap, load_w, strict=True
        )
    ]
    return Plan(charge_w=tuple(charge), discharge_w=plan.discharge_w)
