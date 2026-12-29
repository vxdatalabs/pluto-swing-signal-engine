"""Causal trend, structure and price-volume evidence."""
from dataclasses import asdict, dataclass
from statistics import mean

from .indicators import atr, sma
from .wyckoff_models import Event


@dataclass(frozen=True)
class Zone:
    low: float
    high: float
    side: str
    timeframe: str
    pivot_dates: tuple[str, ...]
    confirmed_dates: tuple[str, ...]
    reactions_atr: tuple[float, ...]

    @property
    def center(self):
        return (self.low + self.high) / 2

    def record(self):
        return dict(asdict(self), pivot_count=len(self.pivot_dates), last_pivot=max(self.pivot_dates))


def pivots(bars, width):
    highs, lows = [], []
    for index in range(width, len(bars) - width):
        bar = bars[index]
        neighbors = bars[index - width:index] + bars[index + 1:index + width + 1]
        if bar.high > max(other.high for other in neighbors):
            highs.append(index)
        if bar.low < min(other.low for other in neighbors):
            lows.append(index)
    return highs, lows


def zones(bars, timeframe, rules):
    bars = bars[-rules["zone_lookback"]:]
    scale = atr(bars)[-1] if bars else None
    if not scale:
        return []
    width = rules["pivot_width"]
    radius = scale * rules["zone_width_atr"]
    result = []
    for side, indices in zip(("resistance", "support"), pivots(bars, width)):
        prices = [(getattr(bars[index], "high" if side == "resistance" else "low"), index)
                  for index in indices]
        clusters = []
        for price, index in sorted(prices):
            if not clusters or price - clusters[-1][0][0] > radius:
                clusters.append([])
            clusters[-1].append((price, index))
        for cluster in clusters:
            if timeframe == "daily" and len(cluster) == 1:
                index = cluster[0][1]
                following = bars[index + 1:index + width + 1]
                reaction = (bars[index].high - min(bar.low for bar in following)
                            if side == "resistance" else
                            max(bar.high for bar in following) - bars[index].low)
                if reaction < 2 * scale:
                    continue
            ordered = sorted(cluster, key=lambda item: item[1])
            reactions = []
            for price, index in ordered:
                following = bars[index + 1:index + width + 1]
                reaction = (price - min(bar.low for bar in following) if side == "resistance"
                            else max(bar.high for bar in following) - price)
                reactions.append(round(reaction / scale, 3))
            result.append(Zone(max(0.01, cluster[0][0] - radius / 2),
                               cluster[-1][0] + radius / 2, side, timeframe,
                               tuple(bars[index].end.isoformat() for _, index in ordered),
                               tuple(bars[index + width].end.isoformat() for _, index in ordered),
                               tuple(reactions)))
    return result


def direction(bias):
    return 1 if bias.endswith("bullish") else -1 if bias.endswith("bearish") else 0


def trend(bars, rules, timeframe):
    if not bars:
        return {"bias": "neutral", "ready_history": False}
    closes = [bar.close for bar in bars]
    fast, slow = (50, 200) if timeframe == "daily" else (10, 30)
    short, long = sma(closes, fast), sma(closes, slow)
    slopes = [series[-1] - series[-6] if len(series) >= 6
              and series[-1] is not None and series[-6] is not None else None
              for series in (short, long)]
    highs, lows = pivots(bars[-rules["zone_lookback"]:], rules["pivot_width"])
    recent = bars[-rules["zone_lookback"]:]
    higher_highs = len(highs) >= 2 and recent[highs[-1]].high > recent[highs[-2]].high
    lower_highs = len(highs) >= 2 and recent[highs[-1]].high < recent[highs[-2]].high
    higher_lows = len(lows) >= 2 and recent[lows[-1]].low > recent[lows[-2]].low
    lower_lows = len(lows) >= 2 and recent[lows[-1]].low < recent[lows[-2]].low
    structure = 1 if higher_highs and higher_lows else -1 if lower_highs and lower_lows else 0
    score = structure * 2
    if short[-1] is not None:
        score += (closes[-1] > short[-1]) - (closes[-1] < short[-1])
    if long[-1] is not None:
        score += (short[-1] > long[-1]) - (short[-1] < long[-1])
    score += sum((slope > 0) - (slope < 0) for slope in slopes if slope is not None)
    bias = ("strongly bullish" if score >= 5 else "bullish" if score >= 2 else
            "strongly bearish" if score <= -5 else "bearish" if score <= -2 else "neutral")
    cross = None
    if len(short) > 1 and long[-2] is not None:
        if short[-2] <= long[-2] and short[-1] > long[-1]:
            cross = "golden cross"
        elif short[-2] >= long[-2] and short[-1] < long[-1]:
            cross = "death cross"
    high = recent[highs[-1]].high if highs else None
    low = recent[lows[-1]].low if lows else None
    reversal = (1 if structure < 0 and high and closes[-1] > high else
                -1 if structure > 0 and low and closes[-1] < low else 0)
    momentum = direction(bias)
    retracing = len(closes) >= 4 and momentum * (closes[-1] - closes[-4]) < 0
    return {"bias": bias, "structure": structure, "higher_highs": higher_highs,
            "higher_lows": higher_lows, "lower_highs": lower_highs, "lower_lows": lower_lows,
            "swing_high": high, "swing_low": low, "fast_sma": short[-1], "slow_sma": long[-1],
            "fast_period": fast, "slow_period": slow, "slopes": slopes, "cross": cross,
            "reversal_direction": reversal,
            "momentum": ("potential structural reversal" if reversal else "retracement" if retracing
                         else "continuation" if momentum else "consolidation or mixed"),
            "ready_history": len(bars) >= fast,
            "atr": atr(bars)[-1], "relative_volume": relative_volume(bars, rules)}


def relative_volume(bars, rules, excluded=frozenset()):
    current = bars[-1]
    key = (current.slot, current.minutes, current.session_minutes)
    comparable = [bar.volume for bar in bars[:-1]
                  if (bar.slot, bar.minutes, bar.session_minutes) == key
                  and bar.end.date().isoformat() not in excluded][-rules["volume_lookback"]:]
    if len(comparable) < rules["minimum_volume_samples"]:
        return None
    baseline = mean(comparable)
    return current.volume / baseline if baseline > 0 else None


def volume(bars, rules, excluded=frozenset()):
    bar = bars[-1]
    scale = atr(bars[:-1])[-1] if len(bars) > 1 else None
    relative = relative_volume(bars, rules, excluded)
    span = bar.high - bar.low
    body = abs(bar.close - bar.open)
    position = (bar.close - bar.low) / span if span else 0.5
    observation = "inconclusive"
    if relative is not None and relative >= rules["breakout_relative_volume"] and scale:
        if span < scale * 0.8 or body < span * 0.35:
            observation = "high effort, limited result; absorption or opposing supply/demand"
        elif span >= scale and position >= 0.7 and bar.close > bar.open:
            observation = "wide bullish demand or potential buying climax"
        elif span >= scale and position <= 0.3 and bar.close < bar.open:
            observation = "potential supply dominance"
    return {"relative_volume": relative, "range_atr": span / scale if scale else None,
            "close_position": position, "wick_body_ratio": (span - body) / body if body else None,
            "follow_through": bar.close - bars[-2].close if len(bars) > 1 else None,
            "observation": observation, "event_volume_flag": bar.end.date().isoformat() in excluded}


def nearest(levels, price, side):
    if side == "support":
        return max((zone for zone in levels if zone.side == side and zone.low <= price),
                   key=lambda zone: zone.center, default=None)
    return min((zone for zone in levels if zone.side == side and zone.high >= price),
               key=lambda zone: zone.center, default=None)


def wyckoff(bars, levels, context, rules, excluded):
    """Candidate sequences derived from the labeler's guidance and event schema."""
    events = []
    if len(bars) < 18:
        return {"classification": "inconclusive", "confidence": "low", "events": [],
                "evidence": ["insufficient completed history"], "range": None}
    reference = bars[-13].close
    floor = nearest(levels, reference, "support")
    ceiling = nearest(levels, reference, "resistance")
    scale = context["atr"]
    boxed = (floor and ceiling and scale and ceiling.low > floor.high
             and ceiling.high - floor.low <= 10 * scale
             and len(floor.pivot_dates) >= 2 and len(ceiling.pivot_dates) >= 2)
    trend_side = direction(context["bias"])
    classification = "markup" if trend_side > 0 else "markdown" if trend_side < 0 else "inconclusive"
    if not boxed:
        return {"classification": classification, "confidence": "low", "events": [],
                "evidence": ["directional bias" if trend_side else "no confirmed trading range"],
                "range": None}
    state = {"climax": None, "reaction": False, "sweep": None, "tests": set(), "breaks": set(),
             "climax_rv": None}
    for index in range(len(bars) - 12, len(bars)):
        bar = bars[index]
        metrics = volume(bars[:index + 1], rules, excluded)
        rv = metrics["relative_volume"]
        effort = rv is not None and rv >= rules["breakout_relative_volume"]
        low_test = bar.low <= floor.high and bar.close >= floor.low
        high_test = bar.high >= ceiling.low and bar.close <= ceiling.high
        sprang = bar.low < floor.low and bar.close > floor.high
        upthrust = bar.high > ceiling.high and bar.close < ceiling.low
        if sprang and upthrust:
            continue
        event = None
        span = metrics["range_atr"] or 0
        if state["climax"] is None and effort and span >= 1.2:
            if low_test and metrics["close_position"] >= 0.5:
                event, state["climax"] = "selling_climax", 1
            elif high_test and metrics["close_position"] <= 0.5:
                event, state["climax"] = "buying_climax", -1
            if event:
                state["climax_rv"] = rv
        elif not state["reaction"] and state["climax"] == 1 and high_test:
            event, state["reaction"] = "automatic_rally", True
        elif not state["reaction"] and state["climax"] == -1 and low_test:
            event, state["reaction"] = "automatic_reaction", True
        if sprang:
            event, state["sweep"] = "spring", 1
        elif upthrust:
            event = "utad" if state["climax"] == -1 and state["reaction"] else "ut"
            state["sweep"] = -1
        elif state["sweep"] == 1 and low_test and rv is not None and rv < 1:
            event = "secondary_test"
            state["tests"].add(1)
        elif state["sweep"] == -1 and high_test and rv is not None and rv < 1:
            event = "secondary_test"
            state["tests"].add(-1)
        elif (event is None and state["reaction"] and rv is not None
              and rv < state["climax_rv"] * rules["retest_volume_ratio"]
              and ((state["climax"] == 1 and low_test) or (state["climax"] == -1 and high_test))):
            event = "secondary_test"
            state["tests"].add(state["climax"])
        elif effort and bar.close > ceiling.high and bars[index - 1].close <= ceiling.high:
            event = "sos"
            state["breaks"].add(1)
        elif effort and bar.close < floor.low and bars[index - 1].close >= floor.low:
            event = "sow"
            state["breaks"].add(-1)
        elif 1 in state["breaks"] and bar.low <= ceiling.high < bar.close and rv is not None and rv < 1:
            event = "lps"
        elif -1 in state["breaks"] and bar.high >= floor.low > bar.close and rv is not None and rv < 1:
            event = "lpsy"
        if event:
            labels = ["backup to the edge of the creek"] if event == "lps" else []
            events.append(asdict(Event(event, bar.close, bar.end.isoformat(), "low",
                                       f"Range-relative price action; comparable relative volume {rv}",
                                       flags=labels)))
    supported = state["tests"]
    classification = "inconclusive"
    if len(supported) == 1:
        side = next(iter(supported))
        classification = (("reaccumulation" if trend_side > 0 else "potential accumulation")
                          if side > 0 else
                          ("redistribution" if trend_side < 0 else "potential distribution"))
    return {"classification": classification, "confidence": "medium" if len(supported) == 1 else "low",
            "events": events, "evidence": [f"{len(events)} candidate events in a multi-pivot range"],
            "range": [floor.record(), ceiling.record()]}
