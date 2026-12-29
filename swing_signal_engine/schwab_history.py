"""Read Schwab price history using a caller-supplied access token."""
import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import httpx

HISTORY_URL = "https://api.schwabapi.com/marketdata/v1/pricehistory"
AUTH_REQUIRED = "Authentication required"
ACCESS_DENIED = "Access denied"
RATE_LIMITED = "Rate limited"
MISSING_CANDLES = "Missing candles"
STALE_DATA = "Stale data"
rate_limit_until = 0.0
_history_scope = ContextVar("history_scope", default=(None, None))


class MarketDataError(Exception):
    def __init__(self, status, detail=None):
        self.status = status
        super().__init__(f"{status} ({detail})" if detail else status)


@dataclass(frozen=True)
class Authorization:
    value: str = field(repr=False)
    generation: tuple[float, float]

    def newer_than(self, previous):
        return self.value != previous.value and self.generation > previous.generation


def retry_after(response):
    value = response.headers.get("Retry-After", "")
    if value.isascii() and value.isdecimal() and len(value) <= 9:
        seconds = int(value)
        return float(seconds), f"retry after {seconds} seconds"
    try:
        stamp = parsedate_to_datetime(value)
        if stamp.utcoffset() is not None:
            seconds = max(0.0, (stamp - datetime.now(timezone.utc)).total_seconds())
            return seconds, f"retry after {stamp.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S UTC}"
    except (ValueError, TypeError, OverflowError):
        pass
    return 0.0, None


def check_status(response):
    global rate_limit_until
    if response.status_code == 401:
        raise MarketDataError(AUTH_REQUIRED)
    if response.status_code == 403:
        raise MarketDataError(ACCESS_DENIED)
    if response.status_code == 429:
        seconds, detail = retry_after(response)
        rate_limit_until = max(rate_limit_until, monotonic() + seconds)
        raise MarketDataError(RATE_LIMITED, detail)
    if not response.is_success:
        raise MarketDataError("Provider unavailable", f"HTTP {response.status_code}")


def shared_authorization():
    if os.environ.get("PLUTO_ENABLE_SCHWAB_HISTORY") != "1":
        raise MarketDataError(ACCESS_DENIED, "live history requires explicit opt-in")
    token = os.environ.get("PLUTO_SCHWAB_ACCESS_TOKEN", "").strip()
    try:
        expiry = float(os.environ["PLUTO_SCHWAB_ACCESS_EXPIRES_AT"])
        if not math.isfinite(expiry) or expiry <= datetime.now(timezone.utc).timestamp() + 15:
            raise ValueError
    except (KeyError, ValueError):
        raise MarketDataError(AUTH_REQUIRED, "supply an unexpired access token and its Unix expiry") from None
    if not token or any(character.isspace() for character in token):
        raise MarketDataError(AUTH_REQUIRED, "supply a Schwab access token")
    return Authorization(token, (0, expiry))


@contextmanager
def dashboard_history(pacer, idle_check=None):
    scope = _history_scope.set((pacer, idle_check))
    try:
        yield
    finally:
        _history_scope.reset(scope)


def history_payloads(symbol, now):
    remaining = rate_limit_until - monotonic()
    if remaining > 0:
        raise MarketDataError(RATE_LIMITED, f"retry after {math.ceil(remaining)} seconds")
    pacer, idle_check = _history_scope.get()
    if idle_check:
        idle_check()
    authorization = shared_authorization()

    def fetch(client, params, auth):
        if pacer:
            pacer.wait(idle_check)
        elif idle_check:
            idle_check()
        return client.get(HISTORY_URL, params=params, headers={"Authorization": f"Bearer {auth.value}"})

    retried = False
    payloads = []
    with httpx.Client(timeout=8.0, follow_redirects=False, trust_env=False) as client:
        for period_type, period, frequency, days in (("year", 20, "daily", 740), ("day", 1, "minute", 45)):
            params = {
                "symbol": symbol, "periodType": period_type, "period": period, "frequencyType": frequency,
                "frequency": 1 if frequency == "daily" else 15,
                "startDate": int((now - timedelta(days=days)).timestamp() * 1000),
                "endDate": int(now.timestamp() * 1000), "needExtendedHoursData": "false",
            }
            response = fetch(client, params, authorization)
            if response.status_code == 401 and not retried:
                if idle_check:
                    idle_check()
                replacement = shared_authorization()
                if replacement.newer_than(authorization):
                    retried = True
                    authorization = replacement
                    response = fetch(client, params, authorization)
            if idle_check and response.status_code in (400, 404):
                raise MarketDataError("Symbol unavailable", "verify the Schwab equity or ETF ticker")
            check_status(response)
            payload = response.json()
            if idle_check:
                returned = payload.get("symbol")
                if (not isinstance(returned, str) or
                        returned.upper().replace("/", ".").replace("-", ".") !=
                        symbol.replace("/", ".").replace("-", ".")):
                    raise MarketDataError("Symbol unavailable", "Schwab did not return matching history")
            payloads.append(payload)
    return tuple(payloads)
