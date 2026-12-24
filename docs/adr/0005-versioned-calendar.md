# ADR-0005: Tariff calendar versioned by effective date

**Status:** Accepted · **Date:** 2026-08

## Context

BTN tri-horária time periods are set by ERSE and they change. Around January 2027, ponta hours are expected to move to the end of the day, eliminating the morning window while preserving each period's daily duration.

A calendar hardcoded to 2026 would, from that date, produce plans that charge and discharge in the wrong hours — **silently**, with no error and no alarm.

## Decision

The calendar is a data structure indexed by effective date, not code:

```python
CALENDARS = [
    (date(2026, 1, 1), CALENDAR_2026),
    (date(2027, 1, 1), CALENDAR_2027),  # to be filled when ERSE publishes
]


def period(dt: datetime) -> Period:
    table = _effective_table(dt.date())
    ...
```

## Rationale

- Adding 2027 becomes a data change, not a logic change. Existing tests continue to cover 2026.
- The backtest over historical data automatically uses the correct table for each date — essential to avoid contaminating the analysis.
- It makes explicit that the calendar is an external regulatory input, not a domain constant.
- The same structure accommodates future TAR revisions, which ERSE issues annually.

## Consequences

- Requires a test table pinning weekly totals per effective version (15 h ponta in summer, 25 h in winter, for 2026). See `docs/tariff-reference.md`.
- When the 2027 table is published, expected totals must be recomputed and the test deliberately updated — which is the intended safeguard.
- Economics should **improve** with the reform: ponta comes to coincide with the OMIE peak, so the energy component stops working against the TAR.
- **Hour spans and TAR values are versioned on independent axes** (Checkpoint A review). ERSE revises TAR values annually (+3.5% BTN 2025→2026) on a different cadence from period-hour reforms, so `calendar.CALENDARS` (spans, effective 2025-01-01) and `prices.TAR_TABLES` (values, 2026 table) each carry their own effective dates. `TAR_POLICY = "forward"` applies the current TAR table to all dates: the backtest estimates forward economics under the target tariff, not a reconstruction of historical bills; a `"historical"` per-date lookup exists for reconciliation work.

## Amendment (2026-12-24): TAR looked up by date

`TAR_POLICY` changes from `"forward"` to `"in_force"`. "Latest table for every date" was harmless while 2026 was the only row; with the 2027 row it would have priced December 2026 at 2027 values. `"in_force"` picks the table in force on each date, and dates before the first table use the first one, so the 2025–26 backtest is still priced under the 2026 TAR and its results do not change. `"forward"` and `"historical"` remain available by name.

TAR potência is versioned the same way (`TAR_POTENCIA_TABLE`), and the Indexada daily fixed term follows it (`Tariff.fixed_eur_on`). The hour spans (`CALENDARS`, `DAILY_CALENDARS`) are untouched.
