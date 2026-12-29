"""Simple moving average and Wilder average true range."""
from .data import Candle
def sma(values: list[float], period: int) -> list[float | None]:
    """Simple moving average. Returns None for indices before enough history exists."""
    out: list[float | None] = [None] * len(values)
    running_sum = 0.0
    for i, v in enumerate(values):
        running_sum += v
        if i >= period:
            running_sum -= values[i - period]
        if i >= period - 1:
            out[i] = running_sum / period
    return out


def true_range(bars: list[Candle]) -> list[float]:
    tr = [0.0] * len(bars)
    for i, bar in enumerate(bars):
        if i == 0:
            tr[i] = bar.high - bar.low
            continue
        prev_close = bars[i - 1].close
        tr[i] = max(
            bar.high - bar.low,
            abs(bar.high - prev_close),
            abs(bar.low - prev_close),
        )
    return tr


def atr(bars: list[Candle], period: int = 14) -> list[float | None]:
    """
    Average True Range using Wilder's smoothing (the standard ATR definition).
    Returns None until `period` bars of history exist.
    """
    tr = true_range(bars)
    out: list[float | None] = [None] * len(bars)
    if len(bars) < period:
        return out

    first_atr = sum(tr[:period]) / period
    out[period - 1] = first_atr
    prev = first_atr
    for i in range(period, len(bars)):
        prev = (prev * (period - 1) + tr[i]) / period
        out[i] = prev
    return out
