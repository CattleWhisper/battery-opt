# Implementation Plan

**Preceded by:** `docs/spec.md` · **Context:** `CONTEXT.md`

---

## Overview

Four phases. Phase 0 runs **entirely outside Home Assistant** and answers the three open questions (is the dynamic optimiser worth it? is a second unit worth it? is Horária the right tariff?) before any integration code exists. Only then is the HA shell built.

This is not excessive caution: the total gain of dynamic over static was estimated at €30–80/year when this plan was written (Checkpoint B later measured it at **+€130.64/year** — gate cleared 4.4×). Had the backtest shown €15, the correct decision would have been to run the fixed schedule and stop.

---

## Architecture Decisions

See `docs/adr/`. In brief:

- **ADR-0001** — Single repository; `core/` free of HA dependencies
- **ADR-0002** — Custom integration, not pyscript or AppDaemon
- **ADR-0003** — Own greedy before EMHASS
- **ADR-0004** — Planner, not driver: never open Modbus directly
- **ADR-0005** — Tariff calendar versioned by effective date
- **ADR-0006** — Discharge via the firmware's anti-feed mode, not force-discharge
- **ADR-0007** — Charge power by closed loop on measured import; the plan carries states only
- **ADR-0008** — Reserve floor delegated to the battery; no SoC readback
- **ADR-0009** — Multi-battery fleet: batteries as config subentries, one virtual battery
- **ADR-0010** — Midnight SoC sync: a once-daily, bounded reading seeds the day's plan (amends ADR-0008)
- **ADR-0011** — UPS mode: hold the pack as backup — charge on the cheapest energy, never discharge
- **ADR-0013** — Power-limit mode: cover only the load above a limit, recharge below it

---

## Dependency Graph

```
calendar.py  --+
               +--> prices.py --> optimiser.py --> backtest/run.py   [PHASE 0]
OMIE data    --+                       |
                                       +--> coordinator.py --> sensor.py   [PHASE 1-2]
forecast.py  --------------------------+          |
                                                  +--> executor --> driver.py
```

Build bottom-up. `calendar.py` first, always — it is the most likely source of error in the system and everything depends on it.

---

## PHASE 0 — Observation (no Home Assistant)

**Goal:** produce real numbers for the three open decisions.
**Deadline:** end of the 35% promotional period (~3 months).
**Note:** the battery cannot earn anything on the current simples tariff.
This window is for validating automations and producing Checkpoint B numbers,
not for capturing savings.

### Task 1: Tariff calendar

**Description:** Pure function `period(dt) -> Literal["ponta","cheias","vazio"]` for tri-horária weekly, with season detection and a structure versioned by effective date.

**Acceptance criteria:**
- [x] Returns the correct period for any `datetime`
- [x] Detects summer/winter from the daylight-saving switches (last Sunday of March/October)
- [x] `CALENDARS = [(effective_date, table), ...]` structure allows adding 2027 without code changes

**Verification:**
- [x] `pytest tests/test_calendar.py` — the case table from `docs/tariff-reference.md`
- [x] Weekly totals: 15 h ponta in summer, 25 h in winter, computed by iterating a full week
- [x] Exact boundaries: 09:14 vs 09:15, 12:14 vs 12:15, 18:29 vs 18:30

**Dependencies:** None
**Files:** `custom_components/battery_opt/core/calendar.py`, `tests/test_calendar.py`
**Scope:** S

---

### Task 2: Price model

**Description:** `price(omie_eur_mwh, dt) -> float` implementing the EDP formula, with parameterisable constants so Horária (K₁=1.08) and Média (K₁=1.10) can be compared.

**Acceptance criteria:**
- [x] Implements `OMIE/1000 * (1+PERDAS) * K1 + K2 + TAR(period)`
- [x] `K1`, `K2`, `PERDAS` injectable, defaulting to Horária
- [x] Separate `total_daily_cost()` adding K₃ + TAR potência + VAT, for reporting

**Verification:**
- [x] Reconstruct the energy price for a known month and compare against the invoice (1% tolerance)
- [x] `pytest tests/test_prices.py`

**Dependencies:** Task 1
**Files:** `core/prices.py`, `tests/test_prices.py`
**Scope:** S

---

### Task 3: Historical OMIE ingestion

**Description:** Load the quarter-hourly OMIE series (or hourly, if that is what exists) into a tabular form usable by the backtest. Resolves Open Question #1.

**Acceptance criteria:**
- [x] Loads 12 months into a timestamp-indexed structure
- [x] Documents the real granularity available (hourly through Sep-2025, quarter-hourly from Oct-2025)
- [x] Validates against the known monthly period averages (see `docs/tariff-reference.md`)

**Verification:**
- [x] Per-period averages computed from raw data match the known MA30 series (pinned deviations in `tests/test_omie_validation.py`)

**Dependencies:** Task 1
**Files:** `backtest/load_omie.py`, `backtest/data/`
**Scope:** S

---

### Checkpoint A

- [x] `pytest` green
- [x] Calendar validated against the real invoice: 8.7% of consumption in ponta for the June period
- [x] **Human review before proceeding** — done; findings and doc edits (1–9) recorded in `docs/findings.md`

---

### Task 4: Greedy optimiser

**Description:** `solve(prices, load, solar, params) -> Plan`. Implements the algorithm in spec §7, honouring C-1..C-8.

**Acceptance criteria:**
- [x] Returns a 96-interval plan respecting C-1..C-7
- [x] `WEAR_COST` parameterisable; at zero it cycles more
- [x] `CAP_USABLE` parameterisable — this is how the second unit gets tested
- [x] Also returns the forecast saving, for comparison

**Verification:**
- [x] Property test: 1000 random days, no constraint violations
- [x] Property test: saving ≥ the fixed schedule's saving, always
- [x] Degenerate case: flat prices → no cycling

**Dependencies:** Tasks 1, 2
**Files:** `core/optimiser.py`, `tests/test_optimiser.py`
**Scope:** M

---

### Task 5: Static baseline

**Description:** `static_plan(day, params) -> Plan` — the fixed seasonal schedule. Charge in vazio Nov–Apr, midday May–Oct; discharge in ponta. Serves as both the comparison reference and the production fallback.

**Acceptance criteria:**
- [x] Produces a valid plan without consulting prices
- [x] Respects C-1..C-7
- [x] Switches the charging window by calendar month (Nov–Apr overnight vazio, May–Oct midday — this task's own wording above). Note the month rule diverges from the tariff *season* for a few days around each switch (late Oct, all of Apr) — deliberate and worth well under €1/yr; see the `static_schedule.py` docstring

**Verification:**
- [x] Annual backtest (Task 6) yields **€196.10/yr incl. VAT** — supersedes the MA30-derived ~€267 estimate, which assumed full ponta coverage (winter weekdays demand 5.2 kWh vs 3.46 deliverable) and did not net wear. See `docs/findings.md`.

**Dependencies:** Tasks 1, 4
**Files:** `core/static_schedule.py`, `tests/test_static.py`
**Scope:** S

---

### Task 6: Backtest harness

**Description:** `backtest/run.py` — runs a strategy over N months of data and produces a comparative report.

**Acceptance criteria:**
- [x] Accepts strategy, capacity and tariff parameters as arguments
- [x] Produces: annual cost, saving vs. no-cycling, saving vs. static, cycles/year, throughput
- [x] Writes results to CSV for inspection

**Verification:**
- [x] `python backtest/run.py --strategy static` yields €196.10/yr incl. VAT (measured; supersedes the ~€267 MA30 estimate — see `docs/findings.md`)
- [x] Runs 12 months in <10 s (measured ~0.3–1.3 s per strategy)
- [x] Handles negative OMIE prices without special-casing — no `abs()`, no `max(0, price)` (`docs/findings.md` §Negative OMIE prices)

**Dependencies:** Tasks 3, 4, 5
**Files:** `backtest/run.py`, `backtest/report.py`
**Scope:** M

---

### Checkpoint B — the four answers

**Answered 2026-08-05** — numbers and the owner's decisions are in `docs/findings.md` (§Checkpoint B decisions): Phase 1 GO; cheias cycling capped via planning-wear margin; reference figures updated to measured; second unit not purchased.

Run the backtest in the following configurations and record results in `docs/findings.md`:

| Question | Command | Decision criterion |
|---|---|---|
| Is dynamic worth it? | `--strategy greedy` vs `--strategy static` | Gain ≥ €30/year → proceed to Phase 1 |
| Is a second unit worth it? | `--cap 5` vs `--cap 10` | Gain ≥ €100/year → reconsider the purchase |
| Horária or Média? | `--k1 1.08 --hourly` vs `--k1 1.10 --monthly` | Confirms the tariff choice |
| Switch tariff now? | `--tariff horaria-tri` vs `--tariff simples-15` | Gain ≥ €100/yr → switch when the 35% expires |

**Scope Checkpoint B to the 11 quarter-hourly months (Oct 2025 onward).**
Sep-2025 is hourly-only, and intra-period selection is precisely what the
dynamic optimiser is being measured on — including it dilutes the result.
Report Sep-2025 separately as a data point on what resolution is worth.

**If dynamic yields <€30/year: stop here.** Run the static schedule manually or with a trivial YAML automation. Phase 1 onward stops being justified.

---

## PHASE 1 — HA shell, static execution

**Goal:** actuate the battery safely, with the simplest possible plan.

### Task 7: Driver

**Description:** Thin layer over the `marstek_venus_modbus` integration. Interface: `set_mode()`, `set_charge_power()`, `set_discharge_power()`, `read_soc()` — the device has separate charge/discharge power registers (42020/42021), verified from the integration source. **Never direct Modbus** (ADR-0004). *(Interface since reshaped twice: ADR-0006 made discharge a mode switch — `set_discharge_power` gone; ADR-0008 removed `read_soc` — the integration reads no SoC.)*

**Acceptance criteria:**
- [x] Abstract interface + real implementation + fake implementation for tests
- [x] All writes via `hass.services.async_call`
- [x] 3 consecutive failures → raises a handleable exception (`DriverUnavailableError`)

**Verification:**
- [x] Fake-driver tests verify the call sequence
- [x] Manual test: force 500 W charge and confirm on the device (owner, 2026-08-11 — done as part of the Phase 1/2 bench work; charge windows have since run daily under the ADR-0007 loop). Mode labels (`charge`/`discharge`/`standby`) had been verified against the integration source while the battery was in transit; entities ship disabled by default and must be enabled in HA first

**Dependencies:** None (parallelisable with Phase 0)
**Files:** `custom_components/battery_opt/driver.py`, `tests/test_driver.py`
**Scope:** S

---

### Task 8: Integration skeleton

**Description:** `manifest.json`, `config_flow.py`, `__init__.py`, `coordinator.py`. The config flow collects: battery entities, price entity, capacity, reserve floor, `WEAR_COST`.

**Acceptance criteria:**
- [x] Installable via HACS from the repository (hacs.json/manifest/README; blueprint template removed)
- [x] Config flow works; options editable afterwards (battery entities optional as a group — planning-only mode until the battery arrives)
- [x] `DataUpdateCoordinator` performs no blocking work on the event loop

**Verification:**
- [x] `pytest` with `pytest-homeassistant-custom-component` (0.13.340, HA 2026.6.4)
- [x] Clean install on a test HA instance (`scripts/develop`, 2026-08-05: zero battery_opt errors at boot)

**Dependencies:** Task 7
**Files:** `manifest.json`, `config_flow.py`, `__init__.py`, `coordinator.py`, `strings.json`
**Scope:** M

---

### Task 9: Executor + sensors

**Description:** 15-minute trigger applying the current interval's setpoint. Plan, savings and health sensors.

**Acceptance criteria:**
- [x] Applies the plan interval by interval (setpoints floored DOWN to the 50 W device step — up would export on C-1 or breach the C-3 margin)
- [x] `binary_sensor.battery_opt_healthy` reflects real state
- [x] Never actuates when `healthy` is false
- [x] Validates the plan against C-1..C-7 before each actuation

**Verification:**
- [x] 48 h in production on the static plan: zero export, SoC within bounds (observed on the Marstek's own SoC sensor — ADR-0008: this integration reads none) — covered by Task 14's 48 h bench soak (owner, 2026-08-11)
- [ ] Power off the battery → `healthy` goes off at the next state transition (ADR-0008: no per-tick SoC read, so detection rides the 3-strike driver policy on transition writes, typically within a few hours) — unblocked; the last open bench drill (validation checklist Phase 2)

**Dependencies:** Task 8
**Files:** `sensor.py`, `binary_sensor.py`, `executor.py`
**Scope:** M

---

### Delivered ahead of plan: planning-only mode (2026-08-05)

The battery had not arrived, so the shell runs without it: leave the four
Marstek entities empty in the config flow and the integration computes the
day's advisory plan from the OMIE price sensor — capped greedy (plan-wear
0.0467 per the Checkpoint B decision, savings booked at the true wear),
virtual battery from the reserve floor, nothing actuates. Sensors
`battery_opt_plan`, `battery_opt_forecast_savings` and
`battery_opt_vs_static` are live from real prices. This pulls forward the
safe parts of Task 10 (basic price reading) and Task 12 (dry-run +
`vs_static` sensor); their remaining criteria stand. It also settled the
production half of open question #1, initially from the `hass_omie`
source: quarter-hourly (`docs/spec.md` §12 — the source itself was
superseded the next day by HA core's `omie` service).

Added alongside (2026-08-05): `sensor.battery_opt_current_price` — the
delivered price for the current quarter-hour per the EDP Indexada
formula, declared like core OMIE's price sensor (€/kWh, state_class
measurement) so it plugs into the Energy dashboard as the grid price
entity; the full day vector and TAR period ride in the attributes.

---

### Checkpoint C

**Tracking:** the full owner-side path from bench to this checkpoint
is `docs/validation-checklist.md` (working document, tick as you go).

**The battery arrived and was bench-tested (2026-08-07).** The bench
tests produced an architecture change (ADR-0006: discharge via the
firmware's anti-feed mode, not force-discharge), so the executor was
reworked to the three-state machine in spec §8 before any soak —
soaking the old force-discharge path would have validated behaviour we
already knew was wrong.

**Status 2026-08-11:** the full spec §8 on-device checklist is done
(results register in `docs/findings.md`; headline: **no firmware
watchdog** — the 42011 charge-to-SoC backstop is the load-bearing
charge stop, so `charge_to_soc` is effectively required in active
mode), and the Task 15 drills plus the 48 h bench soak passed
(validation checklist Phases 1–2).

**Status 2026-08-31:** the 2-week static soak (Phase 3) is complete
and reviewed — checked off below, mirroring `docs/validation-checklist.md`.
**Open discrepancy, not resolved here:** that checklist's Phase 2 still
shows the Task 9 power-off drill unchecked, even though this section's
own prose (above, as of 2026-08-11) named it a prerequisite for the
soak. Either the drill ran and the checklist wasn't updated, or the
soak proceeded without it — worth the owner confirming which, and
ticking or striking the Phase 2 box accordingly.

**Pre-soak fix (2026-08-07): virtual day-chaining.** Found while
investigating a plan-sensor question: a floor-seeded summer static day
can never discharge (ponta 09:15–12:15 precedes the 13:00–17:00 charge
window), so the executor would have delivered 0% summer ponta coverage
— failing this checkpoint's own criterion — while the backtest, which
chains SoC across days, showed the schedule working. The executor and
the static fallback now seed each day from the previous weekday's
PLANNED end SoC (`core.static_schedule.chained_start_soc`; spec §8,
CONTEXT.md trap). No SoC readback — ADR-0008 stands; winter behaviour
is unchanged (winter weekdays end drained, so the chained seed is the
floor there).

- [x] 2 weeks in production on the static plan
- [x] Zero export recorded
- [x] SoC never below 27% (observed on the Marstek's own SoC sensor — ADR-0008)
- [x] Ponta coverage ≥95% in summer / at the ~67% one-unit deliverable ceiling in winter (SC-6 as revised — the Checkpoint B finding: winter weekdays demand 5.2 kWh vs 3.46 deliverable)
- [x] **Human review before enabling dynamic** — reviewed 2026-08-31 (`docs/validation-checklist.md` Phase 3); dynamic actuation is now a config toggle (flip **Dry-run** off), not a code change

---

## PHASE 2 — Dynamic

### Task 10: Production price ingestion

**Description:** Read the `omie` integration entity, build the 96-price vector, with retry and fallback.

*Partially delivered early (planning-only mode, 2026-08-05): `prices_source.py` reads the entity and builds the delivered-price vector, verified against the `hass_omie` attribute shape. The 13:45 trigger/retry schedule, the `healthy=off`+static fallback and price archiving remain. (Superseded 2026-08-06: the price source moved to HA core's `omie` integration — `prices_source.py` now consumes its `get_prices_for_date` service; see spec §12 #1.)*

**Delivered 2026-08-06, planning-only** (overnight session, Task A): the
remaining three criteria landed together. `__init__.py` registers four
`async_track_time_change` triggers (13:45, 14:15, 15:00, 16:00 Lisbon
local) that each force `coordinator.async_request_refresh()` — simpler
than conditional retry-only-on-failure logic, and harmless when a
fetch already succeeded (`test_coordinator.py`). When no trustworthy
price vector exists (missing OMIE, or defensively an invalid dynamic
plan), the coordinator now publishes the static seasonal schedule
instead and marks it via a `fallback: "static"` attribute on
`sensor.battery_opt_plan` (`coordinator.py::_static_fallback`,
`sensor.py`). Prices archive to
`hass.config.path("battery_opt/prices")/YYYY-MM-DD.json` on every
successful full-day build via the new `archive.py`, keyed so a later
un-padded write naturally overwrites a padded one at the same path.
`prices_source.py` gained `DaySeries`/`day_series_from_service` to
carry the raw OMIE EUR/MWh points the archive needs, alongside the
delivered vector; `day_price_vector_from_service` is now a thin
wrapper over it and is unchanged for existing callers.

**Acceptance criteria:**
- [x] Trigger at 13:45; retry at 14:15, 15:00, 16:00
- [x] No prices after the final retry → `healthy=off` + static plan
- [x] Prices archived to `/config/battery_opt/prices/`

**Verification:**
- [x] Simulate source failure and confirm the fallback

**Dependencies:** Tasks 2, 9
**Files:** `coordinator.py`, `core/prices.py`, `archive.py` (new), `prices_source.py`, `__init__.py`, `sensor.py`
**Scope:** S

---

### Task 11: Load forecast

**Description:** Median of the last 4 same-weekday occurrences, per interval. Fallback: flat 1.04 kW.

**Delivered 2026-08-06, planning-only** (overnight session, Task B):
`core/forecast.py::forecast_load` is the pure per-slot median-of-4
function (HA-free, exhaustively unit-tested in `tests/test_forecast.py`
— fewer-than-4-days flat fallback, per-slot fallback on a missing
sample, most-recent-4-only, solar subtraction and its floor at zero).
`load_history.py` is the HA-side adapter that feeds it from recorder
long-term statistics.

**Deliberate resolution deviation from this task's wording:** recorder
long-term statistics are HOURLY, not quarter-hourly — short-term
5-minute stats only survive ~10 days, too short for a 4-same-weekday
(4-week) lookback. `load_history.py` expands each hour into its 4
identical quarters. True quarter resolution arrives later from our
own load archive (`archive.py`'s new `battery_opt/load/` path,
accumulated at day close) once enough days have accumulated —
tracked, not solved, by this delivery. **Solved 2026-08-27** (below):
`archive.async_recent_load_days` reads the accumulated archive back
and `core.forecast.merge_day_samples` prefers it over the hour-
expanded adapter per date, closing this gap.

The coordinator uses the forecast as the advisory plan's load input
whenever `CONF_LOAD_SENSOR` is configured (flat `BASE_LOAD_W`
otherwise); the meter selector is optional and existing entries reload
unchanged without it. Day close at 00:05 archives yesterday's observed
load and computes `sensor.battery_opt_load_mae` (W, unknown until a
meter exists and one day has closed), persisted across restarts via
`homeassistant.helpers.storage.Store`.

**Acceptance criteria:**
- [x] Uses `recorder` history
- [x] With <4 weeks of data, uses the constant
- [x] Subtracts the solar forecast before returning

**Verification:**
- [x] Mean absolute error vs. actual exposed as a sensor, for monitoring (`sensor.battery_opt_load_mae`)
- [ ] Real-world accuracy check — needs several weeks of accumulated same-weekday history in production; nothing to measure yet the night this landed. Watch `load_mae_w` trend down after the 2026-08-27 hardening below (`docs/findings.md` has no measured figure yet either way)

*Note 2026-08-08: the battery bench tests briefly distorted the
original meter-based load readings; the owner resolved it at the
source by creating dedicated house-load sensors with the correct
measurement, so no in-code exclusion is needed — point
`CONF_LOAD_SENSOR` at the corrected sensor. This also settles the
production question of battery flows polluting the load forecast.*

**Forecast-accuracy hardening (owner 2026-08-27):** found while
investigating a reported forecast-vs-real SoC divergence (the battery
discharging slower than planned one morning, because real load ran
below forecast). Root cause: `core/forecast.py`'s per-slot rule
required ALL 4 same-weekday values present or the slot silently
flattened to `BASE_LOAD_W` — a single recorder gap in one of only 4
tracked days (`LOOKBACK_DAYS` was exactly 4 occurrences, zero margin)
quietly made the forecast part-synthetic. Three changes, in order:
1. `MIN_SLOT_SAMPLES` (2, was implicitly 4): a slot medians over
   whichever values are present, only falling back below that.
2. `LOOKBACK_DAYS` 28 → 56: margin against a fully-gapped historical
   day dropping the same-weekday count below 4.
3. The load archive is finally read back (`async_recent_load_days`,
   `merge_day_samples`) — see the resolution-deviation note above —
   and `apply_intraday_correction` scales the REST of today's forecast
   by observed-so-far ÷ forecast-so-far (≥1 h elapsed, clamped
   0.3–3.0×), using the load meter only — ADR-0008 (no SoC read)
   untouched. Full rationale, ranked causes and the sequencing
   decision (land before the still-unstarted 2-week static soak, not
   during it) are in the session's diagnosis; SoC re-seeding was
   considered and deliberately deferred past Checkpoint C.

**Dependencies:** Task 10
**Files:** `core/forecast.py`, `load_history.py`, `coordinator.py`, `sensor.py`, `config_flow.py`, `strings.json`, `translations/en.json`, `archive.py`, `__init__.py`
**Scope:** M

---

### Task 12: Enable the optimiser

**Description:** Replace the static plan with the greedy, keeping static as fallback.

*Partially delivered early (planning-only mode, 2026-08-05): the advisory capped-greedy plan and `sensor.battery_opt_vs_static` already run as a permanent dry-run. What remains is exactly the actuation swap — executor running the greedy with static fallback — gated on Checkpoint C.*

**Acceptance criteria:**
- [x] `sensor.battery_opt_vs_static` publishes the daily forecast gain (delivered with planning-only mode, 2026-08-05)
- [x] If the greedy fails or produces an invalid plan, fall back to static (2026-08-13: coordinator fail-closed — `executor_plan` is only published after validation — plus executor-side demotion as belt-and-braces)
- [x] `dry_run` mode that computes and publishes but does not actuate (2026-08-13: config option, **default ON**)

*Code delivered 2026-08-13, shipped disabled: the coordinator publishes
its validated greedy as `DynamicDayPlan` (plan + params + the
load/solar vectors it was built with, so the executor's per-tick
re-validation uses the same inputs); with `dry_run` off the executor
adopts it, falling back to the chained static whenever no trustworthy
greedy exists for today — a fallback day upgrades on the first tick
after the greedy appears (the 00:00 tick precedes the 00:00:30
refresh). The plan sensor's `executor_plan_source` attribute reports
`static` / `greedy` / `static-fallback`. Flipping the toggle is gated
on Checkpoint C.*

*Follow-up (owner, 2026-08-13, `docs/findings.md` §Charge-window
arming): both planners keep the CHARGE state armed through every
still-profitable window quarter (the modelled charge energy is a
floor, not a guarantee — real load runs above forecast and the
ADR-0007 loop throttles), delegating the stop to the loop + firmware
percent-target; and the day seed follows the actuated regime — the
static chain under dry-run, the reserve floor under dynamic (a greedy
day ends at the floor by construction, so it plans the night charge
before the morning ponta instead of assuming a full battery).*

**Verification:**
- [ ] 1 week in `dry_run`, comparing the planned schedule against what would have been optimal
- [ ] 3 months in production: realised saving > static

**Dependencies:** Tasks 6, 11
**Files:** `coordinator.py`, `core/optimiser.py`
**Scope:** S

---

### Task 13: Reporting and reconciliation

**Description:** Ex-post realised saving, and monthly comparison against the invoice.

**Acceptance criteria:**
- [x] `sensor.battery_opt_realised_savings` computed from ~~actual SoC~~
      **measured battery power** and prices — the SoC wording predates
      ADR-0008 (no SoC is read); flows integrate from
      `CONF_BATTERY_POWER_SENSOR` (the charge loop's entity, same sign
      convention), each slice valued at the delivered price of its
      instant, wear booked per discharged kWh at TRUE wear
- [x] Monthly report with deviation — a persistent notification on the
      month change: realised (measured) vs forecast savings and their
      deviation. The **invoice** side stays manual by nature (the
      invoice amount can never be an input): the report points at the
      cost sensor's monthly statistic as the figure to reconcile
- [x] Deviation >10% flagged loudly in the monthly notification

**Verification:**
- [ ] First invoice month reconciled manually

*Delivered 2026-08-08 (except the battery-arrival gating that Task 12
also waits on — the sensor is live as soon as a battery power sensor
is configured, active mode or not): `core/reporting.py` (pure
`RealisedDay` power-integration + `MonthLedger`
forecast-vs-realised), `realised.py` (tracker mirroring cost.py's
pattern: state-change integration with a 15-min stale-gap guard,
midnight day-fold, month-change report notification, Store
persistence, coordinator listener recording each day's forecast),
`RealisedSavingsSensor` (EUR, TOTAL, last_reset local midnight;
month-to-date totals and deviation in attributes).*

**Dependencies:** Task 12
**Files:** `core/reporting.py`, `realised.py`, `sensor.py`
**Scope:** M

---

### Task 14: Control state machine (ADR-0006)

**Description:** Rework driver + executor to the three-state machine from
the 2026-08 bench tests (spec §8): CHARGE via external force-charge with
quarter-hourly setpoints, HOLD via force-mode standby, DISCHARGE by
releasing external control and asserting the firmware's anti-feed mode.
Replaces the original force-discharge actuation, which exports whenever
house load drops below the setpoint.

**Acceptance criteria:**
- [x] Driver exposes states (CHARGE/HOLD/DISCHARGE), not raw force modes;
      discharge is a mode switch, never a power setpoint
- [x] Transition sequences exactly as spec §8, including re-asserting
      anti-feed on every entry into DISCHARGE
- [x] `charge_to_soc` backstop written per charge window (gated on
      checklist item 3 — the gate is the optional config field: leave
      it empty until the on-device test passes)
- [x] Firmware SOC cutoffs (44000=100 %, 44001=27 %) written once at
      setup with compare-before-write; skipped with a log line when the
      entities are unset — which is the expected state on the V3, where
      the upstream register map lists both numbers as MISSING
- [x] ~~SoC floor guard during DISCHARGE (floor → HOLD, hysteresis
      +0.15 kWh) — the PRIMARY floor protection on the V3~~ —
      **removed 2026-08-07 (ADR-0008):** the guard read the SoC through
      the coordinator, which freezes its last value when the sensor
      dies — blind exactly when needed. The floor is now fully the
      battery's to manage; C-4 remains a plan-validation property
- [x] Every transition unit-tested against the fake driver

*Code delivered 2026-08-07: driver/executor/config-flow rework, 210
tests. Amended same day by ADR-0008: the battery entity group is FOUR
entities (force_mode, set_charge_power, rs485_control_mode switch,
user_work_mode select) — the SoC sensor left the config; existing
entries fall back to planning-only until the group is complete in
Options. The plan/healthy sensors say "hold" where they used to say
"idle".*

**Verification:**
- [x] Full on-device checklist from spec §8 executed and results recorded
      in `docs/findings.md` (incl. the watchdog kill-test, item 1) —
      completed 2026-08-11. Headline finding: **no watchdog** on this
      firmware, so the 42011 charge-to-SoC backstop is the load-bearing
      stop for a dead integration mid-charge
- [x] 48 h bench soak across all three states with zero export on the
      meter (owner, 2026-08-11)

**Dependencies:** Task 9, ADR-0006; blocks Checkpoint C
**Files:** `driver.py`, `executor.py`, `coordinator.py`
**Scope:** M

---

### Task 15: Charge-power control loop (ADR-0007)

**Description:** The plan carries states only (charge/hold/discharge —
no power). Charging becomes "as much as possible": a control loop
faster than the 15-minute executor continuously sets `set_charge_power`
to the highest value that keeps measured total grid import under the
contracted ceiling — `clamp(P_USABLE − (import − battery_power), 0,
2500)`, floored to 50 W. Discharge already works this way (firmware
anti-feed, ADR-0006); this makes charging symmetric and supersedes the
static 2000 W ceiling (spec §11's ask-first item, asked and decided by
the owner 2026-08-07).

**Acceptance criteria:**
- [x] Executor's CHARGE entry passes no plan-derived power; the loop
      owns the setpoint from state entry to exit, and stops writing
      the moment the state leaves CHARGE
- [x] Control law per spec §8: 200 W margin preserved (P_USABLE 4400),
      clamp to the device's 2500 W, floor to 50 W steps
- [x] Rate-limited (≥ ~5 s between writes) with a ~100 W deadband —
      no register chatter on meter noise
- [x] Two new optional config entities: grid-import power sensor (W)
      and battery power sensor; loop inactive until both are set
- [x] Fail safe: sensor unavailable mid-CHARGE → conservative static
      2000 W fallback, flagged in the plan sensor's attributes
      (`charge_loop_fallback`); recovers automatically
- [x] Planner C-3 capacity becomes `min(2500, P_USABLE −
      forecast_load)` — production `battery_params` passes the device
      limit; the backtest keeps the measured 2000 W configuration so
      the Checkpoint B reference figures stay reproducible
- [x] HA-free loop logic (`charge_loop.py`), unit-tested: clamps,
      deadband, rate limit, fallback, import spikes mid-window

*Code delivered 2026-08-07: `charge_loop.py` + wiring, 225 tests. The
loop write path shares the driver's three-strike counter but swallows
its own exceptions — the executor tick owns the health latch.*

*Added alongside (owner request, 2026-08-07): manual-override switches
`switch.battery_opt_executor_actuation` and
`switch.battery_opt_charge_loop_actuation` — off gates only the final
driver writes; every loop keeps computing. The executor forgets its
commanded state while off, so re-enabling replays the full transition
sequence (the battery may have been manually driven anywhere in the
meantime). Defaults on, restored across restarts.*

**Verification:**
- [x] Bench: charge window with a deliberately induced load spike
      (kettle/AC) — total import never exceeds 4400 W on the meter,
      setpoint recovers after the spike (owner, 2026-08-11)
- [x] Bench: sensor made unavailable mid-charge → 2000 W fallback
      observed, no unhealthy flap (owner, 2026-08-11)

**Dependencies:** Task 14 (state machine), ADR-0007
**Files:** `executor.py`, `driver.py`, new `charge_loop.py`,
`config_flow.py`, `coordinator.py`
**Scope:** M

---

### Task 16: Multi-battery fleet (ADR-0009)

**Description:** Implement the ADR-0009 fleet architecture ahead of a
second-unit purchase (owner 2026-08-18): one config **subentry** per
battery carrying its entity pickers, power sensor, usable capacity and
standby self-discharge; a fleet driver that broadcasts states and is
healthy only when EVERY unit is; one virtual battery for planning
(per-unit values summed); and the charge-power loop as allocator over
the shared contracted ceiling with **capacity-proportional shares**
(`unit_setpoint = total × cap_unit / Σ caps`, capped at each unit's
device max, excess redistributed). Hard requirement: **N=1 behaves
identically** — the entire pre-existing suite passes, and a migrated
single-battery entry actuates exactly as before.

**Acceptance criteria:**
- [ ] Config subentry type `battery` (add + reconfigure flows):
      per-unit entity pickers, battery power sensor, capacity (kWh),
      self-discharge (W)
- [ ] Entry migration v1→v2: the flat battery group plus
      capacity/self-discharge move into subentry #1; planning-only
      entries stay untouched (parent values, then defaults, remain the
      no-subentry fallback)
- [ ] Fleet driver: `set_state` broadcast to every unit (each keeps
      its own three-strike counter and state cache); ANY unit
      unavailable → fleet unavailable → executor health latch;
      SoC cutoffs written per unit at setup
- [ ] Aggregate `BatteryParams`: Σ capacities, Σ self-discharges,
      floor = floor_pct × Σ capacities, N × device power limits
      (planning C-3 still clamps to the house ceiling)
- [ ] Charge loop: `other_load = import − Σ(unit battery powers)`;
      total target `min(N × 2500, P_USABLE − other_load)`; pure,
      unit-tested capacity-proportional allocator with per-unit cap,
      redistribution and 50 W steps
- [ ] Realised savings integrates the SUM of the unit power sensors
- [ ] N=1 parity: full pre-existing test suite green, unchanged
- [ ] N=2 covered by tests (no hardware): params summing, allocation,
      migration + subentry flows, loop with two power sensors

**Deferred within the task:** per-subentry device pages with per-unit
healthy/status entities; heterogeneous device models (different
maxes/efficiencies).

**Verification:** the ADR-0009 bench gates stand — NO N≥2 actuation
until a real second unit passes the spec §8 on-device checklist re-run
(simultaneous anti-feed interplay, no-watchdog re-check per firmware).
Checkpoint C note: this lands pre-soak by owner decision; the soak
baseline is the shipped code at soak start.

**Dependencies:** ADR-0009, Task 15
**Files:** `config_flow.py`, `__init__.py`, `driver.py`,
`charge_loop.py`, `coordinator.py`, `realised.py`, `sensor.py`,
`const.py`, `strings.json`
**Scope:** L

---

### Checkpoint D

- [ ] 3 months in production
- [ ] Realised saving > static, confirmed by invoice
- [ ] No invariant violations recorded

---

## PHASE 3 — Extensions (only if justified)

| Task | Condition to proceed |
|---|---|
| Integrate solar forecast into the model | Panel installed |
| Evaluate EMHASS / LP | Backtest shows >€10/year of headroom vs. optimal |
| ERSE 2027 calendar | ERSE publishes the new hours |
| ~~Second unit~~ | Design fixed as ADR-0009; **fleet support in implementation (Task 16, owner 2026-08-18)** — the purchase itself stays deferred (Checkpoint B: +€111/yr, ~12.7-year payback; revisit after the ERSE 2027 reform) |
| Publish `pt-erse-tariff` as a package | Third-party interest |
| ~~Actual-cost sensor from the meter~~ | **Delivered 2026-08-06** (owner picked the grid-import energy sensor via decision 1's config addition) |

**Actual-cost sensor (requested 2026-08-05, delivered 2026-08-06,
overnight session Task C):** `sensor.battery_opt_cost_today` (EUR,
`state_class` TOTAL, `last_reset` = local midnight — not
`total_increasing`, since a meter reset can otherwise appear to
decrease the value that state class promises never decreases) fed by
the household meter's grid-import energy sensor
(`CONF_GRID_ENERGY_SENSOR`, added to the config/options flow alongside
`CONF_LOAD_SENSOR` in Task B): each state-change delta × the delivered
price at that instant (a negative delta from a meter reset counts as
0), **plus the per-day fixed terms** (K3 €0.1171/day + TAR potência
€0.2291/day) — which a €/kWh price sensor can never carry — added once
per day. Implementation: `cost.py` (`CostToday` pure accumulator,
`CostTracker` HA-side state-change wiring with its own
`homeassistant.helpers.storage.Store` so the day's accumulation
survives restarts) plus `CostTodaySensor` in `sensor.py`. VAT is
deliberately left out: the reduced rate on the first 200 kWh/30 days
makes it a billing-window computation, not a per-quarter one — still
parked for Task 13's invoice reconciliation, which needs that logic
anyway. Unavailable without a configured meter.

---

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| **Wrong calendar** | **High** — discharges into cheias for months without any signal | Mandatory test table; validation against the real invoice at Checkpoint A |
| OMIE only hourly, not quarter-hourly | Medium — loses resolution | Task 3 resolves it early; quantify before investing in Phase 2 |
| Variable losses not modelled | Low — a few € of bias | Record deviation against the invoice; correct if material |
| Dynamic gain < €30/year | Medium — project not justified | **This is exactly what Checkpoint B exists for** |
| ERSE 2027 reform changes the economics | Medium | Versioned calendar (ADR-0005); expected to be favourable |
| Modbus conflict with another integration | High — loses control | ADR-0004; never open our own connection |
| Solar cannibalises the battery | Low — already modelled | Reconcile after installation |

---

## Parallelisation

- **Parallelisable:** Task 7 (driver) alongside all of Phase 0 — no dependency between them
- **Strictly sequential:** Task 1 → 2 → 4 → 6; Task 8 → 9
- **Needs coordination:** Tasks 11 and 12 share the load-vector contract — define the signature first

---

## Open Questions

See `docs/spec.md` §12. The ones that block work:

- **#1 (OMIE granularity)** blocks Task 3 → resolve first
- **#3 (zero-export internal or external)** blocks Task 7 → confirm on the device
