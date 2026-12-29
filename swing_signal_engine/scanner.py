"""Standalone scan, foreground schedule, replay and local research CLI."""
import argparse
import json
import re
import sys
import zlib
from contextlib import nullcontext
from dataclasses import asdict
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .analysis import relative_volume
from .data import CT, ET, MINUTE, UTC, aggregate, contiguous, expected, load_csv, load_schwab, sessions
from .on_demand import ensure_idle, scan_slot
from .schwab_history import AUTH_REQUIRED, MISSING_CANDLES, RATE_LIMITED, STALE_DATA, MarketDataError
from .signals import TYPES, VERSION, advance, context, eligible, thesis
from .storage import Repository, encode, format_signal

DEFAULTS = Path(__file__).resolve().parent.parent / "config"


def settings(config):
    defaults = json.loads((DEFAULTS / "signal_rules.json").read_text())
    supplied = json.loads((config / "signal_rules.json").read_text())
    if supplied.keys() - defaults.keys():
        raise ValueError("Unknown rule configuration key")
    rules = defaults | supplied
    for key, default in defaults.items():
        value = rules[key]
        if type(default) is bool and type(value) is not bool:
            raise ValueError(f"{key} must be boolean")
        if type(default) is int and (type(value) is not int or value < 0):
            raise ValueError(f"{key} must be a nonnegative integer")
        if type(default) is float and (type(value) not in (int, float) or not 0 < value < 100):
            raise ValueError(f"{key} is outside the supported positive range")
    for key in ("poll_seconds", "pivot_width", "zone_lookback", "volume_lookback",
                "minimum_volume_samples", "max_setup_bars"):
        if not rules[key]:
            raise ValueError(f"{key} must be positive")
    if (rules["minimum_volume_samples"] > rules["volume_lookback"]
            or rules["zone_lookback"] <= 2 * rules["pivot_width"]
            or rules["retest_volume_ratio"] > 1 or rules["minimum_reward_risk"] < 1):
        raise ValueError("Inconsistent setup thresholds")
    if rules["provider"] not in ("csv", "schwab"):
        raise ValueError("Provider must be csv or schwab")
    watchlist = json.loads((config / "watchlist.json").read_text())
    if not isinstance(watchlist, dict) or not watchlist or any(
        not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,14}", symbol) or not isinstance(category, str)
        for symbol, category in watchlist.items()
    ):
        raise ValueError("Invalid watchlist")
    if not isinstance(rules["event_dates"], dict):
        raise ValueError("event_dates must map symbols to ISO date lists")
    for dates in rules["event_dates"].values():
        if not isinstance(dates, list):
            raise ValueError("event_dates must map symbols to ISO date lists")
        for day in dates:
            date.fromisoformat(day)
    return rules, watchlist


def candles_record(bars):
    return [dict(asdict(bar), end=bar.end.isoformat()) for bar in bars]


def process(repo, symbol, daily, bars, rules, source, observed_at, previous_expected,
            freshness, notify=False):
    current = bars[-1]
    stamp = current.end.isoformat()
    excluded = frozenset(rules["event_dates"].get(symbol, []) + rules["event_dates"].get("*", []))
    context_data = context(daily, bars, rules, excluded)
    if not context_data["atr"]:
        return None
    structure = context_data.pop("setup_structure")
    rule_version = sha256(encode(rules).encode()).hexdigest()[:16]
    decision = {"daily": candles_record(daily), "four_hour": candles_record(bars),
                "settings": rules, "provider": source, "observed_at": observed_at.isoformat(),
                "previous_expected": previous_expected, "strategy_version": VERSION}
    with repo.db:
        repo.db.execute("BEGIN IMMEDIATE")
        latest = repo.latest(symbol)
        if latest and stamp <= latest:
            return None
        active = repo.active(symbol)
        decision["previous_setups"] = active
        if not repo.scan(symbol, stamp, context_data, decision):
            return None
        contiguous_path = latest is None or latest == previous_expected
        repo.evaluate(symbol, current, contiguous_path)
        price_before = bars[-2].close
        for kind, (side, breakout) in TYPES.items():
            old = active.get(kind)
            ok, countertrend = eligible(context_data["daily"], context_data["local"],
                                        side, breakout, rules)
            proposed = thesis(kind, structure, price_before, context_data["atr"])
            if not old and (not proposed or not (ok or countertrend)):
                continue
            levels = ({key: old[key] for key in ("setup_type", "direction", "zone", "entry_zone",
                      "breakout_level", "invalidation_level", "target_1", "target_2", "target_zones")}
                      if old else proposed)
            if not old and side * ((current.low if side == 1 else current.high)
                                   - levels["invalidation_level"]) <= 0:
                continue
            replacement = proposed is not None and max(
                abs(proposed["zone"][bound] - levels["zone"][bound]) for bound in ("low", "high")
            ) >= context_data["atr"]
            impulse_volume = None
            for index in range(len(bars) - 2, max(0, len(bars) - 9), -1):
                bar = bars[index]
                if side * (bar.close - bar.open) > 0 and bar.end.date().isoformat() not in excluded:
                    impulse_volume = relative_volume(bars[:index + 1], rules, excluded)
                    if impulse_volume is not None:
                        break
            evidence = dict(context_data, replacement=replacement, preceding_impulse_rv=impulse_volume)
            continuity = contiguous_path and (
                not old or (old["configuration_version"] == rule_version and old["strategy_version"] == VERSION)
            )
            result = advance(old, levels, bars, evidence, rules, continuity if old else True)
            result.update({
                "signal_id": old["signal_id"] if old else str(uuid5(NAMESPACE_URL, f"pluto-swing/{symbol}/{kind}/{stamp}/{rule_version}")),
                "symbol": symbol, "created_at": old["created_at"] if old else stamp,
                "updated_at": stamp, "candle_timestamp": stamp, "data_freshness": freshness,
                "data_updated_at": observed_at.isoformat(),
                "daily_bias": context_data["daily"]["bias"], "four_hour_bias": context_data["local"]["bias"],
                "wyckoff_classification": context_data["wyckoff"]["classification"],
                "wyckoff_confidence": context_data["wyckoff"]["confidence"],
                "support_zones": context_data["support_zones"], "resistance_zones": context_data["resistance_zones"],
                "structure": context_data["structure"], "relative_volume": context_data["volume"]["relative_volume"],
                "atr": context_data["atr"], "strategy_version": VERSION, "configuration_version": rule_version,
            })
            repo.save(result, old, rules, observed_at, notify)
        return context_data


def candle_issue(raw, day_bars, bars, ends_day, ends_intra, schedule):
    daily, intra, interval = raw
    latest_day = ends_day[-1]
    if not day_bars or day_bars[-1].end != latest_day:
        date_expected = latest_day.astimezone(ET).date()
        label = STALE_DATA if daily and max(daily) < date_expected else MISSING_CANDLES
        return f"{label} (daily close {latest_day.astimezone(CT):%Y-%m-%d %H:%M %Z})"
    end_expected = ends_intra[-1]
    if not bars or bars[-1].end != end_expected:
        start = next(start for session in reversed(schedule) for _, start, end in session.slots()
                     if end == end_expected)
        label = STALE_DATA if intra and max(intra) < start else MISSING_CANDLES
        missing = sum(start + interval * MINUTE * index not in intra
                      for index in range((end_expected - start) // (interval * MINUTE)))
        return (f"{label} ({missing} missing source candles for the interval ending "
                f"{end_expected.astimezone(CT):%Y-%m-%d %H:%M %Z})")
    return None


def analyze_symbol(repo, symbol, raw, cutoff, schedule, rules, source, now, replay=False,
                   start=None, notify=False):
    daily, intra, interval = raw
    ends_day, ends_intra = expected(schedule, cutoff)
    day_bars, bars = aggregate(schedule, daily, intra, interval, cutoff)
    if not ends_day or not ends_intra:
        return "no scheduled completed candles", []
    if not replay:
        issue = candle_issue(raw, day_bars, bars, ends_day, ends_intra, schedule)
        if issue:
            return issue, []
        current_daily = contiguous(day_bars[-510:], ends_day, cutoff)
        current_intraday = contiguous(bars[-210:], ends_intra, cutoff)
        if len(current_daily) < 14 or len(current_intraday) < 15:
            return f"{MISSING_CANDLES} (insufficient contiguous regular-session history)", []
    if not day_bars or not bars:
        return "no overlapping daily and intraday data", []
    latest = repo.latest(symbol)
    if not replay and latest == ends_intra[-1].isoformat():
        saved = repo.db.execute("SELECT inputs FROM scans WHERE symbol=? AND candle=?",
                                (symbol, latest)).fetchone()
        original = json.loads(zlib.decompress(saved[0]))
        for key, candles in (("daily", current_daily), ("four_hour", current_intraday)):
            records = {item["end"]: item for item in original[key]}
            overlap = [bar for bar in candles_record(candles) if bar["end"] in records]
            if not overlap or any(records[bar["end"]] != bar for bar in overlap):
                return f"{STALE_DATA} (provider revised completed inputs)", []
        return "ok", []
    if replay:
        stamps = [bar.end for bar in bars if start is None or bar.end >= start]
    elif latest:
        stamps = [bar.end for bar in bars if bar.end.isoformat() > latest]
    else:
        stamps = [bar.end for bar in bars[-(rules["max_setup_bars"] + 1):]]
    contexts = []
    day_index = bar_index = 0
    for candle in stamps:
        while day_index < len(day_bars) and day_bars[day_index].end <= candle:
            day_index += 1
        while bar_index < len(bars) and bars[bar_index].end <= candle:
            bar_index += 1
        day_slice = contiguous(day_bars[max(0, day_index - 510):day_index], ends_day, candle)
        bar_slice = contiguous(bars[max(0, bar_index - 210):bar_index], ends_intra, candle)
        if len(day_slice) < 14 or len(bar_slice) < 15:
            continue
        index = ends_intra.index(candle)
        previous = ends_intra[index - 1].isoformat() if index else None
        decision_time = candle + timedelta(minutes=rules["publication_delay_minutes"]) if replay else now
        current = candle == ends_intra[-1]
        freshness = "historical replay" if replay else "current" if current else "historical recovery"
        result = process(repo, symbol, day_slice, bar_slice, rules, source, decision_time,
                         previous, freshness, notify and current)
        if result is not None:
            contexts.append(result)
    if not replay and repo.latest(symbol) != ends_intra[-1].isoformat():
        return f"{STALE_DATA} (latest completed analysis unavailable)", contexts
    if replay and not contexts:
        return "no new replay decisions with enough contiguous warmup", contexts
    return "ok", contexts


def safe_history(symbol, rules, interval, now):
    if rules["provider"] == "csv":
        return (*load_csv(rules["csv_directory"], symbol), interval)
    return (*load_schwab(symbol, now), 15)


def display(repo, symbol, category, state, details):
    if state != "ok":
        print(f"{symbol:<5} {category:<17} WARNING — {state}")
        return
    row = repo.db.execute("SELECT candle,context FROM scans WHERE symbol=? ORDER BY candle DESC LIMIT 1",
                          (symbol,)).fetchone()
    if row is None:
        print(f"{symbol:<5} {category:<17} Warming indicators")
        return
    data = json.loads(row[1])
    items = list(repo.active(symbol).values())
    labels = {"READY": 0, "EXTENDED": 1, "WAIT": 2, "WATCH": 3}
    items.sort(key=lambda signal: (labels[signal["status"]], signal["setup_type"]))
    latest = datetime.fromisoformat(row[0]).astimezone(CT)
    status = " / ".join(f"{signal['setup_type']} {signal['status']}" for signal in items)
    print(f"{symbol:<5} {category:<17} {data['daily']['bias']} daily | {data['local']['bias']} 4H | "
          f"{status or 'no structural setup'} | {latest:%m-%d %H:%M %Z}"
          f"{' | countertrend rebound' if data['local']['countertrend_rebound'] else ''}")
    if details:
        for signal in items:
            print(format_signal(signal))
        for transition in repo.db.execute("""SELECT t.payload FROM transitions t JOIN signals s USING(signal_id)
                                  WHERE s.symbol=? AND t.candle=? AND t.status='INVALIDATED'""",
                                   (symbol, row[0])):
            print(format_signal(json.loads(transition[0])))
        for key, zone in data["structure"].items():
            if zone:
                print(f"  {key.replace('_', ' ')} ${zone['low']:.2f}–${zone['high']:.2f} "
                      f"({zone['pivot_count']} pivots)")
        print(f"  Price-volume — {data['volume']['observation']}")


def run_scan(repo, watchlist, rules, interval, now, details=False, validate=False, deliver_alerts=True,
             outcomes=None, *, coordination_path=None):
    if coordination_path is None and isinstance(repo, Repository):
        filename = repo.db.execute("PRAGMA database_list").fetchone()[2]
        if filename:
            coordination_path = Path(filename)
    with scan_slot(coordination_path) if coordination_path is not None else nullcontext():
        return _run_scan(repo, watchlist, rules, interval, now, details, validate, deliver_alerts, outcomes)


def _run_scan(repo, watchlist, rules, interval, now, details, validate, deliver_alerts, outcomes):
    cutoff = now - timedelta(minutes=rules["publication_delay_minutes"])
    last = now.astimezone(ET).date()
    schedule = sessions(last - timedelta(days=1100), last)
    if rules["provider"] == "schwab":
        ensure_idle()
    notify = False
    outcomes = {} if outcomes is None else outcomes
    stop = None
    for symbol, category in watchlist.items():
        state = f"Not attempted ({stop})" if stop else "ok"
        if stop is None:
            try:
                raw = safe_history(symbol, rules, interval, now)
            except MarketDataError as error:
                state = str(error)
                if error.status in {AUTH_REQUIRED, RATE_LIMITED}:
                    stop = state
            except Exception as error:
                # Provider exception details can include credentials.
                state = f"Provider unavailable or invalid input ({type(error).__name__})"
            else:
                if not validate:
                    state, _ = analyze_symbol(repo, symbol, raw, cutoff, schedule, rules,
                                              rules["provider"], now, notify=notify)
        if validate:
            if state == "ok":
                daily, intra = aggregate(schedule, *raw, cutoff)
                days, slots = expected(schedule, cutoff)
                issue = (candle_issue(raw, daily, intra, days, slots, schedule) if days and slots
                         else "No scheduled completed candles")
                fresh = issue is None
                print(f"{symbol:<5} daily={len(daily)} 4H={len(intra)} latest_expected_present={fresh}")
                state = issue or "ok"
            if state != "ok":
                print(f"{symbol:<5} WARNING — {state}")
        else:
            repo.health(symbol, state, now, notify and not state.startswith("Not attempted"))
            display(repo, symbol, category, state, details)
        outcomes[symbol] = state
    return sum(state == "ok" for state in outcomes.values())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULTS)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--interval", type=int, default=30, help="CSV input minutes")
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan")
    scan.add_argument("--details", action="store_true")
    browser = commands.add_parser("browser", help="Open the local results view")
    browser.add_argument("--port", type=int, default=8765)
    browser.add_argument("--no-open", action="store_true", help="Print the URL without opening it")
    commands.add_parser("validate")
    commands.add_parser("report")
    replay = commands.add_parser("replay")
    replay.add_argument("--from", dest="first", type=date.fromisoformat, required=True)
    replay.add_argument("--through", type=date.fromisoformat, required=True)
    replay.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args(argv)
    rules, watchlist = settings(args.config)
    if args.interval <= 0 or 30 % args.interval:
        parser.error("--interval must be a positive divisor of 30")
    if args.command == "replay":
        if not args.database or args.database.exists() or args.first > args.through:
            parser.error("Replay requires an unused --database path and an ordered date range")
    path = args.database or Path(rules["database"])
    if args.command == "validate":
        try:
            good = run_scan(None, watchlist, rules, args.interval, datetime.now(UTC),
                            validate=True, coordination_path=path)
        except MarketDataError as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0 if good == len(watchlist) else 1
    if args.command == "report" and not path.exists():
        parser.error("Signal database does not exist")
    if args.command == "browser":
        from .browser import serve

        serve(path, watchlist, rules, args.interval, args.port, not args.no_open)
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    repo = Repository(path)
    if args.command == "report":
        print(encode(repo.report()))
    elif args.command == "scan":
        try:
            good = run_scan(repo, watchlist, rules, args.interval, datetime.now(UTC), args.details)
        except MarketDataError as error:
            print(str(error), file=sys.stderr)
            return 1
        return 0 if good == len(watchlist) else 1
    else:
        schedule = sessions(args.first - timedelta(days=1100), args.through)
        cutoff = datetime.combine(args.through, datetime.max.time(), ET).astimezone(UTC)
        first = datetime.combine(args.first, datetime.min.time(), ET).astimezone(UTC)
        total = 0
        for symbol in watchlist:
            try:
                raw = (*load_csv(args.directory, symbol), args.interval)
            except (OSError, ValueError, KeyError) as error:
                print(f"{symbol}: replay input unavailable ({type(error).__name__})", file=sys.stderr)
                continue
            state, records = analyze_symbol(repo, symbol, raw, cutoff, schedule, rules, "csv replay",
                                            cutoff, replay=True, start=first)
            print(f"{symbol} — {len(records)} decisions | {state}")
            total += len(records)
        print(encode(repo.report()))
        return 0 if total else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
