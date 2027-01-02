"""January 2027 in a real Home Assistant, with an Amperium that still uses the 2026 rates."""
from __future__ import annotations

import datetime as dt

import fake_api
import pytest
from ha_helpers import advance, entity_id, make_entry, setup_entry, value
from homeassistant.helpers import issue_registry as ir

from custom_components.amperium.const import DOMAIN
from custom_components.amperium.grid_tariff import TARIFFS

UTC = dt.timezone.utc
NEW_YEAR = dt.datetime(2026, 12, 31, 23, tzinfo=UTC)
NOW = dt.datetime(2027, 1, 2, 11, 30, tzinfo=UTC)
HOURS = 36                                              # 1 January 00:00 to 2 January 12:00 in Norway
DAY_KWH, NIGHT_KWH = 22 * 2.0, 14 * 2.0                 # 06-22 on the 1st and 06-12 on the 2nd; the rest is night
RIGHT = 515 + DAY_KWH * 0.4865 + NIGHT_KWH * 0.42775
AMPERIUM = 400 + DAY_KWH * 0.54538 + NIGHT_KWH * 0.47663


@pytest.fixture(autouse=True)
def january(api, freezer, monkeypatch):
    monkeypatch.setattr(fake_api, "NOW", NOW)
    freezer.move_to(NOW)
    api.grid_tariff = TARIFFS[2026]
    api.elhub_rates = {2026: 0.50, 2027: 0.5625}
    api.rate_by_year = {2026: 0.50, 2027: 0.50}


def attrs(hass, entry, key):
    return hass.states.get(entity_id(hass, entry, key)).attributes


def number(hass, entry, key):
    return float(value(hass, entry, key))


def notice(hass, entry, kind):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}")


def expected_norgespris(rate):
    return sum(2.0 * (fake_api.spot_incl(h) - rate) for h in fake_api.hours_between(NEW_YEAR, NOW.replace(minute=0)))


async def test_the_sensors_show_the_right_grid_rent_and_norgespris(hass, api):
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    assert number(hass, entry, "grid_gross_month") == pytest.approx(RIGHT, abs=0.006)
    assert number(hass, entry, "cost_grid_rent") == pytest.approx(RIGHT - 40, abs=0.006)
    assert number(hass, entry, "capacity_amount") == 515
    assert number(hass, entry, "norgespris_month") == pytest.approx(expected_norgespris(0.5625), abs=0.006)
    kraft = number(hass, entry, "cost_energy")
    total = kraft + RIGHT - expected_norgespris(0.5625)
    assert number(hass, entry, "net_cost_month") == pytest.approx(total, abs=0.02)
    assert number(hass, entry, "avg_price_month") == pytest.approx(total / (HOURS * 2), abs=2e-4)

    found = attrs(hass, entry, "grid_gross_month")
    assert (found["kilde"], found["satser"]) == ("satser", "rettet")
    assert found["fra_amperium"] == pytest.approx(AMPERIUM, abs=0.006)
    assert found["capacity_charge"] == 515
    assert found["energy_day"] == pytest.approx(DAY_KWH * 0.3825)
    assert attrs(hass, entry, "capacity_avg_kw")["next_tier_amount"] == 750
    found = attrs(hass, entry, "norgespris_month")
    assert found["kilde"] == "priser" and found["fra_amperium"] == pytest.approx(expected_norgespris(0.50), abs=0.006)


async def test_the_sensors_and_hent_periode_give_the_same(hass, api):
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    out = await hass.services.async_call(
        DOMAIN, "hent_periode", {"fra": "2027-01-01", "til": "2027-01-02 12:00:00"},
        blocking=True, return_response=True,
    )
    for field, key in (("grid_before_support", "grid_gross_month"), ("capacity_charge", "capacity_amount"),
                       ("norgespris_compensation", "norgespris_month"), ("energy_gross", "cost_energy"),
                       ("house_cost_norgespris", "net_cost_month")):
        assert out[field] == pytest.approx(number(hass, entry, key), abs=0.011), field
    assert {"nettleie_rettet_til_riktige_satser", "norgespris_rettet_til_riktig_sats"} <= set(out["warnings"])


async def test_notices_stay_until_amperium_has_changed_its_rates(hass, api, freezer):
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    grid, rate = notice(hass, entry, "grid_tariff"), notice(hass, entry, "norgespris_rate")
    assert grid.translation_placeholders == {"year": "2027", "amperium_year": "2026"}
    assert rate.translation_key == "norgespris_rate_corrected"
    shown = value(hass, entry, "grid_gross_month"), value(hass, entry, "norgespris_month")

    api.grid_tariff = TARIFFS[2027]
    api.rate_by_year = {2026: 0.50, 2027: 0.5625}
    api.missing_hours = {NOW.replace(minute=0)}           # no new hour, so only the rates have changed
    await advance(hass, freezer, dt.timedelta(minutes=61))
    assert notice(hass, entry, "grid_tariff") is None and notice(hass, entry, "norgespris_rate") is None
    found = attrs(hass, entry, "grid_gross_month")
    assert (found["kilde"], found["satser"]) == ("amperium", "like")
    # The same hours, now with Amperium's own right rates: the figures do not jump.
    assert (value(hass, entry, "grid_gross_month"), value(hass, entry, "norgespris_month")) == shown


async def test_a_customer_on_straumstotte_gets_the_right_grid_rent_too(hass, api):
    entry = await setup_entry(hass, make_entry(scheme="subsidy"))
    assert number(hass, entry, "grid_gross_month") == pytest.approx(RIGHT, abs=0.006)
    assert number(hass, entry, "net_cost_month") == pytest.approx(
        number(hass, entry, "cost_energy") + RIGHT - 40, abs=0.02)
    assert notice(hass, entry, "grid_tariff") is not None
    assert notice(hass, entry, "norgespris_rate") is None


async def test_rates_that_are_not_recognised_are_shown_as_amperium_gives_them(hass, api):
    api.grid_tariff = None                              # nobody's rates
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    assert number(hass, entry, "grid_gross_month") == 160.0 and number(hass, entry, "capacity_amount") == 400
    found = attrs(hass, entry, "grid_gross_month")
    assert (found["kilde"], found["satser"], found["fra_amperium"]) == ("amperium", "ukjent", 160.0)
    assert notice(hass, entry, "grid_tariff") is None
