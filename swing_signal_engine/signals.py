"""Rules for forming and advancing immutable setup theses."""
from .analysis import direction, nearest, relative_volume, trend, volume, wyckoff, zones

VERSION = "1.0.0"
TYPES = {"A": (1, True), "B": (1, False), "C": (-1, True), "D": (-1, False)}
NEXT = {
    "WATCH": "Watch for a completed break with comparable volume or a structural pullback.",
    "WAIT": "Wait for the pending checks on subsequent completed candles.",
    "READY": "Monitor remaining reward-to-risk, extension and structural invalidation.",
    "EXTENDED": "Wait for a new valid retest with acceptable remaining reward-to-risk.",
    "INVALIDATED": "Any later setup requires a new setup ID.",
}


def eligible(daily, local, side, breakout, rules):
    daily_side, local_side = direction(daily["bias"]), direction(local["bias"])
    countertrend = daily_side == -side and daily.get("reversal_direction") != side
    aligned = (daily_side == side or daily.get("reversal_direction") == side
               or (countertrend and rules["allow_countertrend"]))
    if not breakout:
        aligned = daily_side == side and daily.get("structure") == side
    return aligned and local_side != -side, countertrend


def reward_risk(price, stop, target, side):
    risk = side * (price - stop)
    return side * (target - price) / risk if risk > 0 and target is not None else None


def thesis(setup_type, structure, price, scale):
    side, breakout = TYPES[setup_type]
    level_side = "resistance" if (side == 1) == breakout else "support"
    candidates = structure["four_hour"] + structure["daily"]
    zone = nearest(structure["four_hour"], price, level_side)
    if zone is None or abs(zone.center - price) > 3 * scale:
        zone = nearest(structure["daily"], price, level_side)
    if zone is None or abs(zone.center - price) > 3 * scale:
        return None
    trigger = zone.high if side == 1 else zone.low
    stop = (zone.low if side == 1 else zone.high) - side * 0.15 * scale
    # Prefer the nearest edge of each non-overlapping opposing pivot zone.
    objectives = []
    ordered = sorted((other for other in candidates if other.side ==
                      ("resistance" if side == 1 else "support")),
                     key=lambda other: side * other.center)
    for other in ordered:
        near = other.low if side == 1 else other.high
        if side * (near - trigger) <= 0 or (objectives and
                side * (near - objectives[-1][1]) < 0.2 * scale):
            continue
        far = other.high if side == 1 else other.low
        objectives.append((near, far, other.record()))
    entry_low = zone.low - (0.15 * scale if side < 0 else 0)
    entry_high = zone.high + (0.15 * scale if side > 0 else 0)
    return {"setup_type": setup_type, "direction": "bullish" if side == 1 else "bearish",
            "zone": zone.record(), "breakout_level": trigger if breakout else None,
            "entry_zone": [entry_low, entry_high], "invalidation_level": stop,
            "target_1": objectives[0][0] if objectives else None,
            "target_2": objectives[1][0] if len(objectives) > 1 else None,
            "target_zones": [item[2] for item in objectives[:2]]}


def advance(previous, levels, bars, evidence, rules, continuity=True):
    bar, prior = bars[-1], bars[-2]
    setup_type = levels["setup_type"]
    side, breakout = TYPES[setup_type]
    filters = evidence["volume"]
    scale = evidence["atr"]
    rv = filters["relative_volume"]
    low, high = levels["entry_zone"]
    edge = high if side == 1 else low
    stop = levels["invalidation_level"]
    target = levels["target_1"]
    rr = reward_risk(bar.close, stop, target, side)
    extension = max(0, side * (bar.close - edge)) / scale
    previous = previous or {}
    age = previous.get("age", 0) + 1
    impulse = previous.get("impulse")
    retest = previous.get("retest")
    touched = bar.low <= high and bar.high >= low
    threshold = levels["breakout_level"]
    confirmation = (side * (bar.close - bar.open) > 0
                    and side * (bar.close - prior.close) > 0
                    and side * (filters["close_position"] - 0.5) >= 0.1
                    and side * (bar.close - (levels["zone"]["high"] if side == 1 else
                                              levels["zone"]["low"])) >= 0)
    allowance = not filters["event_volume_flag"]
    broke = (breakout and side * (bar.close - threshold) > 0
             and side * (prior.close - threshold) <= 0)
    breakout_demand = (broke and allowance and rv is not None
                       and rv >= rules["breakout_relative_volume"] and confirmation)
    if impulse is None and (breakout_demand or (not breakout and touched)):
        impulse = {"end": bar.end.isoformat(), "rv": rv}
        if not breakout:
            # Compare the pullback against the preceding directional impulse.
            impulse["rv"] = evidence.get("preceding_impulse_rv")
    if previous.get("status") == "READY" and touched:
        retest = None
    if impulse and (not breakout or impulse["end"] < bar.end.isoformat()) and touched:
        base = impulse["rv"]
        held = side * (bar.close - (levels["zone"]["low"] if side == 1 else
                                    levels["zone"]["high"])) >= 0
        if held and allowance and rv is not None and base is not None and rv < base * rules["retest_volume_ratio"]:
            retest = {"end": bar.end.isoformat(), "rv": rv, "relative_to_impulse": rv / base}
        else:
            retest = None
    trend_ok, countertrend = eligible(evidence["daily"], evidence["local"], side, breakout, rules)
    needs_retest = not breakout or rules["require_breakout_retest"]
    retest_confirmed = retest is not None and (
        retest["end"] < bar.end.isoformat() or (breakout and confirmation)
    )
    renewed_volume = breakout or (
        retest_confirmed and rv is not None and rv > retest["rv"]
    )
    checks = {
        "multi_timeframe_context": trend_ok,
        "completed_fresh_bars": continuity,
        "indicator_history": evidence["daily"]["ready_history"] and evidence["local"]["ready_history"],
        "breakout_effort" if breakout else "support_or_resistance_touched": impulse is not None,
        "retest_holds_on_lower_volume": not needs_retest or retest_confirmed,
        "directional_confirmation": confirmation and allowance and rv is not None and renewed_volume,
        "within_entry_extension": extension <= rules["maximum_extension_atr"],
        "remaining_reward_risk": rr is not None and rr >= rules["minimum_reward_risk"],
    }
    invalidation = None
    if side * ((bar.low if side == 1 else bar.high) - stop) <= 0:
        invalidation = "structural_invalidation_touched"
    elif not continuity:
        invalidation = "unobserved_bars_or_rule_change"
    elif age > rules["max_setup_bars"]:
        invalidation = "setup_expired"
    elif previous and evidence["daily"].get("reversal_direction") == -side:
        invalidation = "daily_structure_reversed"
    elif previous and previous.get("status") == "WATCH" and evidence.get("replacement"):
        invalidation = "material_watch_structure_change"
    attempted = bool(broke or previous.get("breakout_attempted"))
    if invalidation:
        status = "INVALIDATED"
    elif countertrend and not rules["allow_countertrend"]:
        status = "WATCH"
    elif impulse is None:
        status = "WAIT" if attempted else "WATCH"
    elif extension > rules["maximum_extension_atr"] or (rr is not None and rr < rules["minimum_reward_risk"]):
        status = "EXTENDED"
        retest = None
    elif all(checks.values()):
        status = "READY"
    else:
        status = "WAIT"
    return {**levels, "status": status, "age": age, "impulse": impulse, "retest": retest,
            "breakout_attempted": attempted,
            "countertrend": countertrend, "reference_price": bar.close, "reward_risk_ratio": rr,
            "extension_score": extension, "confirmation_checks": checks,
            "reason_codes": [invalidation] if invalidation else
                            [key for key, passed in checks.items() if not passed] or ["confirmed"],
            "next_condition": NEXT[status],
            "false_breakout": bool(breakout and impulse and invalidation == "structural_invalidation_touched")}


def context(daily, bars, rules, excluded):
    current = bars[-1]
    day = trend(daily, rules, "daily")
    local = trend(bars, rules, "4H")
    day["relative_volume"] = relative_volume(daily, rules, excluded)
    local["countertrend_rebound"] = direction(day["bias"]) * direction(local["bias"]) < 0
    daily_zones = zones(daily, "daily", rules)
    local_zones = zones(bars[:-1], "4H", rules)
    old_daily = zones(daily[:-12], "daily", rules)
    setup_structure = {"daily": zones([bar for bar in daily if bar.end < current.end],
                                      "daily", rules), "four_hour": local_zones}
    structure = {}
    for zone_list, key in ((daily_zones, "major"), (local_zones, "immediate")):
        for side in ("support", "resistance"):
            zone = nearest(zone_list, current.close, side)
            structure[f"{key}_{side}"] = zone.record() if zone else None
    volume_data = volume(bars, rules, excluded)
    return {"daily": day, "local": local, "atr": local["atr"], "volume": volume_data,
            "wyckoff": wyckoff(daily, old_daily, day, rules, excluded),
            "structure": structure,
            "support_zones": [zone.record() for zone in daily_zones + local_zones if zone.side == "support"],
            "resistance_zones": [zone.record() for zone in daily_zones + local_zones if zone.side == "resistance"],
            "setup_structure": setup_structure}
