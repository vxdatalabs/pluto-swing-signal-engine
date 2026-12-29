"""Regular-session market data. Intraday inputs are opening-labeled."""
import csv
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

from .schwab_history import MISSING_CANDLES, MarketDataError, history_payloads

UTC = timezone.utc
CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")
MINUTE = timedelta(minutes=1)


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Intraday timestamps must include an offset")
    return stamp.astimezone(UTC)


@dataclass(frozen=True)
class Prices:
    open: float
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self):
        values = (self.open, self.high, self.low, self.close, self.volume)
        if not all(isfinite(value) for value in values) or not (
            0 < self.low <= min(self.open, self.close)
            <= max(self.open, self.close) <= self.high and self.volume >= 0
        ):
            raise ValueError("Invalid OHLCV")


@dataclass(frozen=True)
class Candle(Prices):
    end: datetime
    slot: str
    minutes: int
    session_minutes: int


@dataclass(frozen=True)
class Session:
    day: date
    start: datetime
    end: datetime

    @property
    def minutes(self):
        return (self.end - self.start) // MINUTE

    def slots(self):
        middle = min(self.start + 240 * MINUTE, self.end)
        yield "open", self.start, middle
        if middle < self.end:
            yield "close", middle, self.end


@lru_cache(maxsize=8)
def sessions(first, last):
    from exchange_calendars import get_calendar

    calendar = get_calendar("XNYS", start=str(first - timedelta(days=10)),
                            end=str(last + timedelta(days=10)))
    return tuple(Session(label.date(), calendar.session_open(label).to_pydatetime(),
                         calendar.session_close(label).to_pydatetime())
                 for label in calendar.sessions_in_range(str(first), str(last)))


def expected(schedule, cutoff):
    daily = [session.end for session in schedule if session.end <= cutoff]
    intraday = [end for session in schedule for _, _, end in session.slots() if end <= cutoff]
    return daily, intraday


def _insert(rows, key, value):
    if key in rows and rows[key] != value:
        raise ValueError("Conflicting duplicate candle")
    rows[key] = value


def aggregate(schedule, daily, intraday, interval, cutoff):
    if interval <= 0 or 30 % interval:
        raise ValueError("Intraday interval must divide 30 minutes")
    step = interval * MINUTE
    day_bars, four_hour = [], []
    for session in schedule:
        if session.end <= cutoff and session.day in daily:
            values = daily[session.day]
            day_bars.append(Candle(**vars(values), end=session.end, slot="daily",
                                   minutes=session.minutes, session_minutes=session.minutes))
        for slot, start, end in session.slots():
            if end > cutoff:
                continue
            parts = [intraday.get(start + step * offset) for offset in range((end - start) // step)]
            if not parts or any(bar is None for bar in parts):
                continue
            four_hour.append(Candle(parts[0].open, max(bar.high for bar in parts),
                                    min(bar.low for bar in parts), parts[-1].close,
                                    sum(bar.volume for bar in parts), end, slot,
                                    (end - start) // MINUTE, session.minutes))
    return day_bars, four_hour


def contiguous(bars, ends, cutoff):
    """Return the gap-free suffix ending at the latest expected close."""
    index = bisect_right(ends, cutoff)
    result = []
    for bar in reversed(bars):
        if not index or bar.end != ends[index - 1]:
            break
        result.append(bar)
        index -= 1
    return list(reversed(result))


def load_csv(directory, symbol):
    def read(name, parse):
        rows = {}
        with (Path(directory) / f"{symbol}.{name}.csv").open(newline="") as file:
            for row in csv.DictReader(file):
                _insert(rows, parse(row["timestamp"]), Prices(
                    *(float(row[key]) for key in ("open", "high", "low", "close", "volume"))
                ))
        return rows

    return read("daily", date.fromisoformat), read("intraday", instant)


def schwab_candles(payload, daily):
    rows = {}
    for candle in payload["candles"]:
        stamp = datetime.fromtimestamp(candle["datetime"] / 1000, UTC)
        key = stamp.astimezone(ET).date() if daily else stamp
        _insert(rows, key, Prices(*(float(candle[field])
                                    for field in ("open", "high", "low", "close", "volume"))))
    if not rows:
        raise MarketDataError(MISSING_CANDLES, "Schwab returned no candles")
    return rows


def load_schwab(symbol, now):
    daily, intraday = history_payloads(symbol, now)
    return schwab_candles(daily, daily=True), schwab_candles(intraday, daily=False)
