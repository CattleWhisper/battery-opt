"""
Constants for the battery_opt integration shell.

Domain constants only — tariff and battery physics live in `core/`
(CONTEXT.md is their single source of truth). Defaults here mirror
CONTEXT.md and the Checkpoint B decisions (docs/findings.md):
plan-wear 0.0467 is the chosen cheias-cycling cap.
"""

DOMAIN = "battery_opt"

CONF_MODE_SELECT = "mode_select"
CONF_CHARGE_POWER_NUMBER = "charge_power_number"
# The battery's own SoC sensor. Removed from the config flow by
# ADR-0008 (no SoC readback anywhere), REINSTATED by ADR-0010 for one
# narrow purpose: the midnight seed sync. It is read at most once per
# day, inside a bounded window after local midnight, and feeds ONLY
# the day's planning start SoC — never run-time control, never the
# reserve floor (still the battery's, ADR-0008). Absent or unreadable,
# every seed falls back to the modelled chain exactly as before.
CONF_SOC_SENSOR = "soc_sensor"
# ADR-0006 control entities: rs485 switch + work-mode select complete
# the required battery group; the three numbers are optional-with-
# graceful-degradation (no backstop / no setup cutoff writes). The
# cutoff numbers are MISSING on the Venus E V3 upstream register map.
CONF_RS485_SWITCH = "rs485_switch"
CONF_WORK_MODE_SELECT = "work_mode_select"
CONF_CHARGE_TO_SOC_NUMBER = "charge_to_soc_number"
CONF_CHARGE_CUTOFF_NUMBER = "charge_cutoff_number"
CONF_DISCHARGE_CUTOFF_NUMBER = "discharge_cutoff_number"
# ADR-0013: the battery's max_discharge_power number. It caps anti-feed
# so the battery covers only the load above the power limit. Optional;
# the power-limit mode exists only when every battery has one.
CONF_MAX_DISCHARGE_POWER_NUMBER = "max_discharge_power_number"
CONF_PRICE_SENSOR = "price_sensor"  # legacy: pre-core-OMIE entries carry it in data
# legacy: pre-ADR-0006 entries carry it; discharge is a mode switch now
CONF_DISCHARGE_POWER_NUMBER = "discharge_power_number"
CONF_CAPACITY_KWH = "capacity_kwh"
CONF_RESERVE_FLOOR_PCT = "reserve_floor_pct"
CONF_WEAR_COST = "wear_cost_eur_kwh"
CONF_PLAN_WEAR = "plan_wear_eur_kwh"
# Both optional, both meter entities (plan Tasks 11/13, decision 1):
# owner picks them once the meter is known. Everything degrades
# gracefully when unset — flat load, cost sensor unavailable. Kept as
# two separate keys even though this house has no solar and they will
# likely point at the same entity.
CONF_LOAD_SENSOR = "load_sensor"  # house consumption: power W or energy kWh
CONF_GRID_ENERGY_SENSOR = "grid_energy_sensor"  # grid-import energy kWh
# ADR-0007 charge-power loop inputs — both optional; the loop stays
# inactive (conservative static fallback) until both are set.
CONF_GRID_POWER_SENSOR = "grid_power_sensor"  # total grid import, W
CONF_BATTERY_POWER_SENSOR = "battery_power_sensor"  # battery power, W

# Task 12 (shipped 2026-08-13): dry-run ON (the default) keeps the
# executor on the static seasonal plan while the greedy stays
# advisory; OFF actuates the greedy with static as fallback. Flip
# only after the Checkpoint C review (docs/plan.md).
CONF_DRY_RUN = "dry_run"
DEFAULT_DRY_RUN = True

# Venus E 3.0 device charge limit (owner, 2026-08-07, ADR-0007):
# production planning C-3 uses this; the run-time margin against the
# contracted ceiling is the charge-power loop's job. The backtest
# keeps the measured 2000 W configuration (core BatteryParams default).
DEVICE_MAX_CHARGE_W = 2500.0
DEVICE_MAX_DISCHARGE_W = 2500.0

# ADR-0013: starting value of the power limit — the 4.6 kVA contract
# minus the standing 200 W margin. The owner's number is then exact.
DEFAULT_POWER_LIMIT_W = 4400.0

# ADR-0009 / Task 16: each battery is a config subentry of this type;
# the four required control entities define a complete unit. With no
# subentries, the same keys on the parent entry (pre-migration legacy)
# define a single unit; with neither, planning-only mode.
SUBENTRY_TYPE_BATTERY = "battery"
BATTERY_ENTITY_KEYS = (
    CONF_MODE_SELECT,
    CONF_CHARGE_POWER_NUMBER,
    CONF_RS485_SWITCH,
    CONF_WORK_MODE_SELECT,
)

DEFAULT_CAPACITY_KWH = 5.0
DEFAULT_RESERVE_FLOOR_PCT = 27.0
DEFAULT_WEAR_COST = 0.020
DEFAULT_PLAN_WEAR = 0.0467  # WEAR_COST_MAX; Checkpoint B cycle cap

# Measured standby drain (owner 2026-08-17: ~19 W average; a 24 h spot
# check read 91.6% -> 86.3%). Applied to published SoC trajectories
# and the day-chaining seeds only — the optimiser, the validator and
# the backtest stay flow-only (CONTEXT.md trap).
CONF_SELF_DISCHARGE_W = "self_discharge_w"
DEFAULT_SELF_DISCHARGE_W = 19.0

# Supply contract (ADR-0012): three axes plus, for fixa, its prices.
# Translated into a core `Tariff` in ONE place (tariff_config.py).
# Defaults are the pre-ADR-0012 contract — Indexada Horária,
# tri-horária, weekly cycle — which the v3 migration writes into every
# existing entry, so nothing changes until the owner picks otherwise.
CONF_TARIFF_PRICING = "tariff_pricing"  # fixa | indexada_media | indexada_horaria
CONF_TARIFF_OPTION = "tariff_option"  # simples | bi | tri
CONF_TARIFF_CYCLE = "tariff_cycle"  # semanal | diario (ignored for simples)
DEFAULT_TARIFF_PRICING = "indexada_horaria"
DEFAULT_TARIFF_OPTION = "tri"
DEFAULT_TARIFF_CYCLE = "semanal"
# Fixa only: EUR/kWh excl. VAT per price group, and the daily fixed
# term (EUR/day excl. VAT). Indexed contracts keep EDP's Indexada term.
CONF_PRICE_SIMPLES = "price_simples"
CONF_PRICE_VAZIO = "price_vazio"
CONF_PRICE_FORA_DE_VAZIO = "price_fora_de_vazio"
CONF_PRICE_CHEIAS = "price_cheias"
CONF_PRICE_PONTA = "price_ponta"
CONF_FIXED_EUR_DAY = "fixed_eur_day"
# The price fields a fixa contract needs, per option.
FIXA_PRICE_KEYS: dict[str, tuple[str, ...]] = {
    "simples": (CONF_PRICE_SIMPLES,),
    "bi": (CONF_PRICE_VAZIO, CONF_PRICE_FORA_DE_VAZIO),
    "tri": (CONF_PRICE_VAZIO, CONF_PRICE_CHEIAS, CONF_PRICE_PONTA),
}
# Indexada Média plans against an ESTIMATE of the billing window's
# average OMIE: the archived days of the trailing window plus today.
MEDIA_LOOKBACK_DAYS = 30

UPDATE_INTERVAL_MINUTES = 15

# Best-periods advisory (the get_best_periods service and the
# best-periods sensor). Windows are MAXIMAL runs (owner 2026-08-17):
# a quarter is cheap at or below min + cheap% of the day's price
# range, expensive at or above max - expensive% of it; runs shorter
# than the minimum drop, and at most COUNT periods surface per tier
# (best kept, listed in time order). Asymmetric on purpose (owner
# 2026-08-17): these steer the HUMAN toward cheap energy — the
# planners never read them — so cheap stays selective while expensive
# paints a broad top band as "avoid" (owner-tuned to 40, ba1587e).
# The service accepts overrides
# per call; the sensor always uses these.
BEST_PERIODS_CHEAP_PCT = 30.0
BEST_PERIODS_EXPENSIVE_PCT = 40.0
BEST_PERIODS_MIN_QUARTERS = 2  # 30 min
BEST_PERIODS_COUNT = 3

# The cutoff's min/max come from the trailing LOOKBACK_DAYS days of
# archived delivered prices (today included), not today alone (owner
# 2026-08-27): a single day's own spread is unstable — a naturally
# flat day (Sunday, all vazio; a mild OMIE day) would read most of
# ITSELF as "expensive" purely from its own narrow range. A fresh
# install with no archive yet falls back to the single day's own
# range unchanged (core.appliance's reference_prices_eur_kwh param).
BEST_PERIODS_LOOKBACK_DAYS = 7

# Midnight SoC sync (ADR-0010). The measured seed is only accepted
# from a reading taken inside SOC_SYNC_WINDOW_MINUTES after local
# midnight — later in the day "now" is no longer the day's START, so
# the modelled chain is the honest seed. Staleness is judged on the
# state's `last_reported` (which advances on every write, even when
# the percentage is unchanged), so a battery resting at a flat SoC
# overnight is NOT mistaken for a dead one — the frozen-reading
# failure that ADR-0008 removed the old floor guard over.
SOC_SYNC_WINDOW_MINUTES = 60
SOC_SYNC_MAX_AGE_MINUTES = 30

BASE_LOAD_W = 1040.0  # CONTEXT.md: flat 24/7 load; Task 11 adds forecasting
