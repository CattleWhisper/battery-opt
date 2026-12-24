"""What HA core's `omie.get_prices_for_date` answers, for the stubs."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

_MADRID = ZoneInfo("Europe/Madrid")
_QUARTER = timedelta(minutes=15)


def market_day_rows(market_date: date, price: float = 0.06) -> list[dict]:
    """
    One Madrid market day at a flat price, quarter by quarter.

    Real elapsed quarters: 92 or 100 on the DST days, never 96 steps of
    the wall clock, which name hours that do not exist or exist twice.
    """
    following = market_date + timedelta(days=1)
    start = datetime(
        market_date.year, market_date.month, market_date.day, tzinfo=_MADRID
    ).astimezone(UTC)
    end = datetime(
        following.year, following.month, following.day, tzinfo=_MADRID
    ).astimezone(UTC)
    rows = []
    while start < end:
        rows.append(
            {
                "start": start.astimezone(_MADRID).isoformat(),
                "end": (start + _QUARTER).astimezone(_MADRID).isoformat(),
                "price": price,
            }
        )
        start += _QUARTER
    return rows
