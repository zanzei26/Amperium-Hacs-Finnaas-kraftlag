"""A stand-in for api.amperium.cloud, to test the integration inside a real Home Assistant.

It replaces the one method that talks HTTP (``AmperiumClient._request``) and answers with
the same JSON shapes the real API gives. Everything above that (the client's parsing, the
coordinator, the entities) is the real code.

The numbers for September 2026 are those of an invented invoice (see tests/helpers.py), so a
test can check what a sensor shows against what that invoice says.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

UTC = dt.timezone.utc
OSLO = ZoneInfo("Europe/Oslo")
SITE_ID = 7001
SITE_NAME = "Testveien 1"
PHONE = "+4790000000"

# --- September 2026, from the invented invoice -----------------------------------------------------
SEPT_START = dt.datetime(2026, 8, 31, 22, tzinfo=UTC)  # 1 Sept 00:00 Europe/Oslo
SEPT_END = dt.datetime(2026, 9, 30, 22, tzinfo=UTC)  # 1 Oct 00:00 Europe/Oslo
SEPT_HOURS = 720
SEPT_KWH = 1788.520
SEPT_HOURLY_ENERGY = 3131.06 + 63.44  # kraftpris + påslag, per month (the sum is the invoice's 3194.50)
SEPT_HOURLY_VAT = 643.90 - 5.00  # the VAT in the hours (the 5.00 on the fixed price is not in them)
SEPT_NORGESPRIS = 2236.80
SEPT_GRID_AFTER = -112.40
SEPT_SUBSIDY = 1342.65 + 112.40  # derived: nettleie 1342.65 = after + subsidy
SEPT_FIXED = 25.0
# Hourly prices (ex VAT, per kWh) that add up to the invoice's Kraftpris and Spot påslag, so the
# Kraft rebuilt from the prices equals the invoice's Kraft (3219.50) in the September tests.
# The split is chosen so that Norgespris (spot incl. VAT - 0.50 per kWh) equals the invoice's 2236.80 too:
# Kraftpris 3131.06 - 0.50 x 1788.52 kWh = 2236.80, and the Spot påslag is what is left of 3194.50.
SEPT_SPOT_EX_VAT = 3131.06 / 1.25 / SEPT_KWH
SEPT_SURCHARGE_EX_VAT = 63.44 / 1.25 / SEPT_KWH

# --- October 2026, up to "now" (2 October 12:30 Oslo) ---------------------------------------
OCT_START = dt.datetime(2026, 9, 30, 22, tzinfo=UTC)  # 1 Oct 00:00 Europe/Oslo
NOW = dt.datetime(2026, 10, 2, 10, 30, tzinfo=UTC)  # 12:30 Oslo (summer time)


def iso(moment: dt.datetime) -> str:
    """The API's time format."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def spot_incl(hour: dt.datetime) -> float:
    """The default (October) spot price of an hour incl. 25 % VAT: (0.5 + 0.01 x the UTC hour) x 1.25."""
    return (0.5 + hour.hour * 0.01) * 1.25


def hours_between(start: dt.datetime, end: dt.datetime) -> list[dt.datetime]:
    """Start of every whole hour in [start, end)."""
    out, hour = [], start
    while hour < end:
        out.append(hour)
        hour += dt.timedelta(hours=1)
    return out


class FakeAmperium:
    """What the API answers. Change the attributes between calls to change the answers."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        # Hours (start, UTC) the API has no consumption/charges for.
        self.missing_hours: set[dt.datetime] = set()
        self.han_online: bool | None = True
        self.han_signal: int | None = 1
        self.energy_updated_on = "2026-10-02T09:00:00Z"
        # October sites figures (the API's own month totals).
        self.oct_hourly_kwh = 2.0
        # None: each hour's amount follows the hour's own price, kWh x (spot + 0.05) x 1.25, so the cost
        # figures agree with the prices. A number gives every hour that amount.
        self.oct_hourly_energy: float | None = None
        # What /api/sites is ahead of the hourly figures by (kr and kWh), to see that the month's
        # sensors do not take their totals from it.
        self.sites_skew_kr = 0.0
        self.sites_skew_kwh = 0.0
        self.sites_skew_grid_kr = 0.0
        # How far under the hours and prices Amperium's energy total for this month is (a real month with
        # a clock change was 7.54 kr under).
        self.oct_total_deficit = 0.0
        self.oct_fixed = 25.0
        # Norgespris per kWh, and where Amperium cuts one request short: it stops adding
        # compensation after about this many kWh counted from the start of the request (None = never).
        # None: the hour's own compensation (spot incl. VAT - the year's rate), so the figures agree with the prices.
        self.oct_comp_per_kwh: float | None = None
        # The Norgespris rate Amperium works its compensation out with, by the hour's local year.
        self.rate_by_year: dict[int, float] = {2026: 0.50, 2027: 0.5625}
        # The grid company's rates Amperium uses for this month (a grid_tariff.Tariff); None gives the
        # fixed figures below, which are nobody's rates.
        self.grid_tariff: Any = None
        # What Elhub's page says, and how many times it has been read.
        self.elhub_rates: dict[int, float] = {}
        self.elhub_reads = 0
        self.elhub_error: Exception | None = None
        self.amperium_cut_kwh: float | None = 4000.0
        # Answer 500 to a charges request shorter than 30 hours (the pieces of a long month).
        self.fail_short_charge_windows = False
        # Answer 500 to a prices request longer than 30 hours (the month-sized ones).
        self.fail_long_price_windows = False
        # (spot, surcharge) ex VAT per kWh for every September hour. The default adds up to the invoice;
        # None gives the hour-dependent prices (spot 0.5 + hour x 0.01, surcharge 0.05) of October.
        self.september_prices: tuple[float, float] | None = (SEPT_SPOT_EX_VAT, SEPT_SURCHARGE_EX_VAT)
        # Anything in here is returned as it is, for a path that starts with the key.
        self.overrides: dict[str, tuple[int, Any]] = {}
        # Called with (method, path) before answering; may raise to simulate a failure.
        self.hook: Callable[[str, str], None] | None = None
        # Logging in: the code the fake accepts, what asking for a code answers, more sites.
        self.valid_otp = "123456"
        self.otp_request_answer: tuple[int, Any] = (204, None)
        self.extra_sites: list[dict[str, Any]] = []
        self.stream_details: dict[str, Any] = {
            "server": "mq.example.test", "port": 5671, "useSsl": True, "virtualHost": "vh",
            "username": "u", "password": "p", "queueName": "q", "exchangeName": "x",
        }

    # -- the entry point the patch calls -----------------------------------------------------
    async def request(self, client: Any, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        self.calls.append((method, path))
        if self.hook is not None:
            self.hook(method, path)
        for prefix, answer in self.overrides.items():
            if path.startswith(prefix):
                return answer
        parsed = urlparse(path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        route = parsed.path
        if route == "/api/sites":
            return 200, [self._site(), *self.extra_sites]
        if route == "/api/accounts/login/request-otp":
            return self.otp_request_answer
        if route == "/api/accounts/login/otp":
            if (kwargs.get("json") or {}).get("otp") == self.valid_otp:
                return 200, {"accessToken": "login-access", "refreshToken": "login-refresh",
                             "accessTokenExpiresAt": "2026-10-07T10:30:00Z",
                             "refreshTokenExpiresAt": "2027-10-02T10:30:00Z"}
            return 401, {"title": "Invalid code"}
        if route.endswith("/consumption/charges") and self.fail_short_charge_windows:
            first, last = self._window(query)
            if last - first < dt.timedelta(hours=30):
                return 500, None
        if route.endswith("/prices") and self.fail_long_price_windows:
            first, last = self._window(query)
            if last - first > dt.timedelta(hours=30):
                return 500, None
        if route == f"/api/sites/{SITE_ID}/prices":
            return 200, self._prices(query)
        if route == f"/api/sites/{SITE_ID}/consumption/energy":
            return 200, self._energy(query)
        if route == f"/api/sites/{SITE_ID}/consumption/charges":
            return 200, self._charges(query)
        if route == f"/api/sites/{SITE_ID}/stream/amqp" and method == "POST":
            return 200, {"activePowerPositive": [], "activePowerNegative": [],
                         "liveConnectionDetails": self.stream_details}
        if route == "/api/accounts/login/refresh-token":
            # The description says a refresh gives a new access token only (no new refresh token).
            return 200, {"accessToken": "new-access", "expiresIn": 432000,
                         "accessTokenExpiresAt": "2026-10-07T10:30:00Z"}
        return 404, None

    # -- answers ---------------------------------------------------------------------------------
    def _oct_hours(self) -> list[dt.datetime]:
        return [h for h in hours_between(OCT_START, NOW.replace(minute=0, second=0))
                if h not in self.missing_hours]

    def oct_amount(self, hour: dt.datetime) -> float:
        """The energy amount (incl. VAT) of one October hour."""
        if self.oct_hourly_energy is not None:
            return self.oct_hourly_energy
        return self.oct_hourly_kwh * (0.5 + hour.hour * 0.01 + 0.05) * 1.25

    def _site(self) -> dict[str, Any]:
        hours = self._oct_hours()
        kwh = len(hours) * self.oct_hourly_kwh + self.sites_skew_kwh
        energy = sum(self.oct_amount(h) for h in hours) + self.oct_fixed + self.sites_skew_kr  # fixed price inside
        grid_after = 120.0
        return {
            "siteId": SITE_ID, "siteName": SITE_NAME,
            "hanPortMeterOnline": self.han_online, "hanPortMeterSignal": self.han_signal,
            "isProducingEnergy": False,
            "usageForCurrentMonth": {
                "currentActivePowerImport": 1.2, "energyImportThisMonth": kwh,
                "energyImportToday": 20.0, "energyUpdatedOn": self.energy_updated_on,
            },
            "chargesForCurrentMonth": {
                "totalAmount": energy + grid_after + self.sites_skew_grid_kr, "amountEnergy": energy,
                "amountGridRent": grid_after + self.sites_skew_grid_kr,
            },
            "currentEnergyPrice": {"spotOfficial": 0.5, "spotPreliminary": 0.5, "surcharge": 0.05,
                                   "salesTaxPercentage": 25},
        }

    def _prices(self, query: dict[str, str]) -> list[dict[str, Any]]:
        start = dt.datetime.strptime(query["from"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        end = dt.datetime.strptime(query["to"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if start >= NOW:  # tomorrow's prices are not published yet
            return []

        def row(h: dt.datetime) -> dict[str, Any]:
            spot, surcharge = (self.september_prices if self.september_prices and h < OCT_START
                               else (0.5 + h.hour * 0.01, 0.05))
            return {"startTime": iso(h), "endTime": iso(h + dt.timedelta(hours=1)),
                    "spotPreliminary": spot, "spotOfficial": spot, "surcharge": surcharge,
                    "salesTaxPercentage": 25, "updatedOn": iso(NOW)}

        return [row(h) for h in hours_between(start, end)]

    def _window(self, query: dict[str, str]) -> tuple[dt.datetime, dt.datetime]:
        parse = lambda text: dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)  # noqa: E731
        return parse(query["from"]), parse(query["to"])

    def _energy(self, query: dict[str, str]) -> list[dict[str, Any]]:
        start, end = self._window(query)
        sept = start < OCT_START
        per_hour = SEPT_KWH / SEPT_HOURS if sept else self.oct_hourly_kwh
        return [
            {"from": iso(h), "to": iso(h + dt.timedelta(hours=1)),
             "importedEnergy": per_hour, "exportedEnergy": 0.0}
            for h in hours_between(start, end)
            if h not in self.missing_hours and h < NOW
        ]

    def _charges(self, query: dict[str, str]) -> dict[str, Any]:
        start, end = self._window(query)
        if start < OCT_START:
            return self._charges_september(start, end)
        return self._charges_october(start, end)

    def _charges_september(self, start: dt.datetime, end: dt.datetime) -> dict[str, Any]:
        hours = [h for h in hours_between(start, end) if h not in self.missing_hours]
        return {
            "energy": [
                {"from": iso(h), "to": iso(h + dt.timedelta(hours=1)),
                 "importedEnergyAmount": SEPT_HOURLY_ENERGY / SEPT_HOURS,
                 "salesTaxAmount": SEPT_HOURLY_VAT / SEPT_HOURS,
                 "importedCompensationAmountNorgespris": SEPT_NORGESPRIS / SEPT_HOURS,
                 "importedCompensationEnergyNorgespris": SEPT_KWH / SEPT_HOURS}
                for h in hours
            ],
            # Energy incl. the fixed monthly price (Kraft 3219.50) plus the grid rent after subsidy.
            "totalAmount": 3219.50 + SEPT_GRID_AFTER,
            "gridRent": {
                "totalAmount": SEPT_GRID_AFTER, "compensationAmount": SEPT_SUBSIDY,
                "capacityChargeAveragePower": 8.17,
                "capacityInterval": {"powerMin": 5, "powerMax": 10, "amount": 400},
                "importedEnergyDay": 1236.350, "importedEnergyNight": 552.170,
                "energyChargeDayAmount": 550.93, "energyChargeNightAmount": 210.00,
                "electricityFeeAmount": 159.36, "enovaFeeAmount": 22.36,
                "membershipDiscountAmount": 0.0, "salesTaxAmount": 268.53,
            },
            "fixedCharges": {"totalAmount": SEPT_FIXED},
            "capacityChargeIntervals": _CAPACITY_TIERS,
        }

    def _charges_october(self, start: dt.datetime, end: dt.datetime) -> dict[str, Any]:
        hours = [h for h in hours_between(start, end)
                 if h not in self.missing_hours and h < NOW.replace(minute=0, second=0)]
        energy = sum(self.oct_amount(h) for h in hours)
        grid_rent, tiers = self._grid_rent(hours)
        grid_after = grid_rent["totalAmount"]
        rows = []
        counted = 0.0
        for h in hours:
            share = 1.0
            if self.amperium_cut_kwh is not None:
                share = min(1.0, max(0.0, (self.amperium_cut_kwh - counted) / self.oct_hourly_kwh))
                counted += self.oct_hourly_kwh
            rate = (spot_incl(h) - self.rate_by_year[h.astimezone(OSLO).year]
                    if self.oct_comp_per_kwh is None else self.oct_comp_per_kwh)
            rows.append(
                {"from": iso(h), "to": iso(h + dt.timedelta(hours=1)),
                 "importedEnergyAmount": self.oct_amount(h),
                 "salesTaxAmount": self.oct_amount(h) * 0.2,
                 "importedCompensationAmountNorgespris": rate * self.oct_hourly_kwh * share,
                 "importedCompensationEnergyNorgespris": self.oct_hourly_kwh * share}
            )
        return {
            "energy": rows,
            "totalAmount": energy + self.oct_fixed + grid_after - self.oct_total_deficit,
            "gridRent": grid_rent,
            "fixedCharges": {"totalAmount": self.oct_fixed},
            "capacityChargeIntervals": tiers,
        }

    def _grid_rent(self, hours: list[dt.datetime]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """This month's grid rent and the table of tiers."""
        if self.grid_tariff is None:
            return {
                "totalAmount": 120.0, "compensationAmount": 40.0,
                "capacityChargeAveragePower": 6.5,
                "capacityInterval": {"powerMin": 5, "powerMax": 10, "amount": 400},
                "importedEnergyDay": 50.0, "importedEnergyNight": 22.0,
                "energyChargeDayAmount": 22.0, "energyChargeNightAmount": 8.0,
                "electricityFeeAmount": 6.4, "enovaFeeAmount": 0.9,
                "membershipDiscountAmount": 0.0, "salesTaxAmount": 10.0,
            }, _CAPACITY_TIERS
        rates = self.grid_tariff
        day = sum(self.oct_hourly_kwh for h in hours if 6 <= h.astimezone(OSLO).hour < 22)
        night = len(hours) * self.oct_hourly_kwh - day
        parts = {
            "energyChargeDayAmount": rates.day * day, "energyChargeNightAmount": rates.night * night,
            "electricityFeeAmount": rates.electricity_fee * (day + night),
            "enovaFeeAmount": rates.enova * (day + night),
        }
        capacity = dict(rates.capacity)[5]
        before = sum(parts.values()) + capacity
        return {
            "totalAmount": before - 40.0, "compensationAmount": 40.0, "capacityChargeAveragePower": 6.5,
            "capacityInterval": {"powerMin": 5, "powerMax": 10, "amount": capacity},
            "importedEnergyDay": day, "importedEnergyNight": night, "membershipDiscountAmount": 0.0,
            "salesTaxAmount": before * 0.2, **parts,
        }, [{"powerMin": kw, "powerMax": None, "amount": kr} for kw, kr in rates.capacity]


_CAPACITY_TIERS = [
    {"powerMin": 0, "powerMax": 2, "amount": 210},
    {"powerMin": 2, "powerMax": 5, "amount": 300},
    {"powerMin": 5, "powerMax": 10, "amount": 400},
    {"powerMin": 10, "powerMax": 15, "amount": 525},
]
