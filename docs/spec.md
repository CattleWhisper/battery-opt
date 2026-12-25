# Spec: Charge/Discharge Optimiser

**Version:** 0.2
**Status:** draft for review
**Precedes:** `docs/plan.md`

> Constants, glossary and invariants live in `CONTEXT.md`. This document does not repeat them.

---

## 1. Objective

A Home Assistant integration that, each day after OMIE publishes day-ahead prices, computes the optimal charge/discharge plan for the next day's 96 fifteen-minute intervals and executes it through the `marstek_venus_modbus` integration.

**Why:** the static seasonal schedule yields **€196/year measured** (Task 6 backtest; the MA30-era estimate was ~€267). The dynamic optimiser adds **+€163/year measured** (+€131 at Checkpoint B, before it became exact; estimated €30–80 pre-backtest) by exploiting:

1. picking the cheapest quarter-hour within each period;
2. the seasonal inversion of the charging window (vazio in winter, midday in summer);
3. the decision **not** to cycle on days without sufficient spread.

**Non-goal:** forecasting prices. Next-day prices are the result of an auction that has already cleared. This is deterministic optimisation, not forecasting.

**Non-goal:** replacing the `marstek_venus_modbus` integration. This integration is a **planner**, not a driver (see ADR-0004).

### Success Criteria

| # | Criterion | Verification |
|---|---|---|
| SC-1 | Zero-export respected | Export meter at zero over 30 days |
| SC-2 | Contracted power respected | No breaker trips; `total_load <= 4400 W` in the plan |
| SC-3 | Reserve floor respected | `SoC >= 27%` in every interval |
| SC-4 | Beats the static baseline | Realised saving ≥ static + €30/year |
| SC-5 | Graceful degradation | With no prices, runs the fixed seasonal schedule without intervention, marked `fallback: static` on the plan sensor |
| SC-6 | Ponta covered | Summer months: ≥95% of ponta consumption served by battery or solar. Winter months: tracked against the one-unit deliverable ceiling — 3.46 kWh per charge vs the 5.2 kWh weekday demand (~67%, Checkpoint B measurement) — not gated |
| SC-7 | Calendar correct | Weekly totals: 15 h ponta (summer), 25 h (winter) |

---

## 2. Assumptions

**Correct these now, or development proceeds on them:**

1. **Marstek Venus E 3.0** already purchased, 5.0 kWh usable, 2500 W, 90% round-trip.
2. Marstek smart meter installed; **zero-export active**.
3. Contracted power **4.6 kVA**, no intention to increase.
4. Household load **flat at ~1.04 kW**, dominated by AC and homelab running 24/7.
5. Target tariff: **EDP Indexada Horária DD+FE, tri-horária, weekly cycle**.
   A 35% energy discount runs on the current simples tariff for the next
   3 months, during which the fixed tariff beats indexed-plus-battery by
   ~€118/year. The switch decision is taken when that promotion expires;
   at the 15% discount level, switching is worth ~€183/year.
6. Control via **local Modbus TCP**, through the `marstek_venus_modbus` integration.
7. A 460 W balcony solar panel may or may not be installed. The system works either way.
8. **Home Assistant's timezone is Europe/Lisbon** — enforced by the config flow (2026-08-07): the tariff calendar, the OMIE market day and every wall-clock trigger are Portugal-local.

---

## 3. Tech Stack

| Component | Choice | ADR |
|---|---|---|
| Form factor | **Custom integration** (HACS) | ADR-0002 |
| Repository | **Single**, with `core/` free of HA dependencies | ADR-0001 |
| Optimiser | **Own, exact** (a greedy until 2026-12-24) | ADR-0003 |
| OMIE prices | HA core `omie` integration — the `get_prices_for_date` service (its sensors carry only the current price) | — |
| Battery | `marstek_venus_modbus` via service calls | ADR-0004 |
| Tests | `pytest` + `pytest-homeassistant-custom-component` | — |
| Solar | `forecast_solar` or `solcast` | — |

---

## 4. Price Model

```
price[i] = P_OMIE[i]/1000 x (1 + PERDAS) x K1 + K2 + TAR_energia(period(i))
```

Terms deliberately **excluded** from the optimisation, being uniform constants that cannot change the optimum:

- `K3` (€/day) and `TAR_POTENCIA` (€/day) — additive constants
- `VAT` — uniform multiplier

Include both in the reporting module only.

**Known risk:** on Indexada Horária the loss coefficient varies per quarter-hour rather than being fixed at 16.4%. Overnight losses tend to run below average and peak losses above — which works slightly **against** us, since we charge off-peak and discharge on-peak. Use 16.4% flat in v1 and record the deviation against the invoice.

---

**Tariff parameter (ADR-0012).** The formula above is Indexada Horária. The
configured `Tariff` (`core/tariff.py`) selects the pricing — `fixa` (a
contract price per period, no OMIE), `indexada_media` (each price group at
the billing window's average OMIE, K1 1.10; estimated in production from
the trailing 30 archived days) or `indexada_horaria` (the formula above,
K1 1.08) — the option (simples / bi / tri, each with its own TAR energia)
and the cycle (semanal / diário). The default, and every entry migrated
from before the parameter, is Indexada Horária tri-horária semanal. A flat
tariff (fixa or Média, simples) forces UPS mode (ADR-0011 amendment).

## 5. Tri-horária Weekly Calendar

A pure function, no I/O, versioned by effective date (ADR-0005). See `docs/tariff-reference.md` for the full tables and the mandatory test cases.

Summary:

| | Vazio | Ponta | Cheias |
|---|---|---|---|
| **Summer, Mon–Fri** | 00:00–07:00 | **09:15–12:15** | remainder |
| **Summer, Saturday** | 00:00–09:00, 14:00–20:00, 22:00–24:00 | — | 09:00–14:00, 20:00–22:00 |
| **Winter, Mon–Fri** | 00:00–07:00 | **09:30–12:00, 18:30–21:00** | remainder |
| **Winter, Saturday** | 00:00–09:30, 13:00–18:30, 22:00–24:00 | — | 09:30–13:00, 18:30–22:00 |
| **Sunday** | all day | — | — |

Summer = last Sunday of March → last Sunday of October.

The daily cycle (same spans every day, vazio 22:00–08:00) and bi-horária
(vazio as above, fora de vazio = ponta + cheias) are selectable through the
tariff parameter (ADR-0012); tables in `docs/tariff-reference.md` §3.

---

## 6. Constraints

| ID | Constraint | Expression |
|---|---|---|
| C-1 | Zero-export | `discharge[i] <= net_load[i]` |
| C-2 | Discharge power | `discharge[i] <= P_DIS_MAX` |
| C-3 | Charge power | `charge[i] <= min(P_CHG_MAX, P_USABLE - house_power[i])` |
| C-4 | Reserve floor | `SoC[i] >= CAP_MIN` |
| C-5 | Ceiling | `SoC[i] <= CAP_USABLE` |
| C-6 | Efficiency | `SoC[i+1] = SoC[i] + charge[i]*eta_c - discharge[i]/eta_d`, `eta_c = eta_d = sqrt(0.90)` |
| C-7 | Exclusivity | `charge[i] * discharge[i] = 0` |
| C-8 | Wear cost | `price[d] > price[c]/eta_rt + WEAR_COST` |

`net_load[i] = max(0, house_load[i] - solar[i])` — solar is self-consumed first; it never charges the battery via the grid.

**Prices may be negative.** OMIE can clear below zero (SDAC floor ~−500 €/MWh); nothing in the constraints or the algorithm may assume `price >= 0` — no `abs()`, no `max(0, price)`. C-8 handles the sign correctly as written: a negative `price[c]` divided by `eta_rt` becomes more negative, which is the right economics. Delivered price stays positive in practice because K₂ and the TAR are added regardless of sign. Full analysis: `docs/findings.md` §Negative OMIE prices.

---

## 7. Algorithm

```
1. Compute per-interval capacities (C-1..C-3)
2. Backwards, from the last interval to the first:
     worth = value of one more stored kWh from here on, by kWh already
             stored, as steps in falling order (0 at the end of the day)
     add two steps for this interval:
       buy  = price / eta_c                  (up to the charge limit)
       sell = (price - WEAR_COST) * eta_d    (up to the discharge limit)
     keep the steps that lie between CAP_MIN and CAP_USABLE
3. Forwards: charge while stored energy is worth >= buy, discharge while
   it is worth <= sell, otherwise hold
4. Return the plan
```

**Complexity:** O(n²), n = 96 → well under a millisecond.

**Exact** (2026-12-24, ADR-0003 amendment): no plan within C-1..C-7 saves
more over the day. The tests compare it with every possible plan on small
days. The exception is a delivered price below about -€0.18/kWh, where
burning energy in the round trip would pay: such an interval only charges.
The v1 greedy lost ~€32/year, all in winter: it filled the battery at night
for the evening ponta and had no room to serve the morning one too.

**Implementation note (Checkpoint A):** `core/optimiser.py` guarantees C-1..C-7 **by construction** rather than by checking and repairing the plan; the executor still runs an independent validation of every plan before actuation (spec §11).

**Charge-window arming (owner decision 2026-08-13, both planners):**
after the solve/window fill, every quarter that could still profitably
feed a remaining discharge stays a CHARGE quarter at a marginal
`ARMED_CHARGE_KWH` (0.04 W state selector, ADR-0007 — not an energy
claim), shaved off the run's own allocation so totals, the trajectory
and the day-chaining seed are conserved. The greedy arms forward past
each run while the C-8 condition holds against the cheapest discharge
still ahead (never past the last discharge); the static plan arms its
whole seasonal window. Rationale: the modelled charge energy is a
floor, not a guarantee — anti-feed discharges track REAL load (often
deeper than forecast) and the ADR-0007 loop throttles under house
load — so the run-time pair (loop at full power + the firmware
percent-target, which self-corrects any start-SoC error) owns the
stop, and shortfalls recover in the armed time instead of persisting
into the next ponta. Cost: the plan may model a few 1e-4 EUR of
insurance; the armed tail appears in `schedule` as ~0 W charge
segments.

**Held charge (ADR-0014, tariffs that are not dynamic: fixa, Média):**
every plan stays in CHARGE for the whole low-price period, every day, so
the firmware makes up the standby loss (about 6% a day in HOLD). The
optimiser runs as `solve_held`: energy left at midnight is worth
`lowest price / eta_c`, so the solve fills the battery in that period and
never sells for less than the refill costs. The static schedule uses the
same period instead of the seasonal windows. Seeds and fills leave
`ARMING_HEADROOM_KWH` free so a full battery can be held within C-5.

---

## 8. Interfaces

### Inputs

| Source | Availability | Fallback |
|---|---|---|
| OMIE D+1 prices | ~13:30 daily | Fixed seasonal schedule |
| TAR calendar | pure function | — |
| Load forecast | median of the last 4 same-weekday occurrences (gap-tolerant per slot down to 2 of 4 present, owner 2026-08-27), the quarter-resolution load archive preferred over the hour-expanded recorder adapter per date, today's own remaining hours further scaled by observed-so-far ÷ forecast-so-far (clamped 0.3–3.0×) — `core/forecast.py` | flat 1.04 kW |
| Solar forecast | `forecast_solar` | 0 |

The SoC is not a run-time input (ADR-0008, owner 2026-08-07), with
one exception: **ADR-0010's midnight seed sync (owner 2026-08-31)**.
When a SoC sensor is configured, the day's start SoC is MEASURED —
read once, inside `SOC_SYNC_WINDOW_MINUTES` after local midnight,
freshness judged on `last_reported` so a battery resting at a flat
SoC is not mistaken for a dead one, all-or-nothing across the fleet,
clamped into `[cap_min, cap_usable]` and persisted so a restart keeps
the morning's value. It outranks every modelled seed below, but
today's own pinned record still wins so intraday refreshes never flip
it. Unset, stale, unreadable or past the window, all of it falls back
to the modelled chain described here. This exists because a seed that
understates the battery ends the ponta discharge early (observed
2026-08-31: plan at the floor by 11:00, real battery at 44%, the rest
of ponta bought from the grid). Everything else stays SoC-free — the
reserve floor is still the battery's, and the plan still never
extends discharge past the modelled floor (ADR-0010 rejects arming it:
the V3's 44001 cutoff is MISSING, so nothing would stop the drain at
the reserve). The modelled day seed follows the ACTUATED regime
(revised 2026-08-13 with Task 12). **Under dry-run (static
actuation):** every plan — the executor's static plan, the static
fallback, the advisory greedy and tomorrow's preview — seeds its day
at the previous weekday's PLANNED static end SoC (virtual
day-chaining, `core.static_schedule.chained_start_soc`, 2026-08-07/08):
the summer schedule charges at midday AFTER the morning ponta, so a
floor-seeded summer day can never discharge — the battery would sit
full all summer and Checkpoint C's ponta-coverage criterion could not
be met, and a floor-seeded advisory trajectory would never match the
real SoC it exists to be compared against. The seed is the plan's own
model rolled forward (exact: every weekday's charge window fills to
capacity from any start, so its end is start-independent; weekends
are no-ops that pass SoC through), never a readback — ADR-0008
stands. In winter the previous weekday ends drained, so the chained
seed IS the floor. **The GREEDY chains its own end (owner
2026-08-13):** today's greedy starts where yesterday's greedy ended —
the coordinator persists each day's record (date, the start seed
used, the planned end) in a Store, so the chain survives restarts and
intraday refreshes keep a pinned, stable seed. The regime default
applies ONLY when no yesterday record exists (first run, HA off
yesterday, yesterday a static fallback): the static chain under
dry-run, the reserve floor with dry_run off. After a full sell-down
the next greedy day therefore starts low and buys the night's cheap
quarters before the morning ponta — one continuous greedy trajectory,
the same convention the backtest chains both strategies under.
(Extreme negative-price days leave the end above the floor; the chain
carries it exactly.) Daily savings keep the backtest's convention:
charge cost books on the day it is bought, discharge revenue on the
day it is sold — energy carried in from yesterday is sunk-cost free
energy.

**Standby self-discharge (owner 2026-08-17):** the measured ~19 W
drain (`self_discharge_w`, CONTEXT.md) is subtracted from every
published SoC trajectory and from the chaining seeds — the static
chain's weekday simulation drains, intervening no-op weekend days
drain through, and the greedy records its drained end — always
clamped at the reserve floor (the drained line models the battery
defending its own floor). The optimiser, `validate_plan`, the
firmware backstop target and the backtest stay flow-only
(docs/findings.md holds the rationale; CONTEXT.md the trap).

### Outputs (entities)

| Entity | Description |
|---|---|
| `sensor.battery_opt_plan` | Current action; attributes carry `schedule` — the advisory plan as merged charge/discharge windows `{start, end, direction, power_w}` (ISO timestamps with offset, hold windows omitted), one flat list spanning today and, once D+1's own price series builds, tomorrow (seeded at the reserve floor, not chained from today — decision 9) — and `static_schedule`, the static baseline in the same format over the same span, for the greedy-vs-static comparison graph (the Task 12 dry-run view) |
| `sensor.battery_opt_forecast_savings` | Forecast saving vs. not cycling |
| `sensor.battery_opt_vs_static` | **Forecast gain vs. the fixed schedule — the metric that justifies the project** |
| `sensor.battery_opt_realised_savings` | Ex-post realised saving today from MEASURED battery flows (Task 13): power-sensor slices, closed at least every 5 minutes, valued at the delivered price of their quarter, wear at TRUE wear per discharged kWh (no SoC — ADR-0008); month-to-date realised/forecast and their deviation in attributes; unavailable without `CONF_BATTERY_POWER_SENSOR` |
| `sensor.battery_opt_current_price` | Delivered price now per the EDP Indexada formula (€/kWh, excl. fixed terms and VAT); declared like core OMIE's price sensor so the Energy dashboard accepts it as a grid price entity; attributes carry `prices` — merged segments `{start, end, price_eur_kwh, tar_period}` (split at every TAR boundary so each value is checkable against the tariff table), spanning today and, once D+1's own price series builds, tomorrow |
| `sensor.battery_opt_soc_forecast` | Planned SoC for the current quarter-hour (%, same unit as the battery's own SoC sensor, for direct forecast-vs-real comparison — the Checkpoint C soak metric); full day trajectory (97 boundary values, kWh and %) in attributes, sourced from the executor's actuated plan when a battery runs, the advisory plan otherwise — plus both plans separately as `greedy_trajectory_pct` (None in the static fallback) and `static_trajectory_pct`, extending to 48 h (193 boundary values) once tomorrow's preview builds, for the real-vs-greedy-vs-static overlay. Both lines are continuous across midnight: the static chains its own end, tomorrow's greedy seeds from TODAY'S greedy end (owner 2026-08-13). All published trajectories subtract the measured standby self-discharge (~19 W, owner 2026-08-17), clamped at the reserve floor |
| `sensor.battery_opt_best_periods` | Start of the next not-yet-ended best appliance period (timestamp device class) across today and tomorrow, from the delivered-price vectors at the shared defaults (maximal cheap stretches at or below min + 30% of the range, ≥ 30 min, top 3); attributes carry both days' lists in time order (`periods` / `tomorrow_periods`, `{start, end, avg_price_eur_kwh}`), the mirrored expensive tier (`expensive_periods` / `tomorrow_expensive_periods` — maximal runs at or above max − 40% of the range (owner-tuned), deliberately wider than cheap: the tiers steer the HUMAN toward cheap energy and are read by no planner; for the traffic-light day strip) plus each day's cheap cutoff, average price and `reference_lookback_days` — the dashboard face of the `get_best_periods` service, one detection, two faces. The range is sized off the trailing `BEST_PERIODS_LOOKBACK_DAYS` (7) days of ARCHIVED prices plus that day's own vector, not that day alone (owner 2026-08-27) — a naturally flat day no longer reads most of itself as "expensive" purely from its own narrow spread; a fresh install with no archive yet falls back to the single-day range unchanged. Today's and tomorrow's history is the SAME shared archive, but each day is widened only by its OWN vector, never the other's — one day's freak price swing can never swamp a neighbouring day's classification (see `coordinator.py`'s `best_periods_history_eur_kwh` and `sensor.py`'s `_reference_prices`) |
| `sensor.battery_opt_load_mae` | Mean absolute error (W) of yesterday's load forecast vs. observed, computed at day close; unavailable until a load meter is configured and one full day has closed (plan Task 11) |
| `sensor.battery_opt_cost_today` | Grid-import cost today, EUR, excl. VAT (Task 13 pulled forward): variable = Σ(meter delta × delivered price at that instant, negative deltas from a meter reset counting as 0; a delta metered across midnight is split by time) + the daily fixed term (K3 + TAR potência); `state_class` TOTAL, `last_reset` at local midnight; attributes `variable_eur`, `fixed_eur`, `energy_today_kwh`; unavailable without a configured grid-import energy sensor |
| `binary_sensor.battery_opt_healthy` | With a battery: the executor's safe-to-actuate latch — off on an invalid plan or a three-strike driver failure. Missing prices are NOT unhealthy there: the static fallback still actuates, marked `fallback: static` (SC-5). Planning-only: off when no price vector can be built, since plans are then impossible |
| `switch.battery_opt_executor_actuation` | Manual override (default on, restored across restarts): off = the executor keeps planning and validating but skips every driver write; its commanded state is forgotten while off, so re-enabling replays the full transition — safe after manual battery control. Active mode only |
| `switch.battery_opt_charge_loop_actuation` | Manual override for the charge-power loop: off = keeps computing (fallback flag stays live), writes no setpoints. Exists only when the loop's sensors are configured |
| `button.battery_opt_recalculate_plan` | Immediate full recomputation (direct refresh: refetch prices, rebuild the load forecast, re-solve today + tomorrow's preview); recomputes only, never actuates |
| `button.battery_opt_apply_plan` | Runs a real executor tick now instead of at the quarter boundary — validation, the override gate and the health latch all apply; idempotent via the write-once tracking. Active mode only |

### Outputs (services)

`battery_opt.get_best_periods` (supports response, registered from
`async_setup` so it survives entry reloads): finds the cheap periods
of a day's delivered-price vector — the daily "run high-power
appliances here" digest an automation turns into a notification.
Periods are MAXIMAL (owner 2026-08-17): every contiguous run of
quarters at or below the cheap cutoff is reported whole ("12:15–16:00"
and the "08:45–09:15" dip before a spike, never a fixed-duration clip
out of a valley). The cutoff is min + threshold × (max − min) over
the bounded range — a fraction of the SPREAD, not of the price level,
so it survives negative prices and collapses gracefully on a flat day
(one all-day period: any time is fine). The range comes from the
trailing week of ARCHIVED prices (strictly before today — never the
requested day's own still-live vector, so requesting "tomorrow" never
lets today's freak swing set tomorrow's cutoff) unioned with the
requested day's own bounded segment; an empty archive (fresh install)
reduces to exactly the single-day cutoff (owner 2026-08-27, see
`archive.async_recent_delivered_prices`). Fields: `day` (today /
tomorrow, tomorrow only after OMIE publishes ~13:30 CET),
`min_duration` (shorter runs drop; rounded up to whole quarter-hours,
default 30 min), `threshold` (percent of the range, default 30),
`count` (cheapest kept, default 3) and optional `after` / `before`
time-of-day bounds — the cutoff is computed WITHIN the bounds, so
"from 08:00 on" ranks against what is actually reachable, and the
history is bounded the same way on every pooled day. Response:
`{day, prices_padded, day_avg_price_eur_kwh, threshold_price_eur_kwh,
periods: [{start, end, avg_price_eur_kwh}, …]}`, in time order.
Deliberately price-only: the plan is not consulted — the delivered
price is the correct marginal signal for the extra grid energy an
appliance draws, and battery coverage merely swaps it for vazio
energy plus wear, which the plan already prices in. Core detection in
`core/appliance.py` (HA-free; "window" there, never "period" — the
TAR term stays unambiguous); shared with the best-periods sensor so
both faces always agree.

### Actuation — control state machine (ADR-0006)

Service calls against `marstek_venus_modbus` entities. **Never direct
Modbus writes** (ADR-0004). One state machine, three battery states,
mapped from the plan each interval:

| State | Mechanism | Plan mapping |
|---|---|---|
| **CHARGE** | External control: force-charge; power owned by the charge-power loop (ADR-0007, Task 15) | `charge_w[i] > 0` |
| **HOLD** | External control: force-mode standby | `charge_w[i] = discharge_w[i] = 0` |
| **DISCHARGE** | Firmware **anti-feed** (auto zero-export via the paired meter) | `discharge_w[i] > 0` — the value selects the quarter; magnitude is the firmware's |

**The plan carries states only (ADR-0007, owner 2026-08-07).** The
optimiser's power vectors remain its internal energy accounting
(C-3..C-6 need a power model), but actuation reads them solely as
state selectors: `> 0` or not. Both run-time magnitudes are closed
loops — discharge against the meter (firmware anti-feed), charge
against the contracted-power ceiling (the loop below).

**Executor plan source (Task 12, shipped 2026-08-13; `dry_run`
default ON):** with `dry_run` on, the executor actuates the chained
static schedule and the coordinator's greedy stays advisory — the
permanent dry-run. With it off, the executor adopts the coordinator's
validated greedy, taking the newest one published on every tick (the
coordinator solves again through the day), as `DynamicDayPlan` — the
plan together with the params and load/solar vectors it was built
with, so the executor's per-tick re-validation uses the same inputs
(validating against the executor's own flat load would produce false
C-1 violations). It falls back to the chained static whenever no
trustworthy greedy exists (prices missing, failed solve), and a
fallback day upgrades on the first tick after the greedy appears. An
invalid dynamic plan is demoted to static, never actuated (decision
6), notified at most once a day. The plan sensor's
`executor_plan_source` attribute reports `static` / `greedy` /
`static-fallback`. Flip `dry_run` only after the Checkpoint C review,
having first compared a week of the advisory schedule against actual
behaviour (plan Task 12 verification).

**Transitions** (entity operations; underlying registers noted for
cross-checking against community sources):

- **→ CHARGE:** `rs485_control_mode` on (42000) → `set_charge_power`
  (42020) → `charge_to_soc` backstop (42011, see below) → `force_mode` =
  charge (42010=1).
- **CHARGE/HOLD internal:** setpoint changes are single writes;
  `force_mode` charge ↔ stop.
- **→ DISCHARGE:** `force_mode` = stop (42010=0) → `rs485_control_mode`
  off (42000) → `user_work_mode` = anti-feed (43000=1), **re-asserted on
  every transition** — entering force mode flips the work mode to manual
  (item 2, confirmed on-device). Releasing external control *appeared*
  to restore anti-feed on the current firmware, but nothing is assumed:
  the re-assert stays.
- **DISCHARGE → HOLD:** `rs485_control_mode` on (42000) → `force_mode` =
  stop (42010=0).

**Orders are confirmed (2026-12-24):** each service call waits for its
outcome, up to 15 s, and an error, a timeout or a missing or unavailable
entity counts toward the three strikes. Entities still loading during
Home Assistant's startup are retried without a strike. Switching
executor actuation off forgets what was commanded, so switching it on
replays the full transition at the next tick.

**Charge stop policy (decided 2026-08-07):** time-boxed — the plan says
which quarters are CHARGE and the executor exits the state on schedule.
Additionally write `charge_to_soc` (42011) = the window's planned end
SoC (small margin, capped at 100) as a firmware backstop against the
integration dying mid-window. Item 3 confirmed on-device that 42011
coexists with force-charge, so the backstop is active — and since the
kill-test found **no watchdog** (item 1, 2026-08-11), it is the
**load-bearing** stop for a dead integration mid-charge, not
belt-and-braces: treat `charge_to_soc` as required in active mode.
(No SoC readback confirms the stop — ADR-0008.)

**Charge-power control loop (ADR-0007, Task 15 — decided and
implemented 2026-08-07; bench verification pending):** while the state
machine is in CHARGE, a loop faster than the 15-minute executor owns
the `set_charge_power` setpoint:

```
other_load = highest of the last 60 s of
             measured_grid_import_w - battery_charge_w
setpoint   = clamp(P_USABLE_W - other_load, 0, 2500)   # floor to 50 W
```

- Triggered by grid-import power sensor updates; rate-limited (min
  ~5 s between writes) with a ~100 W deadband so meter noise does not
  chatter the register (42020 is volatile — no EEPROM concern, only
  churn).
- `P_USABLE_W = 4400` keeps the standing 200 W margin against the
  4.6 kVA contract (invariant #2, now enforced against MEASUREMENT).
- Inputs: a grid-import power sensor (W) and the battery's own power
  sensor (to subtract its draw from the import reading) — both new
  optional config entities; the loop only runs when both are set. The
  battery sensor follows the HA battery convention (positive =
  discharging, owner 2026-08-11); the HA wiring negates it, so the
  loop's `battery_charge_w` and `core.reporting` stay charge-positive.
- Fail safe: either sensor unavailable → fall back to a conservative
  static 2000 W (the previously proven value), flagged in the plan
  sensor's attributes; sensor recovers → loop resumes.
- Entry setpoint on → CHARGE: the loop's current computed value when
  available, else the 2000 W fallback.
- Planning-side C-3 uses `min(2500, P_USABLE - forecast_load)` as the
  per-quarter charge capacity — an energy-model estimate; the loop is
  the enforcement. The old static 2000 W ceiling is superseded (the
  §11 "ask first: charging above 2000 W" — this decision is the owner
  asking).

**Firmware SOC cutoffs (decided 2026-08-07):** `charging_cutoff_capacity`
(44000) = 100 % and `discharging_cutoff_capacity` (44001) = 27 % are
written **once at integration setup** — never per transition; the 44xxx
block is EEPROM-backed, and equal values are never rewritten
(compare-before-write). The discharge cutoff IS the run-time floor
mechanism (ADR-0008). **Implementation finding (2026-08-07):** the
upstream register map lists both cutoff numbers as MISSING on the Venus
E V3 — the entities do not exist there at all, so on V3 the cutoff
config fields stay empty, the setup write is skipped with a log line,
and the device's own internal minimum governs during anti-feed.

**Guards during DISCHARGE (revised 2026-08-07, ADR-0008):** zero-export
AND the reserve floor are both delegated to the firmware. The original
integration-level SoC floor guard was removed: it read the SoC through
the coordinator, which keeps its last value when the sensor dies, so
the guard was blind exactly when it mattered while making the system
look protected. The floor is a planning constraint (C-4); at run time
the battery manages it. A meter-pairing guard is added only if the
Modbus integration exposes a health/pairing observable; until then,
pairing-loss behaviour is verify-on-device item 6 — answered
2026-08-11: pairing loss stops the output dead (no CT data, no
output), the safe behaviour.

**No watchdog on this firmware (measured 2026-08-11, item 1):** the
community-reported ~15 s force-mode watchdog never fired in a
network-cut test — force-charge continued for over 2 min with all
Modbus traffic stopped. The keepalive constraint on the scan interval
is therefore moot (polling cadence is a data-freshness concern only),
and nothing stops a runaway CHARGE but the 42011 backstop and the
executor's own time-boxing. Still over the single Modbus TCP
connection the unit accepts; write setpoints once, rewrite only on
decision changes. Re-measure after every OTA — a future firmware may
(re)introduce the watchdog.

**Failure semantics (asymmetric by design; revised 2026-08-11 after
item 1):** integration dead during DISCHARGE → battery stays in
anti-feed: zero-export, still serves the house — safe. Dead during
CHARGE → **no watchdog stops it**: the charge runs on until the 42011
charge-to-SoC backstop target — bounded and cheap, but only because
the backstop is written on every CHARGE entry. Dead during HOLD → the
battery stays in the commanded external-control stop, doing nothing —
HOLD survives.

**Unloading the entry (2026-12-24):** disabling, deleting or reloading
the integration ends a running CHARGE (`force_mode` = standby, tried
twice, notification if it fails) and leaves HOLD and DISCHARGE alone. A
reload resumes the charge at once. With the manual override on, nothing
is written. A Home Assistant shutdown or restart does not unload
entries: the 42011 backstop still covers it.

**On-device verification checklist** (run before enabling actuation, and
**re-run after every firmware OTA** — the watchdog and mode-flip semantics
are undocumented firmware behaviour):

Executed 2026-08-11 — all seven answered; full results register in
`docs/findings.md` and `docs/validation-checklist.md`:

1. Kill the integration with force-charge active; time the self-stop
   (~15–30 s expected). Determines whether shutdown safety writes are
   belt-and-braces or load-bearing. — **No self-stop within 2 min: no
   watchdog. The 42011 backstop is load-bearing**
2. Confirm: 43000 is writable directly; entering force mode flips 43000
   to manual; releasing external control alone does *not* restore
   anti-feed. — **Confirmed writable and the force-mode flip; releasing
   external control appeared to restore anti-feed, but the per-transition
   re-assert stays (assume nothing)**
3. Confirm 42011 works alongside force-charge (charge stops at target).
   — **Confirmed**
4. Confirm 44001 accepts the 27 % write on this firmware. — **Not
   exposed for the V3 (upstream MISSING) — the expected clean absence;
   the device's internal minimum governs**
5. DISCHARGE → HOLD: anti-feed disengages cleanly when external control
   takes over. — **Confirmed**
6. Meter-pairing loss during anti-feed: does discharge stop dead (safe)
   or misbehave? — **Stops dead (safe)**
7. Confirm polling at the configured scan interval suppresses the
   watchdog indefinitely. — **Moot: no watchdog (item 1)**

### Power-limit mode (ADR-0013)

`switch.battery_opt_power_limit_mode` holds grid import at
`number.battery_opt_power_limit` (exact, W). On each meter reading, for
planned CHARGE and HOLD quarters:

- house over the limit → anti-feed with `max_discharge_power` (44003)
  set to the excess, rounded up to 250 W. The cap is written first. It
  rises at once and falls only to the highest need of the last 2
  minutes, because the register may wear;
- house under the limit, planned CHARGE → force-charge at
  `limit - house`, rounded down to 50 W, to the plan's own target; HOLD
  when that is under 100 W;
- house under the limit, planned HOLD → HOLD (ADR-0014).

Planned DISCHARGE quarters run uncapped. The house load is the highest
of the last 60 s. A missing sensor, a meter silent for 120 s or a battery
reading that contradicts its last command for 120 s suspends the mode
and notifies once. Until the readings return nothing charges: a running
charge stops, anything else is left as it is for 120 s and then goes to
HOLD; only a planned DISCHARGE runs. While Home Assistant is starting,
missing sensors count as loading, not lost. The actuation override, plan validation
and three-strike health policy all still apply.

### UPS mode (ADR-0011)

`switch.battery_opt_ups_mode` replaces the day's plan with one that
charges on the cheapest energy and **never discharges**, holding the
pack as backup against a grid failure. It is a mode, not a gate: the
executor keeps planning, validating and actuating, but only the
CHARGE and HOLD states are reachable.

**Plan:** `core/ups.py`. `discharge_w` is structurally zero — no code
path writes one. Charging goes into the cheapest quarters of the day
(delivered prices; TAR ranking offline), sized to refill the pack,
with the window sized from the reserve floor so it does not shrink
when the model believes the pack is already full. The remainder of
that window is ARMED at the ADR-0007 state selector, funded by
`ARMING_HEADROOM_KWH` held back from the C-5 ceiling, so the charge
loop and the firmware percent target can top up a real SoC that sits
below the modelled one. Under a tariff that is not dynamic the window is
at least the whole low-price period (ADR-0014).

**Precedence:** UPS mode wins over `dry_run` (both of whose options
discharge) and over the greedy/static fallback chain. A published UPS
plan that fails validation demotes to the executor's own offline UPS
plan, never to the static schedule.

**Source of truth:** `coordinator.ups_mode`, read live by the
executor on each tick; published plans carry a `ups` flag and are
adopted only when it matches, which closes the toggle race.

**Out of scope:** the grid-failure switchover itself (the battery's
own EPS function, on its own output circuit — neither performed nor
verified here), grid-failure detection, and any change to the reserve
floor or the contracted-power ceiling.

### Multi-battery fleet (ADR-0009, Task 16)

Implementation started ahead of a second-unit purchase (owner
2026-08-18); N=1 must behave identically throughout.

**Config shape:** each battery is a config **subentry** (type
`battery`) carrying its seven entity pickers, its battery power
sensor, its usable capacity (kWh) and its standby self-discharge (W).
The parent entry keeps everything house-level (grid power/energy
sensors, load sensor, reserve floor %, wear, plan-wear, dry-run).
Entry migration v1→v2 moves the legacy flat battery group plus
capacity/self-discharge into subentry #1; with no subentries the
parent values (then the defaults) still drive planning-only mode.

**Fleet driver:** one `MarstekDriver` per subentry — each unit keeps
its own three-strike counter and commanded-state cache, and its own
`marstek_venus_modbus` instance owns its Modbus connection (ADR-0004
extends per device). A broadcast wrapper drives them as one: states go
to every unit, SoC cutoffs are written per unit, and the fleet is
unavailable the moment ANY unit is — with no firmware watchdog, a
half-commanded fleet is worse than a stopped one.

**Planning:** one virtual battery — capacities and self-discharges
sum, the floor is floor_pct × Σ capacities, power limits are
N × device max (C-3 still clamps to the house ceiling). The optimiser,
static schedule, chaining, arming and validators run unchanged.

**Charge-power allocation (the one shared resource):** the single
ADR-0007 loop computes `other_load = import − Σ(unit battery powers)`
and one total target `min(N × 2500, P_USABLE − other_load)`, then
splits it in capacity-proportional shares —
`unit_setpoint = total × cap_unit / Σ caps` (3 800 W over 5 + 7 kWh →
≈1 583 W / ≈2 217 W), capped at each unit's device max with the excess
redistributed, floored to 50 W steps. Equal C-rate keeps the fleet's
SoC percentages in lockstep, so the single charge-to-SoC backstop
percentage stays valid fleet-wide. Independent per-unit loops are
rejected (mutual-inflation oscillation — ADR-0009).

**Realised savings** integrates the SUM of the unit power sensors.
Per-subentry device pages with per-unit health entities are a Task 16
follow-up. **Bench gates before any N≥2 actuation:** re-run this
section's on-device checklist on the fleet — simultaneous anti-feed
interplay against one meter, the no-watchdog check per unit/firmware.

---

## 9. Triggers

| Time | Action | On failure |
|---|---|---|
| 13:45 | Fetch D+1 prices, compute, archive | Retry 14:15, 15:00, 16:00; then fixed schedule marked `fallback: static` (planning-only additionally reports `healthy=off`; with a battery, healthy stays the executor's latch and static actuation continues — see §8) |
| 00:00:30 | Refresh so today's vector loads seconds after the date change (the 15-min poll would otherwise lag, blanking the price sensor and the cost tracker's lookup) | — |
| Every 15 min | Apply the current interval's state (CHARGE setpoint / HOLD / DISCHARGE) | 3 Modbus failures → `healthy=off` + notification |
| 00:05 | Close the day: load archive + MAE (the realised tracker folds its day at its own 00:00 roll) | — |
| 00:00 on month change | Monthly reconciliation report (Task 13): persistent notification with realised vs forecast savings (the forecast of the plan in use: the static schedule while `dry_run` is on); deviation, over the days that have both, beyond ±10% flagged. Fired by the realised tracker's day roll; a restart landing in a new month sends it late rather than never | — |
| 02:00 daily | If today is the last Sunday of Mar/Oct: persistent notification prompting manual verification of the seasonal switch | — |

*(A 23:55 plan-vs-real-SoC validation row was removed 2026-08-07: obsolete under ADR-0008 — no SoC is read.)*

---

## 10. Testing Strategy

| Level | Target | Method |
|---|---|---|
| **Unit** | `calendar.py` | Mandatory test table (`docs/tariff-reference.md`). Verify weekly totals |
| **Unit** | `prices.py` | Reconstruct a known price from real OMIE data and compare against the invoice |
| **Property** | `optimiser.py` | No plan violates C-1..C-7, over 1000 random days |
| **Property** | `optimiser.py` | Saving ≥ the fixed schedule's saving, always |
| **Backtest** | system | 12 months of OMIE; compare dynamic vs. static vs. no-cycling |
| **Integration** | driver | Fake driver; verify the service-call sequence |
| **Unit** | state machine | Every transition sequence and guard (spec §8), against a fake driver |
| **Acceptance** | production | Real invoice vs. `reporting.py`, monthly |

---

## 11. Boundaries

**Always**
- Validate the plan against every constraint **before** actuating
- Archive every plan and every outcome — without this there is no backtest and no second-unit evaluation
- Keep the fixed seasonal schedule working and tested
- Record the deviation between forecast and invoiced saving

**Ask first**
- Increasing contracted power
- Lowering the reserve floor below 27%
- ~~Charging above 2000 W~~ — asked and decided (owner, 2026-08-07,
  ADR-0007): the run-time limit is the charge-power loop against the
  measured import, up to the device's 2500 W
- Enabling additional cycles into cheias

**Never**
- Discharge while UPS mode is on — including on every fallback and
  failure path (ADR-0011). One exception: the owner-enabled power
  limit covering the load above it (ADR-0013)
- Export to the grid, even at a favourable price
- Actuate without checking `binary_sensor.battery_opt_healthy`
- Open a second Modbus connection
- Hardcode the calendar to the current year
- Import `homeassistant` inside `core/`

---

## 12. Open Questions

1. ~~OMIE granularity~~ **RESOLVED**: OMIE publishes quarter-hourly prices
   (H1Q1 = 00:00–00:15 CET) since the SDAC 15-minute MTU go-live on
   2025-10-01. 96 periods/day, matching EDP's billing granularity. The
   backtest has true quarter-hourly data for 11 of 12 months; Sep-2025 is
   hourly-only. Production half **RESOLVED** (2026-08-05, superseded
   2026-08-06): first verified against the HACS `omie` integration
   (luuuis/hass_omie — quarter-hourly `today_hours`/`tomorrow_hours`
   attributes); the shell then moved to **HA core's `omie` integration**,
   whose `get_prices_for_date` service returns the quarter-hourly day
   series per market date (its sensors carry only the current price) —
   the source `prices_source.py` reads today.
2. **Variable losses.** Where does E-Redes publish the quarter-hourly loss profiles?
3. ~~Zero-export~~ **RESOLVED** (owner, 2026-08-05): enforced internally by
   the device via its smart meter. C-1 in the plan is a defensive check;
   the executor still validates every plan before actuating (defence in
   depth). See `docs/findings.md` §Checkpoint B decisions.
4. ~~End-of-day SoC target~~ **RESOLVED** (Task 6): not material. A 13:00
   planning boundary — the proxy for letting midday charge serve the next
   morning — adds €4.95/yr (+1.5%) and cuts cycles 417→354. Midnight
   planning with SoC chaining stands for v1; a 48 h horizon is an
   efficiency refinement, not a different answer. See `docs/findings.md`.
5. **2027 calendar.** The ERSE reform has no published dates or hours yet.
6. **Solar interaction.** Validate the model (solar as load reduction) against real data after installation.
