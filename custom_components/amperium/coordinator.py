"""DataUpdateCoordinator for Amperium."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AmperiumAuthError, AmperiumClient, AmperiumError, summarise_prices
from .charges import apply_cap, async_uncapped_hourly_charges, unknown_norgespris
from .const import (
    CONF_ACCESS_EXPIRES,
    CONF_ACCESS_TOKEN,
    CONF_DAY_END,
    CONF_DAY_START,
    CONF_REFRESH_EXPIRES,
    CONF_REFRESH_TOKEN,
    CONF_SCHEME,
    CONF_SITE_ID,
    DEFAULT_DAY_END,
    DEFAULT_DAY_START,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ELHUB_INTERVAL,
    ELHUB_RETRY_INTERVAL,
    EXTENDED_MIN_INTERVAL,
    EXTENDED_SCAN_INTERVAL,
    ISSUE_GRID_TARIFF,
    ISSUE_LOGIN_EXPIRING,
    ISSUE_NORGESPRIS_RATE,
    ISSUE_NORGESPRIS_RATE_CORRECTED,
    MISSING_HOURS_GRACE,
    MISSING_HOURS_LISTED,
    REAUTH_WARN_DAYS,
    SCHEME_NORGESPRIS,
)
from .derived import (
    capacity_peaks,
    changed_hours,
    complete_hours,
    current_price_bucket,
    days_until,
    local_month_bounds,
    missing_hours,
    summarise_charges,
    summarise_energy,
    summarise_grid,
)
from .grid_tariff import correct_charges
from .rates import amperium_disagrees, amperium_rates, async_fetch_elhub, month_of, resolve_rate
from .spot import (
    cap_split,
    kraft_from_prices,
    norgespris_to_use,
    spot_incl_vat,
    weighted_spot,
)
from .statistics import async_import_statistics

_LOGGER = logging.getLogger(__name__)


class AmperiumCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the Amperium API and persists refreshed tokens to the entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.entry = entry
        self._site_id = entry.data[CONF_SITE_ID]
        # Last month's hourly prices do not change, so they are fetched once per month.
        self._last_month_prices: tuple[Any, list[dict[str, Any]]] | None = None
        self._extended: dict[str, Any] = {}
        self._extended_at: datetime | None = None
        # The ``updated`` time Amperium gave when the hourly figures were last read.
        self._extended_updated: Any = None
        # (year, month) the extended values belong to; a new month starts empty
        # so last month's peaks and totals are not shown as this month's.
        self._extended_month: tuple[int, int] | None = None
        # Used to tell a real options change from a token-only entry update.
        self.options_snapshot = dict(entry.options)
        session = async_get_clientsession(hass)
        self.client = AmperiumClient(
            session,
            access_token=entry.data.get(CONF_ACCESS_TOKEN),
            refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
            on_tokens=self._persist_tokens,
            access_expires_at=entry.data.get(CONF_ACCESS_EXPIRES),
            refresh_expires_at=entry.data.get(CONF_REFRESH_EXPIRES),
        )
        self._expiry_warned = False
        # The Norgespris rates Elhub states ({year: kr/kWh}), and when to read its page next.
        self.elhub_rates: dict[int, float] = {}
        self._elhub_next: datetime | None = None
        # The live feed (when the option is on); set by the sensor platform, used by the
        # service amperium.koble_til_live.
        self.live_feed: Any = None
        # Hours without data last time we looked, to log when they are filled in.
        self._missing_prev: set[datetime] | None = None
        self._missing_month: datetime | None = None

    def _persist_tokens(self, tokens: dict[str, str | None]) -> None:
        """Store refreshed tokens (and their expiry) in the config entry at once.

        Done right when the refresh succeeds (not at the end of the update), so
        a restart or an error later in the update can never leave us holding an
        old token pair if Amperium rotates the refresh token.
        """
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_ACCESS_TOKEN: tokens["access_token"],
                CONF_REFRESH_TOKEN: tokens["refresh_token"],
                CONF_ACCESS_EXPIRES: tokens["access_expires_at"],
                CONF_REFRESH_EXPIRES: tokens["refresh_expires_at"],
            },
        )

    def _check_login_expiry(self) -> None:
        """Warn well before the refresh token expires and ask for a new login.

        Starts the re-login flow once the refresh token has less than
        REAUTH_WARN_DAYS left, and removes the warning after a fresh login.
        """
        remaining = days_until(self.client.refresh_expires_at, dt_util.utcnow())
        issue_id = f"{ISSUE_LOGIN_EXPIRING}_{self.entry.entry_id}"
        if remaining is None or remaining >= REAUTH_WARN_DAYS:
            self._expiry_warned = False
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LOGIN_EXPIRING,
            translation_placeholders={"days": str(max(0, int(remaining)))},
        )
        if not self._expiry_warned:
            self._expiry_warned = True
            self.entry.async_start_reauth(self.hass)

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data. Refreshed tokens are stored by ``_persist_tokens``."""
        # The month starts at local midnight (not 00:00 UTC), like the hourly data.
        _, month_start, _ = local_month_bounds(
            dt_util.utcnow().astimezone(dt_util.DEFAULT_TIME_ZONE)
        )
        try:
            data = await self.client.async_fetch(self._site_id, month_start)
        except AmperiumAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except AmperiumError as err:
            raise UpdateFailed(str(err)) from err

        data["scheme"] = self.entry.options.get(CONF_SCHEME)
        data["login_valid_until"] = dt_util.parse_datetime(
            self.client.refresh_expires_at or ""
        )
        # Amperium does not always send the refresh token's expiry, so also
        # expose when the current access token runs out and is renewed.
        data["login_renews_at"] = dt_util.parse_datetime(
            self.client.access_expires_at or ""
        )
        data.update(await self._async_fetch_prices())
        data.update(
            await self._async_fetch_extended(bool(data.get("is_producing")), data.get("updated"))
        )
        self._check_login_expiry()

        return data

    async def _async_update_elhub_rates(self, now: datetime) -> None:
        """Read the Norgespris rate from Elhub's page once a week; the last good answer is kept."""
        if self.entry.options.get(CONF_SCHEME) != SCHEME_NORGESPRIS:
            return
        if self._elhub_next is not None and now < self._elhub_next:
            return
        try:
            rates = await async_fetch_elhub(async_get_clientsession(self.hass))
        except Exception:  # Elhub is only a check; it must never stop the user's own figures
            _LOGGER.warning("Could not read the Norgespris rate from Elhub", exc_info=True)
            rates = {}
        self._elhub_next = now + timedelta(seconds=ELHUB_INTERVAL if rates else ELHUB_RETRY_INTERVAL)
        if rates:
            self.elhub_rates = rates

    def _check_norgespris_rate(self, resolved: dict[str, Any], corrected: bool) -> None:
        """A repair notice while Amperium uses another Norgespris rate than the one that applies.

        It says whether the figures shown are worked out again or are still Amperium's own.
        """
        issue_id = f"{ISSUE_NORGESPRIS_RATE}_{self.entry.entry_id}"
        if self.entry.options.get(CONF_SCHEME) != SCHEME_NORGESPRIS or not amperium_disagrees(resolved):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_NORGESPRIS_RATE_CORRECTED if corrected else ISSUE_NORGESPRIS_RATE,
            translation_placeholders={
                "year": str(resolved["aar"]),
                "rate": f"{resolved['sats']:.4f}",
                "amperium": f"{resolved['amperium']:.4f}",
            },
        )

    def _check_grid_tariff(self, checks: list[dict[str, Any] | None]) -> None:
        """A repair notice while Amperium works out this or last month's grid rent with old rates."""
        issue_id = f"{ISSUE_GRID_TARIFF}_{self.entry.entry_id}"
        old = next((c for c in checks if c and c["satser"] == "rettet"), None)
        if old is None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_GRID_TARIFF,
            translation_placeholders={"year": str(old["aar"]), "amperium_year": str(old["amperium_aar"])},
        )

    async def async_refresh_han_status(self, _now: datetime | None = None) -> None:
        """Read the HAN module's status between the main polls.

        Only online, signal and the newest data are kept; everything else waits for the
        main poll. Any failure is left to the main poll (including a login that is no
        longer valid), so this never raises and never marks anything unavailable.
        """
        if not self.data:
            return
        _, month_start, _ = local_month_bounds(
            dt_util.utcnow().astimezone(dt_util.DEFAULT_TIME_ZONE)
        )
        try:
            status = await self.client.async_fetch_han_status(self._site_id, month_start)
        except AmperiumError as err:
            _LOGGER.debug("Could not read the HAN status: %s", err)
            return
        if status.get("han_online") != self.data.get("han_online"):
            online = status.get("han_online")
            _LOGGER.info(
                "Amperium: the HAN module is now %s",
                "unknown" if online is None else ("online" if online else "offline"),
            )
        if all(self.data.get(key) == value for key, value in status.items()):
            return
        self.data.update(status)
        self.async_update_listeners()

    def _track_missing_hours(
        self, buckets: list[dict[str, Any]], month_start: datetime, now: datetime
    ) -> dict[str, Any]:
        """Which hours of this month Amperium has no data for, and a log line when that changes.

        Nothing is fetched extra: the whole month is read again every hour, so an hour that
        arrives late is picked up (and the statistics are rewritten) by the normal fetch.
        """
        missing = missing_hours(buckets, month_start, now, MISSING_HOURS_GRACE)
        current = set(missing)
        same_month = self._missing_month == month_start
        appeared, filled = changed_hours(self._missing_prev if same_month else None, current)
        self._missing_prev, self._missing_month = current, month_start
        if filled:
            _LOGGER.info(
                "Amperium: %d hour(s) that were missing in the hourly data have arrived "
                "(%s to %s)", len(filled), filled[0].isoformat(), filled[-1].isoformat(),
            )
        if appeared:
            _LOGGER.info(
                "Amperium: no hourly data for %d hour(s) (%s to %s); the month is read "
                "again every hour and they are filled in when Amperium has them",
                len(appeared), appeared[0].isoformat(), appeared[-1].isoformat(),
            )
        return {
            "hours_missing_month": len(missing),
            "hours_missing_list": [h.isoformat() for h in missing[-MISSING_HOURS_LISTED:]],
        }

    async def _async_fetch_prices(self) -> dict[str, Any]:
        """Fetch hourly prices for today and tomorrow (local days).

        Prices are an extra: a failure here must not make the main sensors
        unavailable, so errors are logged and the price data is left out.
        """
        today_start = dt_util.start_of_local_day()
        tomorrow_start = today_start + timedelta(days=1)
        day_after_start = tomorrow_start + timedelta(days=1)

        try:
            today = await self.client.async_get_prices(
                self._site_id, today_start, tomorrow_start
            )
        except AmperiumAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except AmperiumError as err:
            _LOGGER.debug("Could not fetch today's prices: %s", err)
            return {}

        result: dict[str, Any] = {
            "prices_today": today,
            **summarise_prices(today),
        }
        bucket = current_price_bucket(today, dt_util.utcnow())
        if bucket is not None:
            result["consumer_price_now"] = bucket.get("consumer")
            result["price_bucket_now"] = bucket

        # Tomorrow's prices are published around midday, so this may be empty.
        try:
            tomorrow = await self.client.async_get_prices(
                self._site_id, tomorrow_start, day_after_start
            )
        except AmperiumError as err:
            _LOGGER.debug("Could not fetch tomorrow's prices: %s", err)
            tomorrow = []
        result["prices_tomorrow"] = [b for b in tomorrow if b.get("spot") is not None]
        return result

    async def _async_month_prices(
        self, start: datetime, end: datetime, *, last_month: bool
    ) -> list[dict[str, Any]]:
        """The hourly prices of one month window (last month's are kept once they are fetched)."""
        if last_month and self._last_month_prices and self._last_month_prices[0] == start:
            return self._last_month_prices[1]
        prices = await self.client.async_get_prices(self._site_id, start, end)
        if last_month and prices:
            self._last_month_prices = (start, prices)
        return prices

    async def _async_month_charge_hours(
        self,
        site: int,
        start: datetime,
        end: datetime,
        energy_part: list[dict[str, Any]] | None,
        response: dict[str, Any],
        now: datetime,
        tz: Any,
    ) -> list[dict[str, Any]]:
        """The hourly charges of one month window, with Norgespris limited to the month's ceiling.

        Amperium cuts the Norgespris of one long request short at about 4 000 kWh, so a long month is
        asked for in pieces (see charges.py) and the invoice's ceiling is applied here. If the
        consumption or a piece cannot be fetched the ceiling cannot be applied: the Norgespris
        figures are then unknown, and the last good values stay.
        """
        if energy_part is None:
            return unknown_norgespris(response["energy"])
        try:
            hourly = await async_uncapped_hourly_charges(
                self.client, site, start, end, energy_part, response, now
            )
        except AmperiumAuthError:
            raise
        except AmperiumError as err:
            _LOGGER.debug("Could not fetch the hourly charges in pieces: %s", err)
            return unknown_norgespris(response["energy"])
        return apply_cap(hourly, energy_part, now, tz)

    async def _async_fetch_extended(
        self, producing: bool, updated: Any = None
    ) -> dict[str, Any]:
        """Fetch hourly consumption/charges and the Norgespris comparison.

        Heavier than the main poll, so it runs at most once per EXTENDED_SCAN_INTERVAL, or sooner
        (but not within EXTENDED_MIN_INTERVAL of the last time) when Amperium says there is new
        consumption data (``updated`` has changed). Everything here is an extra: errors are logged
        and the last good values are kept, so the main sensors keep working.

        This month's totals are taken from the same read as the hours (see the snapshot below), so
        they never disagree with each other.
        """
        now = dt_util.utcnow()
        if self._extended_at is not None:
            age = (now - self._extended_at).total_seconds()
            new_data = (
                updated is not None
                and updated != self._extended_updated
                and age >= EXTENDED_MIN_INTERVAL
            )
            if age < EXTENDED_SCAN_INTERVAL and not new_data:
                return self._extended

        tz = dt_util.DEFAULT_TIME_ZONE
        prev_start, this_start, _ = local_month_bounds(now.astimezone(tz))
        hour_now = now.replace(minute=0, second=0, microsecond=0)
        # Month-sized requests: previous month, then this month up to now.
        windows = [(prev_start, this_start), (this_start, hour_now)]
        client, site = self.client, self._site_id

        energy: list[dict[str, Any]] = []
        charges: list[dict[str, Any]] = []
        month_prices: dict[Any, list[dict[str, Any]]] = {}
        grid_responses: dict[str, dict[str, Any] | None] = {"": None, "_last_month": None}
        energy_ok = False
        this_month_ok = False
        # Where this month's figures end: the end of the last whole hour that has consumption. The
        # costs and the prices are read for exactly that window, so every figure of the month
        # (Kraft, Nettleie, Norgespris, kWh) covers the same hours.
        snapshot_end: datetime | None = None
        try:
            for start, end in windows:
                if end <= start:
                    continue
                energy_part: list[dict[str, Any]] | None = None
                try:
                    energy_part = await client.async_get_energy(site, start, end)
                    energy += energy_part
                    energy_ok = True
                    this_month_ok = this_month_ok or start == this_start
                    if start == this_start:
                        whole = [b for b in complete_hours(energy_part, now) if b["start"] >= this_start]
                        if whole:
                            snapshot_end = end = whole[-1]["end"]
                except AmperiumAuthError:
                    raise
                except AmperiumError as err:
                    _LOGGER.debug("Could not fetch hourly energy: %s", err)
                try:
                    response = await client.async_get_charges(site, start, end)
                    # The grid rent at the rates that apply, when Amperium still uses last year's.
                    response = correct_charges(response, start, end, tz)
                    charges += await self._async_month_charge_hours(
                        site, start, end, energy_part, response, now, tz
                    )
                    grid_responses["" if start == this_start else "_last_month"] = response
                except AmperiumAuthError:
                    raise
                except AmperiumError as err:
                    _LOGGER.debug("Could not fetch hourly charges: %s", err)
                try:
                    month_prices[start] = await self._async_month_prices(
                        start, end, last_month=start != this_start
                    )
                except AmperiumAuthError:
                    raise
                except AmperiumError as err:
                    _LOGGER.debug("Could not fetch the hourly prices: %s", err)
        except AmperiumAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err

        day_start = self.entry.options.get(CONF_DAY_START, DEFAULT_DAY_START)
        day_end = self.entry.options.get(CONF_DAY_END, DEFAULT_DAY_END)
        new: dict[str, Any] = {}
        new.update(summarise_energy(energy, now, tz, day_start, day_end))
        new.update(capacity_peaks(energy, now, tz))
        new.update(summarise_charges(charges, now, tz))
        if this_month_ok:
            this_month = [
                b for b in energy
                if isinstance(b.get("start"), datetime) and b["start"] >= this_start
            ]
            new.update(self._track_missing_hours(this_month, this_start, now))
        for suffix, response in grid_responses.items():
            new.update(summarise_grid(response, suffix))
        if grid_responses[""] is not None:
            self._check_grid_tariff([new.get("grid_check"), new.get("grid_check_last_month")])
        # The consumption-weighted spot price, and what lies above the Norgespris ceiling, from
        # the hourly prices of each month. Left out (the last good values stay) without prices.
        for suffix, (start, end) in (
            ("month", (this_start, snapshot_end or hour_now)),
            ("last_month", (prev_start, this_start)),
        ):
            prices = month_prices.get(start)
            if not prices or end <= start:
                continue
            new[f"spot_avg_{suffix}"] = weighted_spot(energy, prices, start, end, now)
            month_energy = [
                b for b in energy
                if isinstance(b.get("start"), datetime) and start <= b["start"] < end
            ]
            new[f"cap_detail_{suffix}"] = cap_split(month_energy, prices, now, tz)
        # Last month's Kraft (and Kraft + Nettleie) is rebuilt from the hourly prices when every
        # hour has consumption and a price: it equals Amperium's to the øre in the months checked,
        # but Amperium's answer for a month that holds the autumn clock change (25 October 2026)
        # came out about 7 kr too low. Amperium's own figure stays as an attribute.
        amperium_kraft = new.get("cost_energy_last_month")
        if amperium_kraft is not None:
            rebuilt = kraft_from_prices(
                energy, month_prices.get(prev_start), prev_start, this_start, now,
                new.get("fixed_total_last_month"),
            )
            new["kraft_last_month_amperium"] = amperium_kraft
            new["kraft_last_month_source"] = "amperium" if rebuilt is None else "priser"
            if rebuilt is not None:
                new["cost_energy_last_month"] = rebuilt[0]
                new["cost_last_month"] = rebuilt[0] + new["cost_grid_rent_last_month"]
        # The Norgespris compensation of a month is rebuilt from the prices in the same way: Amperium's
        # hourly figures leave out the hours around a clock change. It is only used when it is close to
        # Amperium's own (see spot.trusted_norgespris) and every hour has consumption and a price.
        # The rate per kWh is found from the regulation, Elhub and Amperium's own hours (see rates).
        # If Amperium has used another rate the user is told, and the compensation is worked out again
        # when it is sure which rate is the right one (see spot.norgespris_to_use).
        await self._async_update_elhub_rates(now)
        spot_hours = {h: p for part in month_prices.values() for h, p in spot_incl_vat(part).items()}
        from_amperium = amperium_rates(charges, spot_hours, tz)
        resolved = {
            month: resolve_rate(month[0], self.elhub_rates, from_amperium.get(month))
            for month in (month_of(prev_start, tz), month_of(this_start, tz))
        }
        new["norgespris_rate"] = resolved[month_of(this_start, tz)]
        corrected_this_month = False
        for suffix, (start, end) in (
            ("month", (this_start, snapshot_end or hour_now)),
            ("last_month", (prev_start, this_start)),
        ):
            amperium_np = new.get(f"norgespris_{suffix}")
            if amperium_np is None or end <= start:
                continue
            month = month_of(start, tz)
            rebuilt_np, use, corrected = norgespris_to_use(
                amperium_np, energy, month_prices.get(start), start, end, now, tz,
                {month: resolved[month]},
            )
            if suffix == "month":
                corrected_this_month = corrected
            new[f"norgespris_{suffix}_amperium"] = amperium_np
            new[f"norgespris_{suffix}_source"] = "priser" if use else "amperium"
            if use:
                new[f"norgespris_{suffix}"] = rebuilt_np[0]
        self._check_norgespris_rate(new["norgespris_rate"], corrected_this_month)
        # This month's totals from the same read as the hours. /api/sites gives them every 15 minutes
        # but as of a different moment than the hourly figures, so Kraft, Nettleie and Norgespris
        # could disagree by an hour's worth. Here they all cover [the 1st, snapshot_end), exactly
        # what amperium.hent_periode gives for that period. Without the snapshot (no whole hour yet,
        # or the read failed) the /api/sites figures stay.
        response = grid_responses[""]
        if snapshot_end is not None and response and response.get("grid"):
            outer, grid_total = response.get("outer_total"), response["grid"].get("total")
            if outer is not None and grid_total is not None:
                from_amperium = float(outer) - float(grid_total)
                rebuilt_month = kraft_from_prices(
                    energy, month_prices.get(this_start), this_start, snapshot_end, now,
                    response.get("fixed_total"),
                )
                kraft = from_amperium if rebuilt_month is None else rebuilt_month[0]
                new["cost_energy"] = kraft
                new["cost_grid_rent"] = float(grid_total)
                new["cost_total"] = kraft + float(grid_total)
                new["energy_month"] = sum(
                    b["import"] for b in complete_hours(energy, now)
                    if this_start <= b["start"] < snapshot_end
                )
                new["month_until"] = snapshot_end
                new["month_kraft_amperium"] = from_amperium
                new["month_kraft_source"] = "amperium" if rebuilt_month is None else "priser"
        # The billing split of day/night kWh comes straight from Amperium
        # (gridRent); prefer it over our own hour-of-day classification.
        for api_key, own_key in (
            ("grid_energy_day_kwh", "energy_day_month"),
            ("grid_energy_night_kwh", "energy_night_month"),
        ):
            if new.get(api_key) is not None:
                new[own_key] = new[api_key]

        try:
            await async_import_statistics(
                self.hass, site, energy, charges, producing, now
            )
        except Exception:  # statistics are optional; logged with the traceback
            _LOGGER.warning("Could not import statistics", exc_info=True)

        local_now = now.astimezone(tz)
        month = (local_now.year, local_now.month)
        if month != self._extended_month:
            self._extended = {}
            self._extended_month = month
        self._extended.update(new)
        if energy_ok:
            self._extended_at = now
            self._extended_updated = updated
        return self._extended
