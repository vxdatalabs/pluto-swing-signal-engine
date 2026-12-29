"""Local safeguards for manual dashboard history requests."""

import fcntl
import os
import re
from contextlib import contextmanager
from time import monotonic, sleep

from .schwab_history import MarketDataError

HISTORY_SPACING_SECONDS = 2.05
IDLE_UNAVAILABLE = "Independent market-data capacity has not been confirmed"
BUSY = "Another Swing scan is already running"


def normalize_symbol(value):
    if isinstance(value, str):
        normalized = value.strip().upper()
        if value.isascii() and len(normalized) <= 15 and re.fullmatch(
            r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*", normalized
        ):
            return normalized
    raise ValueError("Enter a valid Schwab equity or ETF ticker.")


class HistoryPacer:
    def __init__(self):
        self.last_start = None

    def wait(self, idle_check=None):
        if self.last_start is not None:
            delay = HISTORY_SPACING_SECONDS - (monotonic() - self.last_start)
            if delay > 0:
                sleep(delay)
        if idle_check:
            idle_check()
        self.last_start = monotonic()


@contextmanager
def scan_slot(database):
    # All dashboard workers using this permanent store share a separate lock.
    database = database.resolve()
    lock_path = database.with_name(database.name + ".scan.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MarketDataError(BUSY) from None
        yield


def ensure_idle():
    """Require operator confirmation for the standalone live-history adapter."""
    if os.environ.get("PLUTO_CONFIRM_HISTORY_CAPACITY") != "1":
        raise MarketDataError(IDLE_UNAVAILABLE, "confirm available capacity before live use")
