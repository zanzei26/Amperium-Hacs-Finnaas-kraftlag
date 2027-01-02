"""Constants for the Amperium integration."""
from __future__ import annotations

DOMAIN = "amperium"

# Base URL for the Amperium cloud API (used by the Finnås Kraftlag app "Kraftlaget").
BASE_URL = "https://api.amperium.cloud"

# Static application key sent as the `api-key` header on every request.
# This is the public app identifier, the same for all users of the Amperium
# app – it is not a personal secret. It is required in addition to the
# per-user OTP access token.
API_KEY = "pu8egmI9SwiQ7vmnrJ49OyF01s2JAZa4MA640HzsXSs="

# The official Android app (2.3.0, versionCode 34) identifies itself with the
# header `User-Agent: AmperiumApp/<versionName> (+<platform> ...)`. The server
# can reject unsupported app versions ("Upgrade required"), so we send the
# same product/version. Bump APP_VERSION if Amperium starts rejecting it.
APP_NAME = "AmperiumApp"
APP_VERSION = "2.3.0"
USER_AGENT = f"{APP_NAME}/{APP_VERSION} (+Home Assistant integration)"
ACCEPT_LANGUAGE = "nb-NO"

# Config entry data keys
CONF_PHONE = "phone"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
# When the tokens expire, as reported by Amperium (ISO-8601 strings). The access
# token lasts 5 days, the refresh token 1 year (seen in a real token response).
CONF_ACCESS_EXPIRES = "access_expires_at"
CONF_REFRESH_EXPIRES = "refresh_expires_at"
# Ask for a new login this many days before the refresh token expires.
REAUTH_WARN_DAYS = 30
ISSUE_LOGIN_EXPIRING = "login_expiring"
# ... and this one while Amperium works out Norgespris with another rate than the one that applies.
ISSUE_NORGESPRIS_RATE = "norgespris_rate"
# The same notice when the figures have been worked out again with the right rate.
ISSUE_NORGESPRIS_RATE_CORRECTED = "norgespris_rate_corrected"
# Shown while Amperium works out the grid rent with last year's rates (the figures are worked out again).
ISSUE_GRID_TARIFF = "grid_tariff"
CONF_SITE_ID = "site_id"
CONF_SITE_NAME = "site_name"

# How often to poll the API (seconds). The HAN meter data updates hourly.
DEFAULT_SCAN_INTERVAL = 900

# Which compensation scheme the customer is on: Norgespris or the regular
# electricity subsidy (straumstotte). Decides which amount the net cost uses.
# No default: it is asked for at setup and can be changed in the options.
CONF_SCHEME = "scheme"
SCHEME_NORGESPRIS = "norgespris"
SCHEME_SUBSIDY = "subsidy"
SCHEMES = [SCHEME_NORGESPRIS, SCHEME_SUBSIDY]

# Optional existing Home Assistant power sensor (e.g. Tibber Pulse/Watty) for
# live power and the running hourly average. Must measure the whole house for
# the capacity charge to make sense; a charger like Easee does not.
CONF_POWER_ENTITY = "power_entity"

# Whether the customer has a Dobbe module (the HAN sensor that sends the meter
# readings to Amperium). If so, live power can be read from Amperium's own AMQP
# feed, the same one the app's live power view uses. Asked at setup and in the
# options; off by default. Needs the "aio-pika" library, which is installed the
# first time it is switched on.
CONF_HAS_DOBBE = "has_dobbe"
# Installed the first time the live feed is switched on. Version 9.6 and 10.2 both have the calls
# the feed uses (checked by signature, not against a real broker); a later major version has not
# been looked at, so it is not allowed until someone has.
LIVE_REQUIREMENTS = ["aio-pika>=9.0.0,<11"]
# Observation ids on the feed (from the app): active power import / export.
LIVE_OBS_IMPORT = 101
LIVE_OBS_EXPORT = 102
# Lifetime asked for on the subscription (the app asks for 300 s).
LIVE_FEED_TTL_SECONDS = 300
# A live reading older than this is not shown as "now".
LIVE_MAX_AGE_SECONDS = 120
# With no reading for this long the live sensor becomes unavailable (not just unknown),
# so a monitoring rule in Home Assistant can see that the feed is down.
LIVE_DOWN_AFTER_SECONDS = 900

# How often the HAN module's status (online, signal, newest data) is read between the main
# polls. The main poll runs every DEFAULT_SCAN_INTERVAL.
HAN_STATUS_INTERVAL = 300
# Hours at the end of the month are not counted as missing until they are this old, because
# Amperium publishes an hour a few minutes after it ends (and a module that is offline
# delivers late).
MISSING_HOURS_GRACE = 2
# At most this many missing hours are listed as an attribute.
MISSING_HOURS_LISTED = 48

# Hours (local time) counted as "day" for the day/night consumption split.
# Configurable in the integration options. Weekends are not treated specially.
CONF_DAY_START = "day_start"
CONF_DAY_END = "day_end"
DEFAULT_DAY_START = 6
DEFAULT_DAY_END = 22

# Extended data (hourly consumption/charges, support comparison) is heavier,
# so it is fetched less often than the main data.
EXTENDED_SCAN_INTERVAL = 3600
# New consumption data from Amperium (``updated`` changed) makes the hourly read run sooner, but not
# more often than this (seconds).
EXTENDED_MIN_INTERVAL = 600
# How often (seconds) Elhub's page is read for the Norgespris rate: the rate changes once a year.
# After a failed read it is tried again the next day.
ELHUB_INTERVAL = 7 * 24 * 3600
ELHUB_RETRY_INTERVAL = 24 * 3600

# Default request timeout (seconds)
REQUEST_TIMEOUT = 30
