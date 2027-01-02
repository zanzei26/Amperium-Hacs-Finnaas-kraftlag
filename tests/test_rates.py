"""The Norgespris rate: read from Elhub's page, worked out from Amperium's hours, and compared."""
from __future__ import annotations

import asyncio
import datetime as dt
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from conftest import period, rates, spot

OSLO = ZoneInfo("Europe/Oslo")
UTC = dt.timezone.utc
HOUR = dt.timedelta(hours=1)
NEW_YEAR = dt.datetime(2027, 1, 1, tzinfo=OSLO).astimezone(UTC)
JANUARY = (2027, 1)

# The wording of https://elhub.no/stromkunde/norgespris on 27 December 2026.
PAGE = (
    "<h3>Hva blir prisen i 2027?</h3><p>\u200b<strong>Norgespris 2027 er 56,25 øre per kilowattime</strong> "
    "inkludert merverdiavgift (45 øre per&nbsp;kilowattime uten merverdiavgift).</p>"
    "<h3>Norgespris ut 2026</h3><p>Norgespris 2026 er 50 øre per kilowattime inkludert merverdiavgift "
    "(40 øre per kilowattime uten merverdiavgift).</p>"
)


# --- Elhub's page ------------------------------------------------------------------------------------
def test_elhubs_page_gives_the_rate_of_each_year_incl_vat():
    assert rates.parse_elhub(PAGE) == {2027: 0.5625, 2026: 0.50}


def test_invisible_characters_in_the_middle_of_the_text_do_not_hide_the_rate():
    page = "Norgespris\u200b 2027 er 56,\u200b25 øre per kilo\u00adwattime inkludert merverdiavgift"
    assert rates.parse_elhub(page) == {2027: 0.5625}


@pytest.mark.parametrize(("page", "why"), [
    ("<p>Norgespris bestilles hos Elhub.</p>", "no rate"),
    ("Norgespris 2028 er 60 øre per kilowattime inkludert merverdiavgift (45 øre per kilowattime uten", "VAT does not fit"),
    ("Norgespris 2028 er 5 øre per kilowattime inkludert merverdiavgift", "not a believable rate"),
    ("Norgespris 2028 er 50 øre per kilowattime inkludert merverdiavgift. "
     "Norgespris 2028 er 60 øre per kilowattime inkludert merverdiavgift.", "two different rates"),
    ("Norgespris 2028 er 45 øre per kilowattime uten merverdiavgift", "the rate without VAT only"),
    ("<script>Norgespris 2028 er 60 øre per kilowattime inkludert merverdiavgift</script>", "in a script"),
])
def test_a_page_that_leaves_doubt_gives_no_rate(page, why):
    assert rates.parse_elhub(page) == {}, why


class _Response:
    def __init__(self, status, body):
        self.status, self.content = status, self
        self._chunks = [body[:40], body[40:], b""]

    async def read(self, _size):
        return self._chunks.pop(0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Session:
    def __init__(self, status=200, body=None, error=None):
        self.status, self.body, self.error, self.asked = status, body or PAGE.encode(), error, []

    def get(self, url, **kwargs):
        self.asked.append((url, kwargs))
        if self.error:
            raise self.error
        return _Response(self.status, self.body)


def test_the_page_is_read_whole_and_nothing_about_the_user_is_sent():
    session = _Session()
    assert asyncio.run(rates.async_fetch_elhub(session)) == {2027: 0.5625, 2026: 0.50}
    url, kwargs = session.asked[0]
    assert url == "https://elhub.no/stromkunde/norgespris"
    assert set(kwargs) == {"timeout", "headers"} and kwargs["headers"] == {"Accept": "text/html"}


@pytest.mark.parametrize("session", [
    _Session(status=503), _Session(body=b"maintenance, back soon"),
    _Session(error=aiohttp.ClientError("down")), _Session(error=TimeoutError()),
])
def test_elhub_being_down_gives_nothing_and_no_error(session):
    assert asyncio.run(rates.async_fetch_elhub(session)) == {}


# --- the rate in Amperium's hours ---------------------------------------------------------------------
def charge_rows(rate, count=24, start=NEW_YEAR, kwh=2.0, spot_price=1.25):
    """``rate`` is a number, or a function of the hour's index."""
    found = rate if callable(rate) else (lambda _i: rate)
    return [{"start": start + i * HOUR, "norgespris": (spot_price + i / 100 - found(i)) * kwh, "norgespris_kwh": kwh}
            for i in range(count)]


def spots(count=24, start=NEW_YEAR, spot_price=1.25):
    return {start + i * HOUR: spot_price + i / 100 for i in range(count)}


def test_amperiums_rate_is_the_spot_price_minus_the_compensation_per_kwh():
    assert rates.amperium_rates(charge_rows(0.5625), spots(), OSLO) == {JANUARY: 0.5625}


def test_each_month_gets_its_own_rate_and_the_year_starts_at_midnight_in_norway():
    start = NEW_YEAR - 12 * HOUR
    rows = charge_rows(lambda i: 0.50 if i < 12 else 0.5625, start=start)
    assert rates.amperium_rates(rows, spots(start=start), OSLO) == {(2026, 12): 0.50, JANUARY: 0.5625}


@pytest.mark.parametrize(("rows", "why"), [
    (charge_rows(0.5625, count=5), "too few hours"),
    (charge_rows(lambda i: 0.50 if i < 12 else 0.5625), "the hours do not agree"),
    (charge_rows(0.5625, kwh=0.01), "next to no consumption"),
    ([{**r, "norgespris": 0.0} for r in charge_rows(0.5625)], "no compensation given"),
    ([{**r, "norgespris": None} for r in charge_rows(0.5625)], "unknown compensation"),
    ([{**r, "norgespris_kwh": None} for r in charge_rows(0.5625)], "unknown kWh"),
])
def test_amperiums_rate_is_not_made_up(rows, why):
    assert rates.amperium_rates(rows, spots(), OSLO) == {}, why


def test_an_odd_hour_does_not_change_amperiums_rate():
    rows = charge_rows(lambda i: 0.80 if i == 3 else 0.5625)
    assert rates.amperium_rates(rows, spots(), OSLO) == {JANUARY: 0.5625}


def test_the_months_of_a_period_are_the_local_ones():
    assert rates.months_between(NEW_YEAR - HOUR, NEW_YEAR, OSLO) == [(2026, 12)]       # ends at midnight
    assert rates.months_between(NEW_YEAR - HOUR, NEW_YEAR + HOUR, OSLO) == [(2026, 12), JANUARY]
    assert len(rates.months_between(NEW_YEAR, dt.datetime(2028, 1, 1, tzinfo=OSLO), OSLO)) == 12


# --- which one applies ----------------------------------------------------------------------------------
@pytest.mark.parametrize(("regulation", "elhub", "amperium", "rate", "source", "agree"), [
    (0.5625, 0.5625, 0.5625, 0.5625, "forskrift", True),
    (0.5625, None, None, 0.5625, "forskrift", None),       # the first hours of the year, Elhub down
    (0.5625, 0.5625, 0.50, 0.5625, "forskrift", False),     # Amperium still uses last year's
    (0.5625, None, 0.50, 0.5625, "forskrift", False),
    (0.50, 0.60, 0.60, 0.60, "elhub", False),               # changed during the year: two against one
    (0.50, 0.60, None, 0.50, "forskrift", False),           # one against one: the regulation
    (None, 0.60, 0.60, 0.60, "elhub", True),                # a new year this version does not know
    (None, 0.60, 0.50, 0.60, "elhub", False),
    (None, None, 0.60, 0.60, "amperium", None),
    (None, None, None, None, None, None),
])
def test_two_that_agree_beat_one_that_does_not(regulation, elhub, amperium, rate, source, agree):
    def of(value):
        return {} if value is None else {2028: value}

    out = rates.resolve_rate(2028, of(elhub), amperium, of(regulation))
    assert (out["sats"], out["kilde"], out["enige"]) == (rate, source, agree)
    assert (out["forskrift"], out["elhub"], out["amperium"]) == (regulation, elhub, amperium)
    assert rates.amperium_disagrees(out) == (amperium is not None and amperium != rate)


def test_the_regulation_says_50_ore_through_2026_and_56_25_in_2027():
    assert rates.REGULATION_RATES == {2025: 0.50, 2026: 0.50, 2027: pytest.approx(0.45 * 1.25)}


# --- the money ------------------------------------------------------------------------------------------
def consumption(count, start, kwh=2.0):
    return [{"start": start + i * HOUR, "end": start + (i + 1) * HOUR, "import": kwh} for i in range(count)]


def price_rows(count, start, spot_ex_vat=1.0):
    return [{"start": (start + i * HOUR).strftime("%Y-%m-%dT%H:%M:%SZ"), "spot": spot_ex_vat,
             "surcharge": 0.04, "vat_percent": 25.0} for i in range(count)]


def test_a_period_over_new_year_uses_each_years_rate():
    start = NEW_YEAR - 10 * HOUR
    out = spot.norgespris_from_prices(consumption(20, start), price_rows(20, start), start, start + 20 * HOUR,
                                      NEW_YEAR + 48 * HOUR, OSLO)
    assert out[0] == pytest.approx(10 * 2 * (1.25 - 0.50) + 10 * 2 * (1.25 - 0.5625))    # 15.00 + 13.75


def test_a_year_nobody_knows_the_rate_of_gives_no_figure():
    start = dt.datetime(2031, 5, 1, tzinfo=UTC)
    assert spot.norgespris_from_prices(consumption(2, start), price_rows(2, start), start, start + 2 * HOUR,
                                       start + 48 * HOUR, OSLO) is None


def run_period(amperium_rate, start=NEW_YEAR, hours=24, elhub=None):
    """hent_periode with an Amperium that has worked its compensation out with ``amperium_rate``."""
    class Client:
        async def async_get_energy(self, _site, first, _last):
            return consumption(hours, start) if first == start else []

        async def async_get_charges(self, _site, _first, _last):
            return {"energy": [{"start": start + i * HOUR, "end": start + (i + 1) * HOUR, "energy": 2.6, "tax": 0.52,
                                "norgespris": 2 * (1.25 - amperium_rate), "norgespris_kwh": 2.0} for i in range(hours)],
                    "outer_total": 60.0, "fixed_total": 25.0,
                    "grid": {"total": 5.0, "compensation": 1.0, "capacity_amount": 0.0, "capacity_avg_kw": 1.0}}

        async def async_get_prices(self, _site, _first, _last):
            return price_rows(hours, start)

    return asyncio.run(period.async_period_summary(
        Client(), 1, start, start + hours * HOUR, OSLO, "norgespris", now=start + 100 * HOUR, elhub=elhub))


def test_the_period_says_which_rate_it_used():
    out = run_period(0.5625)
    assert out["norgespris_sats"] == 0.5625 and out["norgespris_kilde"] == "priser"
    assert out["norgespris_compensation"] == pytest.approx(48 * (1.25 - 0.5625), abs=0.005)
    assert not any("sats" in w for w in out["warnings"])


@pytest.mark.parametrize("elhub", [None, {2027: 0.5625}])
def test_amperium_on_last_years_rate_is_told_and_worked_out_again_with_the_right_one(elhub):
    out = run_period(0.50, elhub=elhub)                                       # 48 kWh x 6.25 øre = 3.00 kr
    assert "norgespris_sats_avviker_hos_amperium" in out["warnings"]
    assert "norgespris_rettet_til_riktig_sats" in out["warnings"]
    assert "norgespris_avviker_fra_priser" not in out["warnings"]
    assert out["norgespris_sats"] == 0.5625 and out["norgespris_kilde"] == "priser"
    assert out["norgespris_compensation"] == pytest.approx(48 * (1.25 - 0.5625), abs=0.005)
    assert out["norgespris_compensation_amperium"] == pytest.approx(48 * (1.25 - 0.50), abs=0.005)
    assert out["norgespris_avvik_fra_priser"] == pytest.approx(3.00, abs=0.005)
    assert out["house_cost_norgespris"] == pytest.approx(
        out["energy_gross"] + out["grid_before_support"] - 48 * (1.25 - 0.5625), abs=0.01)


def test_one_rate_against_another_keeps_amperiums_figure():
    """Not last year's rate, and no Elhub to ask: nobody can say who is right."""
    out = run_period(0.60)
    assert out["norgespris_kilde"] == "amperium"
    assert out["norgespris_compensation"] == pytest.approx(48 * (1.25 - 0.60), abs=0.005)
    assert "norgespris_sats_avviker_hos_amperium" in out["warnings"]
    assert "norgespris_rettet_til_riktig_sats" not in out["warnings"]


@pytest.mark.parametrize(("year", "law", "elhub", "amperium", "outdated"), [
    (2027, 0.5625, 0.5625, 0.50, True),        # both say the same, and not what Amperium says
    (2027, 0.5625, 0.5625, 0.41, True),
    (2027, 0.5625, None, 0.50, True),          # last year's rate
    (2027, 0.5625, None, 0.60, False),         # one against one
    (2027, 0.5625, 0.60, 0.50, False),         # the two do not agree with each other
    (2028, None, 0.60, 0.5625, True),          # a year this version does not know, Amperium on last year's
    (2028, None, 0.60, 0.50, False),
    (2027, 0.5625, 0.5625, 0.5625, False),
    (2027, 0.5625, 0.5625, None, False),
])
def test_when_amperiums_rate_is_sure_to_be_outdated(year, law, elhub, amperium, outdated):
    resolved = rates.resolve_rate(year, {} if elhub is None else {year: elhub}, amperium,
                                  {} if law is None else {year: law})
    assert rates.amperium_is_outdated(resolved) is outdated


def test_a_difference_that_the_rate_does_not_explain_keeps_amperiums_figure():
    """The prices must give Amperium's own figure with Amperium's own rate before it is replaced."""
    start, count = NEW_YEAR, 24
    end, now = start + count * HOUR, start + 100 * HOUR
    resolved = {(2027, 1): rates.resolve_rate(2027, {2027: 0.5625}, 0.50)}
    args = (consumption(count, start), price_rows(count, start), start, end, now, OSLO, resolved)
    right = 48 * (1.25 - 0.50)
    rebuilt, use, corrected = spot.norgespris_to_use(right, *args)
    assert (use, corrected) == (True, True) and rebuilt[0] == pytest.approx(48 * (1.25 - 0.5625))
    assert spot.norgespris_to_use(right - 9.0, *args)[1:] == (False, False)
    assert spot.norgespris_to_use(None, *args)[1:] == (False, False)
    without_prices = (args[0], None, *args[2:])
    assert spot.norgespris_to_use(right, *without_prices) == (None, False, False)


def test_a_new_rate_from_elhub_is_used_when_amperium_agrees():
    start = dt.datetime(2028, 1, 10, tzinfo=OSLO).astimezone(UTC)             # a year this version does not know
    out = run_period(0.60, start=start, elhub={2028: 0.60})
    assert out["norgespris_sats"] == 0.60 and out["norgespris_kilde"] == "priser"


def test_elhub_and_amperium_together_overrule_a_regulation_rate_that_is_out_of_date():
    assert run_period(0.60, elhub={2027: 0.60})["norgespris_sats"] == 0.60
    out = run_period(0.60)                                                    # without Elhub: one against one
    assert out["norgespris_sats"] == 0.5625
    assert "norgespris_sats_avviker_hos_amperium" in out["warnings"]


def test_a_period_over_new_year_has_no_single_rate_and_says_so():
    out = run_period(0.5625, start=NEW_YEAR - 12 * HOUR)
    assert out["norgespris_sats"] is None
    assert "norgespris_sats_skifter_i_perioden" in out["warnings"]
