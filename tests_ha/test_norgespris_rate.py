"""The Norgespris rate in a real Home Assistant: the change of year, Elhub, and the repair notice."""
from __future__ import annotations

import datetime as dt

import fake_api
import pytest
from fake_api import NOW, OCT_START
from ha_helpers import advance, entity_id, make_entry, setup_entry, value
from homeassistant.helpers import issue_registry as ir

from custom_components.amperium.const import DOMAIN

UTC = dt.timezone.utc


def attrs(hass, entry, key):
    return hass.states.get(entity_id(hass, entry, key)).attributes


def notice(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"norgespris_rate_{entry.entry_id}")


async def test_the_sensor_shows_the_rate_and_that_the_sources_agree(hass, api):
    api.elhub_rates = {2026: 0.50, 2027: 0.5625}
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    assert float(value(hass, entry, "norgespris_rate")) == 0.50
    found = attrs(hass, entry, "norgespris_rate")
    assert (found["aar"], found["kilde"], found["enige"]) == (2026, "forskrift", True)
    assert (found["forskrift"], found["elhub"], found["amperium"]) == (0.50, 0.50, 0.50)
    assert notice(hass, entry) is None


async def test_after_new_year_january_gets_the_new_rate_and_december_keeps_the_old(hass, api, freezer, monkeypatch):
    now = dt.datetime(2027, 1, 2, 11, 30, tzinfo=UTC)
    monkeypatch.setattr(fake_api, "NOW", now)
    freezer.move_to(now)
    api.elhub_rates = {2026: 0.50, 2027: 0.5625}
    api.oct_hourly_kwh = 1.0
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    assert float(value(hass, entry, "norgespris_rate")) == 0.5625
    assert notice(hass, entry) is None

    def expected(first, last, rate):
        return sum(fake_api.spot_incl(h) - rate for h in fake_api.hours_between(first, last))

    december, january = (dt.datetime(2026, 11, 30, 23, tzinfo=UTC), dt.datetime(2026, 12, 31, 23, tzinfo=UTC))
    until = now.replace(minute=0)
    for key, amount in (
        ("norgespris_month", expected(january, until, 0.5625)),
        ("norgespris_last_month", expected(december, january, 0.50)),
    ):
        assert float(value(hass, entry, key)) == pytest.approx(amount, abs=0.01), key
        assert attrs(hass, entry, key)["kilde"] == "priser"


async def test_an_amperium_on_another_rate_gives_a_notice_until_it_is_right(hass, api, freezer):
    api.rate_by_year = {2026: 0.45}
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    found = notice(hass, entry)
    assert found is not None
    assert found.translation_placeholders == {"year": "2026", "rate": "0.5000", "amperium": "0.4500"}
    assert float(value(hass, entry, "norgespris_rate")) == 0.50
    assert attrs(hass, entry, "norgespris_rate")["enige"] is False
    assert attrs(hass, entry, "norgespris_month")["kilde"] == "amperium"      # its figure is kept, not mixed

    api.rate_by_year = {2026: 0.50}
    await advance(hass, freezer, dt.timedelta(minutes=61))
    assert notice(hass, entry) is None
    assert attrs(hass, entry, "norgespris_month")["kilde"] == "priser"


async def test_a_customer_on_straumstotte_gets_no_notice_and_elhub_is_not_asked(hass, api):
    api.rate_by_year = {2026: 0.45}
    entry = await setup_entry(hass, make_entry(scheme="subsidy"))
    assert notice(hass, entry) is None and api.elhub_reads == 0


async def test_elhub_is_read_once_a_week_and_the_next_day_after_a_failure(hass, api, freezer):
    await setup_entry(hass, make_entry(scheme="norgespris"))                   # no answer from Elhub
    assert api.elhub_reads == 1
    await advance(hass, freezer, dt.timedelta(hours=2))
    assert api.elhub_reads == 1
    api.elhub_rates = {2026: 0.50}
    await advance(hass, freezer, dt.timedelta(hours=23))
    assert api.elhub_reads == 2
    await advance(hass, freezer, dt.timedelta(days=6))
    assert api.elhub_reads == 2
    await advance(hass, freezer, dt.timedelta(days=2))
    assert api.elhub_reads == 3


async def test_hent_periode_uses_the_rate_from_elhub(hass, api):
    """The rate is changed during the year: Elhub and Amperium have the new one, this version has not."""
    api.elhub_rates = {2026: 0.60}
    api.rate_by_year = {2026: 0.60}
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    out = await hass.services.async_call(
        DOMAIN, "hent_periode",
        {"fra": OCT_START.strftime("%Y-%m-%dT%H:%M:%SZ"),
         "til": NOW.replace(minute=0).strftime("%Y-%m-%dT%H:%M:%SZ")},
        blocking=True, return_response=True,
    )
    assert out["norgespris_sats"] == 0.60 and out["norgespris_kilde"] == "priser"
    assert float(value(hass, entry, "norgespris_rate")) == 0.60
    assert attrs(hass, entry, "norgespris_rate")["kilde"] == "elhub"
    assert notice(hass, entry) is None


async def test_an_unexpected_error_from_elhub_does_not_stop_the_integration(hass, api):
    api.elhub_error = RuntimeError("something new")
    entry = await setup_entry(hass, make_entry(scheme="norgespris"))
    assert float(value(hass, entry, "norgespris_rate")) == 0.50
    assert float(value(hass, entry, "norgespris_month")) > 0
    assert attrs(hass, entry, "norgespris_rate")["elhub"] is None
