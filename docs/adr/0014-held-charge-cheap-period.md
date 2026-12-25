# ADR-0014: Held charge — stay in CHARGE through the whole low-price period

**Status:** Accepted (owner, 2026-12-24); not yet run on the device as a plan · **Date:** 2026-12
**Amends:** ADR-0011 (the UPS charge window), ADR-0013 (below the limit)
**Relates to:** ADR-0003 (optimiser), ADR-0007 (armed quarters), ADR-0012 (tariffs)

## Context

The owner set four rules:

1. UPS mode keeps the battery charged for a power cut.
2. Outside UPS mode the battery follows the charge and discharge plan.
3. On a tariff that is not dynamic, the battery stays charged through
   the WHOLE low-price period, to make up its natural loss.
4. With the power limit on, the battery covers the load above it.

Rule 3 did not exist. Every plan charged for about as long as a refill
takes and then held. On a flat tariff that was 00:00-02:00.

Measured on the device (18-24 December 2026):

- In HOLD, 22 h a day: about 6% of charge lost per day (100% down to
  about 94% by midnight).
- In CHARGE without interruption (02:31-06:24): the charge stays between
  99% and 100%. The firmware stops at its target and starts again by
  itself when it falls to 99%, about every 75 minutes.

So staying in CHARGE is enough. No extra control loop is needed.

## Decision

- **Not dynamic** means every pricing except Indexada Horária
  (`Tariff.is_dynamic`). Média counts: it charges one price per period.
- **Low-price period** (`core/cheap_period.py`): every quarter at the
  day's lowest price. That is vazio, or the whole day on a flat tariff.
  Offline, the contract prices or the TAR rank the periods.
- **Every plan holds CHARGE in all of it.** Quarters with no energy to
  book carry the ADR-0007 state selector:
  - UPS: the window is at least the low-price period.
  - Static schedule: it fills and holds in the low-price period on every
    day of the year, weekends included. The midday window of May-October
    is not used, because midday is cheias on these tariffs.
  - Optimiser (`solve_held`): energy left at midnight is worth what it
    costs to buy at the lowest price. That one value makes the exact
    solve fill the battery in the low-price period, never discharge in
    it, and never sell for less than the refill costs.
- **Seeds leave 1 Wh free** (`armable_soc_kwh`), or a battery measured at
  100% would fail C-5 on the first held quarter and stop all actuation.
- **A charge window that reaches midnight targets 100%.** The 42011 target
  is written only on entry, and the window goes on into the next day.
- **Published trajectories do not drain in CHARGE quarters.**
- **Power limit, below the limit: the plan decides** (owner's choice). A
  planned CHARGE uses `limit - house`, up to the plan's own target. A
  planned HOLD holds. Before, any spare power charged the battery at any
  price.

Under Indexada Horária the plans are unchanged. Only the last three
points apply there.

## Consequences

- On a flat tariff the battery is in CHARGE 24 h a day and sits at 100%,
  which ages the cells faster (accepted in ADR-0011).
- Holding costs the standby loss, about 0.3-0.5 kWh a day.
- The charge loop writes its setpoint (42020, volatile) all day.
- With the power limit on and a bi or tri tariff, the battery refills only
  in the low-price period. A second peak on the same day may find it
  partly empty.
- UPS mode under Indexada Horária still loses about 6% a day outside its
  charge window.
- The forecast saving counts one day's own cash flow, so a day that ends
  full (a weekly-cycle Sunday) shows a cost and the next one the gain.

## Alternatives rejected

- **Only forbid discharging in the low-price period.** The solve would
  still give stored energy no value at midnight: on a day with nothing to
  serve it would charge nothing, set a target near the reserve floor, and
  sell what is left into cheias for less than the refill costs.
- **A top-up every few hours.** More transitions for the same result.
- **Hold charge all day on bi and tri.** It buys the loss in cheias and
  ponta, and rule 3 asks for the low-price period only.
