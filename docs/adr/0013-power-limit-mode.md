# ADR-0013: Power-limit mode — cover only the load above a limit, recharge below it

**Status:** Accepted (owner, 2026-12-24); amended by ADR-0014 (below the limit); bench test pending · **Date:** 2026-12
**Amends:** ADR-0011 (UPS "never discharges" gains one exception)
**Relates to:** ADR-0006 (anti-feed), ADR-0007 (measured import)

## Context

The owner wants the battery to supply only the consumption above a
configured limit: limit 3 kW, house 4.3 kW → battery 1.3 kW, meter
3 kW. Below the limit the battery recharges from the spare power.
Main-meter history (30 days to 2026-12-23) passes 4.6 kW on 12 days,
with an 8.3 kW peak.

Anti-feed as used so far covers the whole house. Force-discharge at a
fixed setpoint exports when the load drops, and with no firmware
watchdog it keeps discharging if Home Assistant dies.

## Decision

A switch (`Power limit mode`, default off) and a number (`Power limit`,
W, default 4400) layer on top of whatever plan is active:

| House load | Planned state | Battery |
|---|---|---|
| above the limit | CHARGE / HOLD | anti-feed, capped at the excess (250 W step, rounded up, device max 2500 W) |
| below the limit | CHARGE | charges at `limit - house` (rounded down); HOLD under 100 W |
| below the limit | HOLD | holds (ADR-0014; at first it charged here too) |
| any | DISCHARGE | planned full anti-feed, uncapped |

- **Mechanism: anti-feed plus `max_discharge_power` (44003).** The
  firmware still tracks the meter, so zero-export (invariant #1) stays
  with it. The cap is written before anti-feed is engaged. If Home
  Assistant dies, the battery keeps helping up to the last cap and
  never exports.
- **The number is the exact limit**, with no hidden margin. It applies
  to charging too, replacing the 4400 W ceiling while the mode is on.
- **Trailing 60 s peak.** Both directions use the highest house load
  of the last 60 s: support rises at once and falls slowly, charging
  falls at once and rises slowly.
- **Few writes to 44003** (amended 2026-12-24, owner's concern about
  flash wear). The cap moves in 250 W steps, rises at once and falls
  only to the highest need of the last 2 minutes (10 at first, see
  below). While the mode is on
  it is lifted to 2500 W only for a planned discharge, not for a charge,
  a hold, a sensor loss or a restart. In a 6 h simulation (car, hob,
  noise) writes fell from 158-188 to 9-14. The cost is battery energy:
  0.2-1.0 kWh more discharged in those runs (both with 10 minutes).
  `sensor.battery_opt_discharge_cap_writes_today` counts them.
- **The cap falls after 2 minutes, not 10** (amended 2026-12-25, owner:
  the battery must supply only the excess). Anti-feed gives all the cap
  allows, so a held cap is energy spent below the limit. After a
  7.1 kW peak the battery gave 2670 W for eight minutes while the excess
  was 1100 W, and close peaks kept restarting the wait. Replaying 3.5 h
  of that day (2.5 kWh of real excess):

  | Release | Discharged beyond the excess | Writes per hour |
  |---|---|---|
  | 10 min | 1.75 kWh | 5 |
  | 2 min | 1.04 kWh | 11 |
  | 1 min | 0.85 kWh | 17 |

  One minute saves little more for half as many writes again. Falling
  early only when the cap is far above the need did no better. The
  rest comes from the 60 s peak and the 250 W step.
- **House load = grid import - battery charge.** The battery sensor
  polls slower than the meter. Until it reports after a command (plus
  a 5 s ramp), the load is taken at its lower bound, so the battery's
  own charging is never mistaken for house load.
- **A refused charge hides no load** (amended 2026-12-25). A full
  battery refuses its charge order, but the order is still adjusted to
  the house. After each adjustment the lower bound took the refused
  power off the load for up to 35 s, and an 8 s peak of 4517 W over a
  4400 W limit got no support. The mode keeps its own charge under the
  limit, so while the battery refuses, a meter above the limit is house
  load and gets support at once. Right after an adjustment, a meter
  under the limit is still read as the battery topping itself up.
- **It wins over UPS mode** (owner's choice): peaks may spend the
  outage reserve, and below the 27% floor, because run-time floor
  enforcement is the battery's (ADR-0008).
- **Sensor loss**: notify once. Lost means a sensor is missing, the
  meter is silent for 120 s, or the battery reading is silent for 120 s
  after a command it contradicts.
- **Without readings nothing charges** (amended 2026-12-25). At first a
  loss returned to the normal plan. After a restart the battery loaded
  25 s before the meter, the plan was CHARGE (all day on a flat tariff,
  ADR-0014), and 2 kW of support became a blind charge: import read
  7950 W with a 4400 W limit. Now a running charge stops at once and
  anything else is left as it is for 120 s, then the battery rests. The
  120 s count from the loss, or from the end of Home Assistant's start.
  A planned discharge still runs: it can only lower the import. The
  ADR-0007 loop, with its blind 2000 W, stays out while the mode is on.
- **A silent battery sensor is not a fault by itself** (amended
  2026-12-24). Template sensors report only when the value changes: a
  full battery stays at 0 W in silence, and steady charging stayed at
  896 W for six minutes. The first version suspended the mode in both
  cases. An unchanged reading now counts as the battery's response 30 s
  after a command.
- The switch exists only when the grid meter and every battery's power
  sensor and `max_discharge_power` entity are configured. From then on
  the integration owns that entity and restores 2500 W when the mode
  is switched off.

## Consequences

- Charging follows the plan (amended 2026-12-24, ADR-0014). At first any
  spare power charged the battery, whatever the price. The owner chose to
  refill in the plan's low-price period, so a second peak may find the
  battery partly empty.
- Plans and SoC forecasts do not model the mode and will diverge.
- An excess above 2500 W, or an empty battery, cannot be covered. The
  sensor reports it as `shortfall_w`.
- Reaction takes seconds (meter period plus Modbus), so short spikes
  still pass the limit.
- **Seen on the device (2026-12-24):** anti-feed honours 44003. With a
  2300 W cap and a 3755 W house, the battery gave 2293 W and the meter
  read 1446 W, for a 1500 W limit.
- **Unverified on the device:** how fast it follows, and whether 44003 is EEPROM-backed as the neighbouring
  cutoffs are. See the bench list in `docs/validation-checklist.md`.

## Alternatives rejected

- **Force-discharge setpoint (42021):** exports on a load drop and
  runs on after a crash. Reconsidered 2026-12-24, because it is
  probably volatile like 42020 and would not wear flash: zero-export
  outweighs that, and few writes solve most of it.
- **Uncapped anti-feed above the limit:** safe and uses only proven
  registers, but spends the battery on the whole house. It is the
  fallback if the bench test shows 44003 is unsuitable.
- **A separate exclusive mode:** would leave peaks uncovered whenever
  arbitrage or UPS is wanted.
