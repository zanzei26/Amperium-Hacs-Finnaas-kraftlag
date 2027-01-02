"""The grid rent worked out with the rates that apply, when Amperium still uses last year's."""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from conftest import derived, grid_tariff, period
from helpers import OSLO

UTC = dt.timezone.utc
JAN = dt.datetime(2026, 12, 31, 23, tzinfo=UTC)          # 1 January 2027 00:00 in Norway
DEC = dt.datetime(2026, 11, 30, 23, tzinfo=UTC)
NOON = JAN + dt.timedelta(hours=36)
OLD, NEW = grid_tariff.TARIFFS[2026], grid_tariff.TARIFFS[2027]


def charges(tariff, *, day_kwh=70.0, night_kwh=30.0, basis=6.5, subsidy=90.0, **change):
    """What Amperium answers for invented consumption, worked out with ``tariff``."""
    rates = {"day": tariff.day, "night": tariff.night, "fee": tariff.electricity_fee, "enova": tariff.enova,
             "capacity": dict(tariff.capacity), **change}
    tiers = sorted(rates["capacity"])
    own = max(t for t in tiers if t <= basis)
    after = tiers[tiers.index(own) + 1] if own != tiers[-1] else 1.8e308
    parts = {"energy_day": rates["day"] * day_kwh, "energy_night": rates["night"] * night_kwh,
             "electricity_fee": rates["fee"] * (day_kwh + night_kwh),
             "enova_fee": rates["enova"] * (day_kwh + night_kwh),
             "capacity_amount": rates["capacity"][own]}
    before = sum(parts.values())
    return {
        "energy": [], "fixed_total": 25.0, "outer_total": 500.0 + before - subsidy,
        "grid": {"total": before - subsidy, "compensation": subsidy, "sales_tax": before * 0.2,
                 "capacity_avg_kw": basis, "capacity_min_kw": own, "capacity_max_kw": after,
                 "energy_day_kwh": day_kwh, "energy_night_kwh": night_kwh, "membership_discount": 0.0, **parts},
        "capacity_intervals": [{"min": t, "max": None, "amount": rates["capacity"][t]} for t in tiers],
    }


def before(answer):
    return answer["grid"]["total"] + abs(answer["grid"]["compensation"])


# --- the rates themselves ------------------------------------------------------------------------
def test_the_2027_rates_are_those_of_the_tariff_sheet():
    assert (NEW.day, NEW.night, NEW.electricity_fee, NEW.enova) == (0.3825, 0.32375, 0.0915, 0.0125)
    assert NEW.day + NEW.electricity_fee + NEW.enova == pytest.approx(0.4865)     # printed in the sheet
    assert dict(NEW.capacity) == {0: 230, 2: 360, 5: 515, 10: 750, 15: 980, 20: 1250,
                                  25: 2000, 50: 3250, 75: 4375, 100: 6250}


def test_every_year_has_the_same_tiers():
    assert {tuple(f for f, _ in t.capacity) for t in grid_tariff.TARIFFS.values()} == {
        (0, 2, 5, 10, 15, 20, 25, 50, 75, 100)}


# --- Amperium on last year's rates ---------------------------------------------------------------
@pytest.mark.parametrize("basis", [1.0, 4.19, 7.58, 12.0, 110.0])
def test_old_rates_are_worked_out_again_to_what_the_new_ones_give(basis):
    given, right = charges(OLD, basis=basis), charges(NEW, basis=basis)
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    for key, amount in right["grid"].items():
        assert out["grid"][key] == pytest.approx(amount), key
    assert out["outer_total"] == pytest.approx(right["outer_total"])              # Kraft is left alone
    assert out["capacity_intervals"] == right["capacity_intervals"]
    check = out["grid_check"]
    assert (check["satser"], check["kilde"], check["aar"], check["amperium_aar"]) == ("rettet", "satser", 2027, 2026)
    assert check["fra_amperium"] == pytest.approx(before(given))


def test_the_answer_from_amperium_is_not_changed_in_place():
    given = charges(OLD)
    copy = {**given, "grid": dict(given["grid"]), "capacity_intervals": [dict(i) for i in given["capacity_intervals"]]}
    grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert given == copy


def test_only_the_parts_that_are_old_are_worked_out_again():
    """Amperium may change the tax first and the grid company's own rates later."""
    given = charges(OLD, fee=NEW.electricity_fee)
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert before(out) == pytest.approx(before(charges(NEW)))
    assert out["grid"]["electricity_fee"] == given["grid"]["electricity_fee"]
    given = charges(OLD, capacity=dict(NEW.capacity))
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert before(out) == pytest.approx(before(charges(NEW)))


def test_night_only_consumption_is_worked_out_too():
    out = grid_tariff.correct_charges(charges(OLD, day_kwh=0.0, night_kwh=12.0), JAN, NOON, OSLO)
    assert before(out) == pytest.approx(before(charges(NEW, day_kwh=0.0, night_kwh=12.0)))


# --- when nothing is to be changed ---------------------------------------------------------------
def same_figures(out, given):
    return {k: v for k, v in out.items() if k != "grid_check"} == given


def test_an_amperium_on_the_right_rates_is_left_alone():
    given = charges(NEW)
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert same_figures(out, given)
    assert (out["grid_check"]["satser"], out["grid_check"]["kilde"]) == ("like", "amperium")


def test_december_keeps_the_2026_rates_also_when_it_is_read_in_january():
    given = charges(OLD)
    out = grid_tariff.correct_charges(given, DEC, JAN, OSLO)
    assert same_figures(out, given) and out["grid_check"]["satser"] == "like"


@pytest.mark.parametrize("change", [
    {"day": 0.41}, {"night": 0.30}, {"fee": 0.10}, {"enova": 0.02}, {"enova": 0.0},
    {"capacity": {**dict(OLD.capacity), 5: 410}},                 # the month's own tier
    {"capacity": {**dict(OLD.capacity), 50: 3100}},               # another tier in the table
])
def test_rates_that_are_not_recognised_are_never_touched(change):
    """Another grid company, a business customer, or a change we do not know: Amperium's figures stay."""
    given = charges(OLD, **change)
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert same_figures(out, given)
    assert (out["grid_check"]["satser"], out["grid_check"]["kilde"]) == ("ukjent", "amperium")


def test_the_months_own_tier_must_be_recognised_by_itself():
    """Also when the table Amperium lists is last year's, or when it lists none."""
    given = charges(OLD)
    given["grid"]["capacity_amount"] += 30
    given["grid"]["total"] += 30
    for intervals in (given["capacity_intervals"], []):
        answer = {**given, "capacity_intervals": intervals}
        out = grid_tariff.correct_charges(answer, JAN, NOON, OSLO)
        assert same_figures(out, answer) and out["grid_check"]["satser"] == "ukjent"


def test_no_list_of_tiers_is_fine_when_the_own_tier_is_recognised():
    out = grid_tariff.correct_charges({**charges(OLD), "capacity_intervals": []}, JAN, NOON, OSLO)
    assert before(out) == pytest.approx(before(charges(NEW))) and out["capacity_intervals"] == []


@pytest.mark.parametrize("key", ["energy_day", "energy_night", "electricity_fee", "enova_fee", "capacity_amount",
                                 "capacity_min_kw", "energy_day_kwh", "energy_night_kwh", "total", "compensation"])
def test_a_missing_figure_means_no_correction(key):
    given = charges(OLD)
    given["grid"][key] = None
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert same_figures(out, given) and out["grid_check"]["satser"] == "ukjent"


def test_parts_that_do_not_add_up_to_amperiums_total_mean_no_correction():
    given = charges(OLD)
    given["grid"]["total"] += 12.0                                # a charge we do not know of
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert same_figures(out, given) and out["grid_check"]["satser"] == "ukjent"


def test_a_membership_discount_is_kept():
    given = charges(OLD)
    given["grid"]["total"] -= 20.0
    given["outer_total"] -= 20.0
    given["grid"]["membership_discount"] = 20.0
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert before(out) == pytest.approx(before(charges(NEW)) - 20.0)


def test_a_year_without_a_table_is_left_alone():
    given = charges(NEW)
    start = dt.datetime(2027, 12, 31, 23, tzinfo=UTC)
    out = grid_tariff.correct_charges(given, start, start + dt.timedelta(hours=5), OSLO)
    assert same_figures(out, given) and out["grid_check"]["satser"] is None


def test_a_period_over_new_year_is_left_alone_and_says_why():
    """Amperium gives one sum for the whole period, so it cannot be split between two sets of rates."""
    given = charges(OLD)
    out = grid_tariff.correct_charges(given, DEC, NOON, OSLO)
    assert same_figures(out, given)
    assert out["grid_check"]["satser"] is None and out["grid_check"]["over_arsskifte"] is True


@pytest.mark.parametrize("given", [None, {}, {"grid": None, "energy": []}])
def test_an_answer_without_grid_rent_is_passed_on(given):
    assert grid_tariff.correct_charges(given, JAN, NOON, OSLO) == given


def test_no_outer_total_or_vat_is_not_made_up():
    given = charges(OLD)
    given["outer_total"] = given["grid"]["sales_tax"] = None
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert out["outer_total"] is None and out["grid"]["sales_tax"] is None
    assert before(out) == pytest.approx(before(charges(NEW)))


def test_the_first_hours_of_january_2027_as_amperium_gave_them():
    """Consumption and tier are invented, the rates Amperium used are the real ones from 1 January 2027."""
    given = charges(OLD, day_kwh=8.0, night_kwh=20.0, basis=4.0)
    assert given["grid"]["energy_day"] == pytest.approx(3.55)                     # 44.375 øre
    out = grid_tariff.correct_charges(given, JAN, NOON, OSLO)
    assert before(out) == pytest.approx(360 + 8 * 0.4865 + 20 * 0.42775)


# --- hent_periode --------------------------------------------------------------------------------
def run_period(answer, start=JAN, hours=36):
    class Client:
        async def async_get_energy(self, _site, first, _last):
            return [{"start": start + dt.timedelta(hours=i), "end": start + dt.timedelta(hours=i + 1),
                     "import": 100 / hours, "export": 0.0} for i in range(hours)] if first == start else []

        async def async_get_charges(self, _site, _first, _last):
            return answer

        async def async_get_prices(self, _site, _first, _last):
            return []

    end = start + dt.timedelta(hours=hours)
    return asyncio.run(period.async_period_summary(Client(), 1, start, end, OSLO, "subsidy", now=end))


def test_hent_periode_gives_the_right_grid_rent_and_keeps_amperiums():
    given = charges(OLD)
    out, right = run_period(given), run_period(charges(NEW))
    for key in ("grid_before_support", "grid_after_support", "capacity_charge", "subsidy_applied", "energy_gross",
                "grid_before_support_excl_capacity", "house_cost_subsidy", "price_per_kwh_subsidy"):
        assert out[key] == pytest.approx(right[key]), key
    assert out["capacity_charge"] == 515
    assert (out["nettleie_kilde"], out["nettleie_satser"]) == ("satser", "rettet")
    assert out["grid_before_support_amperium"] == pytest.approx(before(given), abs=0.005)
    assert "nettleie_rettet_til_riktige_satser" in out["warnings"]
    assert (right["nettleie_kilde"], right["nettleie_satser"]) == ("amperium", "like")
    assert not any("nettleie" in w for w in right["warnings"])


def test_hent_periode_over_new_year_says_that_the_rates_change():
    out = run_period(charges(OLD), start=DEC, hours=800)
    assert out["nettleie_kilde"] == "amperium" and out["nettleie_satser"] is None
    assert "nettleie_satser_skifter_i_perioden" in out["warnings"]


def test_the_next_tier_follows_the_right_table():
    out = derived.summarise_grid(grid_tariff.correct_charges(charges(OLD), JAN, NOON, OSLO))
    details = out["capacity_details"]
    assert (details["tier_amount"], details["next_tier_amount"], details["extra_cost_next_tier"]) == (515, 750, 235)
    assert out["grid_check"]["satser"] == "rettet"
