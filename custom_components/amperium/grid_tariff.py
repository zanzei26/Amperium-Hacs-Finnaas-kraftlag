"""The grid rent, worked out with the rates that apply.

Amperium keeps its own table of the grid company's rates, and it is not always changed in time: on
1 January 2027 it still used the 2026 rates. The rates of Bømlo Kraftnett for private customers are
therefore written into this file, and an answer that is worked out with LAST YEAR'S rates is worked
out again with this year's. Amperium's own figure is kept next to it.

Nothing is changed unless every part of Amperium's answer is recognised as this year's or last
year's rate. A customer of another grid company, a business customer, or a change that is not in
this file therefore keeps the figures from Amperium. No Home Assistant is needed, so it can be
tested on its own.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .rates import months_between

# The share of an amount incl. 25 % VAT that is VAT.
VAT_SHARE = 0.2
# Amperium's amount may be this far (kr/kWh, and kr) from rate x kWh and still be that rate. The
# smallest real change, the electricity tax from 2026 to 2027, is 0.0024 kr/kWh.
SAME_RATE = 0.0005
SAME_AMOUNT = 0.005
# The parts must add up to Amperium's own total within this (kr), or there is something in it we do not know.
SUM_TOLERANCE = 0.05


@dataclass(frozen=True)
class Tariff:
    """One year's rates: kr/kWh and kr/month, all incl. VAT. ``capacity`` is (from kW, kr/month)."""

    day: float
    night: float
    electricity_fee: float
    enova: float
    capacity: tuple[tuple[int, float], ...]


# Bømlo Kraftnett AS, private customers ("Privatkundar"), from the tariff sheets valid from 1 January.
# The sheet for 2027 prints 41.525 øre as the sum for night, which leaves out the Enova fee (1.25 øre)
# that is in the sum for day. Amperium charges the fee at night too, and so does this.
TARIFFS: dict[int, Tariff] = {
    2026: Tariff(0.44375, 0.375, 0.08913, 0.0125, (
        (0, 210), (2, 300), (5, 400), (10, 525), (15, 700), (20, 875),
        (25, 2000), (50, 3000), (75, 4000), (100, 5000),
    )),
    2027: Tariff(0.3825, 0.32375, 0.0915, 0.0125, (
        (0, 230), (2, 360), (5, 515), (10, 750), (15, 980), (20, 1250),
        (25, 2000), (50, 3250), (75, 4375), (100, 6250),
    )),
}


def _result(
    satser: str | None, year: int | None, given: float | None, *, old_year: int | None = None,
    over_new_year: bool = False,
) -> dict[str, Any]:
    return {
        # "like": Amperium uses the rates that apply. "rettet": it used last year's, and the figures are
        # worked out again. "ukjent": not recognised. None: there is no table to compare with.
        "satser": satser,
        "kilde": "satser" if satser == "rettet" else "amperium",
        "aar": year,
        "amperium_aar": old_year,
        "fra_amperium": given,
        "over_arsskifte": over_new_year,
    }


def _is(amount: float, rate: float, kwh: float) -> bool:
    return abs(amount - rate * kwh) <= max(SAME_RATE * kwh, SAME_AMOUNT)


def _tiers_are(intervals: list[Mapping[str, Any]], own: tuple[float, float], tariff: Tariff) -> bool:
    """Are the month's own tier and every tier Amperium lists those of ``tariff``?"""
    table = dict(tariff.capacity)
    given = [own, *((i.get("min"), i.get("amount")) for i in intervals)]
    return all(start in table and amount == table[start] for start, amount in given)


def _right_parts(
    grid: Mapping[str, Any], intervals: list[Mapping[str, Any]], new: Tariff, old: Tariff | None
) -> dict[str, float] | None:
    """The parts that are worked out with old rates, with their right amounts; None if one is not recognised."""
    day, night = grid["energy_day_kwh"], grid["energy_night_kwh"]
    right: dict[str, float] = {}
    for key, kwh, rate in (
        ("energy_day", day, "day"),
        ("energy_night", night, "night"),
        ("electricity_fee", day + night, "electricity_fee"),
        ("enova_fee", day + night, "enova"),
    ):
        if _is(grid[key], getattr(new, rate), kwh):
            continue
        if old is None or not _is(grid[key], getattr(old, rate), kwh):
            return None
        right[key] = getattr(new, rate) * kwh
    own = (grid["capacity_min_kw"], grid["capacity_amount"])
    if not _tiers_are(intervals, own, new):
        if old is None or not _tiers_are(intervals, own, old):
            return None
        right["capacity_amount"] = float(dict(new.capacity)[own[0]])
    return right


_NEEDED = (
    "total", "compensation", "energy_day_kwh", "energy_night_kwh", "energy_day", "energy_night",
    "electricity_fee", "enova_fee", "capacity_amount", "capacity_min_kw",
)
_PARTS = ("energy_day", "energy_night", "electricity_fee", "enova_fee", "capacity_amount")


def correct_charges(
    charges: dict[str, Any] | None,
    start: dt.datetime,
    end: dt.datetime,
    tz: dt.tzinfo,
    tariffs: Mapping[int, Tariff] = TARIFFS,
) -> dict[str, Any] | None:
    """The answer from ``async_get_charges`` for [start, end) with the grid rent at the right rates.

    What was found is added as ``grid_check`` (see ``_result``). Everything that is made from the
    answer (Nettleie, the capacity charge, Totalt, the price per kWh) follows. The subsidy and Kraft
    do not depend on the grid company's rates and stay as they are.
    """
    if not charges or not charges.get("grid"):
        return charges
    grid = charges["grid"]
    known = all(grid.get(key) is not None for key in _NEEDED)
    given = None if grid.get("total") is None or grid.get("compensation") is None else (
        grid["total"] + abs(grid["compensation"])
    )
    years = sorted({year for year, _ in months_between(start, end, tz)})
    if len(years) > 1:
        # One sum for the whole period cannot be split between two sets of rates.
        return {**charges, "grid_check": _result(None, None, given, over_new_year=True)}
    year = years[0]
    new, old = tariffs.get(year), tariffs.get(year - 1)
    if new is None:
        return {**charges, "grid_check": _result(None, year, given)}
    intervals = charges.get("capacity_intervals") or []
    right = None
    if known:
        rest = given - sum(grid[key] for key in _PARTS)
        if abs(abs(rest) - abs(grid.get("membership_discount") or 0.0)) <= SUM_TOLERANCE:
            right = _right_parts(grid, intervals, new, old)
    if right is None:
        return {**charges, "grid_check": _result("ukjent", year, given)}
    if not right:
        return {**charges, "grid_check": _result("like", year, given)}

    change = sum(amount - grid[key] for key, amount in right.items())
    fixed = {**grid, **right, "total": grid["total"] + change}
    if grid.get("sales_tax") is not None:
        fixed["sales_tax"] = grid["sales_tax"] + change * VAT_SHARE
    out = {**charges, "grid": fixed, "grid_check": _result("rettet", year, given, old_year=year - 1)}
    if charges.get("outer_total") is not None:
        out["outer_total"] = charges["outer_total"] + change
    if "capacity_amount" in right:
        table = dict(new.capacity)
        out["capacity_intervals"] = [{**i, "amount": float(table[i["min"]])} for i in intervals]
    return out
