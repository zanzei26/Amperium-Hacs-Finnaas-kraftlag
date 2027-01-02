"""What Norgespris costs per kWh: found from three places that are checked against each other.

The rate is set in a regulation, normally for one calendar year at a time (all figures are kr/kWh
incl. 25 % VAT):

1. ``forskrift``: the rates that are set in the regulation, written into this file.
2. ``elhub``: the rate Elhub states on its public page about Norgespris. Elhub runs the scheme's
   ordering. This is how a new year's rate gets here without a new version of the integration.
3. ``amperium``: the rate Amperium has used, worked out from its own hourly figures:
   (spot incl. VAT) - (compensation / kWh).

Two that agree beat one that does not, and an Amperium that is still on last year's rate is corrected
(see ``amperium_is_outdated``). It is done month by month, so a rate that changes during a
year does not disappear among the hours from before the change. No Home Assistant is needed, so it can be tested on its own.
"""
from __future__ import annotations

import datetime as dt
import html
import logging
import re
from collections.abc import Iterable, Mapping
from statistics import median
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Regulation FOR-2025-09-08-1790 section 10: 40 øre excl. VAT from 1 October 2025 to 31 December
# 2026. Changed by FOR-2026-12-15-2868: 45 øre excl. VAT from 1 January to 31 December 2027.
REGULATION_RATES: dict[int, float] = {2025: 0.50, 2026: 0.50, 2027: 0.5625}

ELHUB_URL = "https://elhub.no/stromkunde/norgespris"
ELHUB_TIMEOUT = 10
ELHUB_MAX_BYTES = 3_000_000
VAT = 1.25

# A local calendar month, (2027, 1).
Month = tuple[int, int]

# Two rates closer than this are the same rate (kr/kWh). The real changes are several øre.
SAME_RATE = 0.005
# A rate outside this is a misread page or odd figures, not a rate (kr/kWh incl. VAT).
SANE_RATE = (0.10, 2.00)
# Amperium's rate is only worked out from at least this many hours, each with at least this much
# consumption (its amounts are rounded, so a tiny hour says little), when nearly all of them agree.
MIN_HOURS = 6
MIN_KWH = 0.05
MIN_AGREEING_SHARE = 0.9

_TAG = re.compile(r"<[^>]*>")
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_AMOUNT = r"(\d{1,3}(?:[.,]\d{1,3})?)"
_RATE = re.compile(
    rf"Norgespris\s+(20\d\d)\s+er\s+{_AMOUNT}\s+øre\s+per\s+(?:kilowattime|kWh)\s+"
    rf"(?:inkludert|inklusive|inkl\.?|med)\s+(?:merverdiavgift|mva)"
    rf"(?:\s*\(\s*{_AMOUNT}\s+øre\s+per\s+(?:kilowattime|kWh)\s+uten)?",
    re.IGNORECASE,
)


def _kr(ore: str) -> float:
    return float(ore.replace(",", ".")) / 100


def parse_elhub(page: str) -> dict[int, float]:
    """``{year: kr/kWh incl. VAT}`` from Elhub's page, with only what is stated without doubt.

    A year is left out when the page gives two different rates for it, when the rate with VAT does
    not fit the one without, or when the figure is not a believable rate.
    """
    text = _TAG.sub(" ", _SCRIPT.sub(" ", page))
    text = re.sub(r"\s+", " ", _INVISIBLE.sub("", html.unescape(text)))
    found: dict[int, set[float]] = {}
    doubtful: set[int] = set()
    for year_text, incl_text, excl_text in _RATE.findall(text):
        year, incl = int(year_text), round(_kr(incl_text), 4)
        if not SANE_RATE[0] <= incl <= SANE_RATE[1]:
            doubtful.add(year)
        elif excl_text and abs(_kr(excl_text) * VAT - incl) > SAME_RATE:
            doubtful.add(year)
        found.setdefault(year, set()).add(incl)
    return {
        year: next(iter(rates)) for year, rates in found.items()
        if len(rates) == 1 and year not in doubtful
    }


async def async_fetch_elhub(session: aiohttp.ClientSession) -> dict[int, float]:
    """The rates on Elhub's public page, or ``{}`` when it is down. Sends nothing about the user."""
    try:
        async with session.get(
            ELHUB_URL, timeout=aiohttp.ClientTimeout(total=ELHUB_TIMEOUT),
            headers={"Accept": "text/html"},
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug("Elhub's page about Norgespris answered HTTP %s", resp.status)
                return {}
            body = await resp.content.read(ELHUB_MAX_BYTES)
            while len(body) < ELHUB_MAX_BYTES and (more := await resp.content.read(65536)):
                body += more
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("Could not read Elhub's page about Norgespris: %s", str(err) or type(err).__name__)
        return {}
    rates = parse_elhub(body.decode("utf-8", errors="replace"))
    if not rates:
        _LOGGER.debug("Found no Norgespris rate on Elhub's page (has the wording changed?)")
    return rates


def month_of(moment: dt.datetime, tz: dt.tzinfo) -> Month:
    """The local calendar month a moment is in."""
    local = moment.astimezone(tz)
    return local.year, local.month


def months_between(start: dt.datetime, end: dt.datetime, tz: dt.tzinfo) -> list[Month]:
    """Every local calendar month that [start, end) touches."""
    year, month = month_of(start, tz)
    last = month_of(end - dt.timedelta(microseconds=1), tz)
    out = [(year, month)]
    while out[-1] < last:
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        out.append((year, month))
    return out


def amperium_rates(
    charge_hours: Iterable[Mapping[str, Any]],
    spot_incl: Mapping[dt.datetime, float],
    tz: dt.tzinfo,
) -> dict[Month, float]:
    """``{local month: kr/kWh}`` that Amperium's own hourly compensation was worked out with.

    ``spot_incl`` is the spot price incl. VAT by the hour's start. A month is left out when too few
    hours can be used or when they do not agree, so a rate is never made up.
    """
    by_month: dict[Month, list[float]] = {}
    for bucket in charge_hours:
        start, amount, kwh = bucket.get("start"), bucket.get("norgespris"), bucket.get("norgespris_kwh")
        if start is None or amount is None or kwh is None or kwh < MIN_KWH or start not in spot_incl:
            continue
        by_month.setdefault(month_of(start, tz), []).append(spot_incl[start] - amount / kwh)
    out: dict[Month, float] = {}
    for month, rates in by_month.items():
        middle = median(rates)
        agreeing = sum(abs(rate - middle) <= SAME_RATE for rate in rates)
        if (
            len(rates) >= MIN_HOURS
            and agreeing >= MIN_AGREEING_SHARE * len(rates)
            and SANE_RATE[0] <= middle <= SANE_RATE[1]
        ):
            out[month] = round(middle, 4)
    return out


def same_rate(one: float | None, other: float | None) -> bool:
    """Are both known and the same rate?"""
    return one is not None and other is not None and abs(one - other) <= SAME_RATE


def resolve_rate(
    year: int,
    elhub: Mapping[int, float] | None = None,
    amperium: float | None = None,
    regulation: Mapping[int, float] = REGULATION_RATES,
) -> dict[str, Any]:
    """The rate of a year, where it came from, and whether the sources agree.

    ``amperium`` is what Amperium used in the month in question (see ``amperium_rates``).
    The first of regulation, Elhub and Amperium that another source agrees with is used; when none
    agree (or there is only one) the first that is known. ``sats`` is None when nobody knows it.
    ``enige`` is False when a source says something else, and None when there was only one.
    """
    sources = {
        "forskrift": regulation.get(year),
        "elhub": (elhub or {}).get(year),
        "amperium": amperium,
    }
    known = {name: rate for name, rate in sources.items() if rate is not None}
    chosen = next(
        (name for name, rate in known.items()
         if any(same_rate(rate, other) for own, other in known.items() if own != name)),
        next(iter(known), None),
    )
    rate = None if chosen is None else known[chosen]
    return {
        "sats": rate,
        "kilde": chosen,
        "enige": None if len(known) < 2 else all(same_rate(rate, r) for r in known.values()),
        "aar": year,
        **sources,
    }


def amperium_disagrees(resolved: Mapping[str, Any]) -> bool:
    """Has Amperium worked out its compensation with another rate than the one that applies?"""
    return resolved.get("amperium") is not None and not same_rate(resolved["amperium"], resolved["sats"])


def amperium_is_outdated(
    resolved: Mapping[str, Any], regulation: Mapping[int, float] = REGULATION_RATES
) -> bool:
    """Is it sure enough that Amperium's rate is the wrong one to work the compensation out again?

    Yes when the regulation and Elhub agree with each other and not with Amperium, or when only one of
    them is known and Amperium's rate is exactly last year's. Otherwise it is one against one, and
    Amperium's own figure is kept.
    """
    if not amperium_disagrees(resolved):
        return False
    law, elhub = resolved.get("forskrift"), resolved.get("elhub")
    if law is not None and elhub is not None:
        return same_rate(law, elhub)
    return same_rate(resolved["amperium"], regulation.get(resolved["aar"] - 1))
