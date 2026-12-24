"""
EDP Indexada price model (docs/tariff-reference.md §2).

    price = OMIE/1000 * (1 + PERDAS) * K1 + K2 + TAR_energia(period)

K1/K2/PERDAS are injectable so Horária (K1=1.08) and Média (K1=1.10)
can be compared; defaults are Horária. K3, TAR potência and VAT are
uniform constants that cannot change the optimum — they enter
`total_daily_cost` (reporting) only, never the optimisation (spec §4).

Every constant here comes from CONTEXT.md / docs/tariff-reference.md.
Do not invent or "correct" values: they are verifiable against the
ERSE 2026 and 2027 tariff orders and the EDP standardised offer sheets.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Literal

from .calendar import CALENDARS, Calendars, Period, period

if TYPE_CHECKING:
    from datetime import datetime

# --- EDP Eletricidade Indexada DD+FE, effective 01/01/2026 ---
K1_HORARIA = 1.08
K1_MEDIA = 1.10
K2 = 0.0185  # EUR/kWh
K3 = 0.1171  # EUR/day — fixed term, reporting only
PERDAS = 0.164  # flat in v1; Horária actually varies per quarter-hour

# --- TAR energia, ERSE 2026, BTN <=20.7 kVA, tri-horária (EUR/kWh) ---
TAR_ENERGIA_2026: dict[Period, float] = {
    "ponta": 0.2452,
    "cheias": 0.0412,
    "vazio": 0.0158,
}
TAR_POTENCIA_2026 = 0.2291  # EUR/day @ 4.6 kVA — constant, reporting only
VAT = 1.23  # uniform multiplier — reporting only

# --- TAR, Diretiva ERSE 7/2026, BTN <=20.7 kVA, from 2027-01-01 ---
TAR_ENERGIA_2027: dict[Period, float] = {
    "ponta": 0.1658,
    "cheias": 0.0333,
    "vazio": 0.0150,
}
TAR_POTENCIA_2027 = 0.2157  # EUR/day @ 4.6 kVA
TAR_SIMPLES_2027 = 0.0457
TAR_BI_FORA_DE_VAZIO_2027 = 0.0609
TAR_BI_VAZIO_2027 = 0.0150

TarTable = dict[Period, float]
TarTables = tuple[tuple[date, TarTable], ...]

# The tariff option (docs/tariff-reference.md §1). The calendars emit
# tri-horária period names, so every option's table is keyed by those:
# bi-horária prices ponta and cheias alike ("fora de vazio"), simples
# prices all three alike.
Option = Literal["simples", "bi", "tri"]


def flat_table(rate: float) -> TarTable:
    """Simples: one value for every period."""
    return {"ponta": rate, "cheias": rate, "vazio": rate}


def bi_table(vazio: float, fora_de_vazio: float) -> TarTable:
    """Bi-horária: ponta and cheias are both fora de vazio."""
    return {"ponta": fora_de_vazio, "cheias": fora_de_vazio, "vazio": vazio}


def tri_table(vazio: float, cheias: float, ponta: float) -> TarTable:
    """Tri-horária: one value per period."""
    return {"ponta": ponta, "cheias": cheias, "vazio": vazio}


# --- TAR energia, ERSE 2026, BTN <=20.7 kVA, simples / bi-horária ---
TAR_SIMPLES_2026 = 0.0607
TAR_BI_FORA_DE_VAZIO_2026 = 0.0835
TAR_BI_VAZIO_2026 = 0.0158

# TAR values are versioned by effective date on an axis INDEPENDENT of
# the hour-span calendar (see ADR-0005 consequences): ERSE revises the
# values annually (+3.5% BTN 2025->2026) on a different cadence from
# period-hour reforms. Adding a row here must never touch
# calendar.CALENDARS, and vice versa.
TAR_TABLES: TarTables = (
    (date(2026, 1, 1), TAR_ENERGIA_2026),
    (date(2027, 1, 1), TAR_ENERGIA_2027),
)

# Same versioning, one series per option. "tri" IS `TAR_TABLES`.
TAR_TABLES_BY_OPTION: dict[Option, TarTables] = {
    "simples": (
        (date(2026, 1, 1), flat_table(TAR_SIMPLES_2026)),
        (date(2027, 1, 1), flat_table(TAR_SIMPLES_2027)),
    ),
    "bi": (
        (date(2026, 1, 1), bi_table(TAR_BI_VAZIO_2026, TAR_BI_FORA_DE_VAZIO_2026)),
        (date(2027, 1, 1), bi_table(TAR_BI_VAZIO_2027, TAR_BI_FORA_DE_VAZIO_2027)),
    ),
    "tri": TAR_TABLES,
}

# TAR potência @ 4.6 kVA (EUR/day), the same for every option.
TAR_POTENCIA_TABLE: tuple[tuple[date, float], ...] = (
    (date(2026, 1, 1), TAR_POTENCIA_2026),
    (date(2027, 1, 1), TAR_POTENCIA_2027),
)

# "in_force": the table in force on the date; dates before the first
# table use the first one, so the backtest's 2025 data is priced under
# the 2026 TAR (forward economics, not a reconstruction of bills).
# "historical" is the same lookup but refuses those earlier dates.
# "forward" applies the LATEST table to every date — never for live
# prices: it would apply a published table before it takes effect.
TAR_POLICY = "in_force"


def tar_energia_for(
    on: date,
    *,
    tables: TarTables | None = None,
    policy: str = TAR_POLICY,
    option: Option = "tri",
) -> TarTable:
    """
    Return the TAR energia table to apply on a date, per policy.

    `option` picks the option's series; explicit `tables` win over it.
    """
    if tables is None:
        tables = TAR_TABLES_BY_OPTION[option]
    if policy == "forward":
        return tables[-1][1]
    if policy in ("in_force", "historical"):
        chosen = tables[0][1] if policy == "in_force" else None
        for effective, table in tables:
            if effective <= on:
                chosen = table
        if chosen is None:
            msg = f"No TAR table in force on {on}; earliest is {tables[0][0]}"
            raise ValueError(msg)
        return chosen
    msg = f"Unknown TAR policy: {policy!r}"
    raise ValueError(msg)


def tar_potencia_for(on: date) -> float:
    """TAR potência (EUR/day @ 4.6 kVA) in force on a date, as "in_force"."""
    chosen = TAR_POTENCIA_TABLE[0][1]
    for effective, value in TAR_POTENCIA_TABLE:
        if effective <= on:
            chosen = value
    return chosen


# Injectable K1/K2/PERDAS/TAR are the Task 2 spec (Horária vs Média
# comparison at Checkpoint B), so the argument count is intentional.
def price(  # noqa: PLR0913
    omie_eur_mwh: float,
    dt: datetime,
    *,
    k1: float = K1_HORARIA,
    k2: float = K2,
    perdas: float = PERDAS,
    tar_energia: dict[Period, float] | None = None,
    calendars: Calendars = CALENDARS,
) -> float:
    """Energy price in EUR/kWh for an instant, excluding fixed terms and VAT."""
    tar = tar_energia_for(dt.date()) if tar_energia is None else tar_energia
    return omie_eur_mwh / 1000 * (1 + perdas) * k1 + k2 + tar[period(dt, calendars)]


def total_daily_cost(
    energy_cost_eur: float,
    *,
    days: float = 1.0,
    k3: float = K3,
    tar_potencia: float = TAR_POTENCIA_2026,
    vat: float = VAT,
) -> float:
    """
    Total billed cost including fixed terms and VAT — reporting only.

    `energy_cost_eur` is the sum of price() * consumption over the
    window. The added terms are uniform and never change the optimum.
    """
    return (energy_cost_eur + (k3 + tar_potencia) * days) * vat
