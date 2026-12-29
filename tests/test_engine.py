import ast
import math
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from swing_signal_engine.analysis import relative_volume, trend, volume, zones
from swing_signal_engine.data import (
    CT, MINUTE, UTC, Candle, Prices, aggregate, expected, sessions, schwab_candles,
)
from swing_signal_engine.scanner import DEFAULTS, analyze_symbol, run_scan, settings
from swing_signal_engine.signals import advance, eligible, reward_risk
from swing_signal_engine.storage import Repository, outcome

RULES, _ = settings(DEFAULTS)
START = datetime(2026, 11, 1, tzinfo=UTC)


def bar(index, opening, high, low, close, quantity=100, slot="open", minutes=240, session=390):
    return Candle(opening, high, low, close, quantity, START + timedelta(hours=index * 4),
                  slot, minutes, session)


def levels(kind="A", target=116):
    long = kind in ("A", "B")
    return {"setup_type": kind, "zone": {"low": 99, "high": 101},
            "entry_zone": [98.5, 101.5], "invalidation_level": 98 if long else 102,
            "breakout_level": (101 if long else 99) if kind in ("A", "C") else None,
            "target_1": target, "target_2": None, "direction": "bullish" if long else "bearish"}


def evidence(side="bullish", rv=1, position=0.8):
    context = {"bias": side, "ready_history": True, "structure": 1 if side == "bullish" else -1}
    return {"daily": context, "local": context, "atr": 2,
            "volume": {"relative_volume": rv, "close_position": position, "event_volume_flag": False},
            "preceding_impulse_rv": 2.0}


def breakout(target=116):
    return advance(None, levels(target=target),
                   [bar(0, 99.5, 100.8, 99, 100), bar(1, 100.4, 102.1, 100, 102)],
                   evidence(rv=2), RULES)


def ready(previous=None, index=2, target=116):
    return advance(previous or breakout(target), levels(target=target),
                   [bar(index - 1, 101.8, 102, 100.9, 101), bar(index, 101, 102.1, 100.8, 102)],
                   evidence(rv=0.8), RULES)


class Acceptance(unittest.TestCase):
    def test_t01_alignment(self):
        ctx = evidence()
        self.assertEqual(eligible(ctx["daily"], ctx["local"], 1, True, RULES), (True, False))

    def test_t02_countertrend(self):
        self.assertEqual(eligible(evidence("bearish")["daily"], evidence()["local"], 1, True, RULES),
                         (False, True))

    def test_t03_death_cross(self):
        closes = [100] * 150 + [101] * 50 + [40]
        bars = [bar(i, c, c + 1, c - 1, c) for i, c in enumerate(closes)]
        self.assertEqual(trend(bars, RULES, "daily")["cross"], "death cross")

    def test_t04_no_retest(self):
        self.assertEqual(breakout()["status"], "WAIT")

    def test_t05_ready(self):
        self.assertEqual(ready()["status"], "READY")

    def test_t06_extension(self):
        result = advance(ready(), levels(),
                         [bar(2, 101, 102, 101, 102), bar(3, 103, 105, 103, 104)],
                         evidence(rv=1.2), RULES)
        self.assertEqual(result["status"], "EXTENDED")

    def test_t07_remaining_reward(self):
        self.assertEqual(ready(target=105)["status"], "EXTENDED")
        self.assertAlmostEqual(reward_risk(161, 156, 175, 1), 2.8)
        self.assertAlmostEqual(reward_risk(166, 156, 175, 1), 0.9)

    def test_t08_invalidation_preempts_confirmation(self):
        result = advance(ready(), levels(),
                         [bar(2, 101, 102, 100, 102), bar(3, 102, 103, 97, 102)],
                         evidence(), RULES)
        self.assertEqual(result["status"], "INVALIDATED")
        self.assertEqual(result["invalidation_level"], 98)

    def test_t09_effort_without_result(self):
        bars = [bar(i, 100, 102, 98, 101) for i in range(22)]
        bars.append(bar(22, 100, 100.5, 99.5, 100.05, 200))
        self.assertIn("limited result", volume(bars, RULES)["observation"])

    def test_t10_missing_sma(self):
        bars = [bar(i, 100, 102, 98, 101) for i in range(70)]
        self.assertIsNone(trend(bars, RULES, "daily")["slow_sma"])

    def test_t11_incomplete_candle(self):
        session, = sessions(date(2026, 12, 23), date(2026, 12, 23))
        raw = {session.start + offset * 30 * MINUTE: Prices(100, 130, 99, 120, 10)
               for offset in range(8)}
        _, bars = aggregate([session], {}, raw, 30, session.start + 239 * MINUTE)
        self.assertEqual(bars, [])
        del raw[session.start + 30 * MINUTE]
        _, bars = aggregate([session], {}, raw, 30, session.end)
        self.assertEqual(bars, [])

    def test_schwab_daily_keys_use_exchange_dates_and_intraday_uses_open_time(self):
        def payload(stamp):
            return {"candles": [{"datetime": int(stamp.timestamp() * 1000),
                                 "open": 100, "high": 102, "low": 99, "close": 101,
                                 "volume": 1234}]}

        daily_stamp = datetime(2026, 12, 28, 5, tzinfo=UTC)
        intraday_stamp = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)
        self.assertEqual(
            schwab_candles(payload(daily_stamp), daily=True),
            {date(2026, 12, 28): Prices(100, 102, 99, 101, 1234)},
        )
        self.assertEqual(
            schwab_candles(payload(intraday_stamp), daily=False),
            {intraday_stamp: Prices(100, 102, 99, 101, 1234)},
        )
    def test_t12_stale_blocks_persistence(self):
        schedule = sessions(date(2026, 11, 1), date(2026, 12, 23))
        with TemporaryDirectory() as root:
            repo = Repository(Path(root) / "test.sqlite")
            self.addCleanup(repo.db.close)
            state, results = analyze_symbol(repo, "SPY", ({}, {}, 30), schedule[-1].end,
                                            schedule, RULES, "test", schedule[-1].end)
            self.assertIn("Missing candles", state)
            self.assertEqual(results, [])
            self.assertIsNone(repo.latest("SPY"))

    def test_t13_duplicate_candle_and_t14_restart(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "test.sqlite"
            repo = Repository(path)
            self.addCleanup(repo.db.close)
            stamp = START.isoformat()
            signal = dict(ready(), signal_id="abc", symbol="SPY", candle_timestamp=stamp,
                          daily_bias="bullish", four_hour_bias="bullish",
                          wyckoff_classification="markup", wyckoff_confidence="low")
            with repo.db:
                self.assertTrue(repo.scan("SPY", stamp, {}, {}))
                repo.save(signal, None, RULES, START, False)
                self.assertFalse(repo.scan("SPY", stamp, {}, {}))
            repo.db.close()
            repo = Repository(path)
            self.addCleanup(repo.db.close)
            self.assertEqual(repo.active("SPY")["A"]["signal_id"], "abc")
            self.assertEqual(repo.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 1)
            self.assertEqual(repo.db.execute("SELECT count(*) FROM transitions").fetchone()[0], 1)

    def test_t15_early_close_holiday_and_volume_slots(self):
        session, = sessions(date(2026, 12, 24), date(2026, 12, 25))
        self.assertEqual(session.end.astimezone(CT).hour, 12)
        self.assertEqual([(slot, (end - start) // MINUTE) for slot, start, end in session.slots()],
                         [("open", 210)])
        bars = [bar(i, 100, 102, 98, 101) for i in range(20)]
        bars.append(bar(20, 100, 102, 98, 101, 200, minutes=210, session=210))
        self.assertIsNone(relative_volume(bars, RULES))

    def test_t16_bearish_break_and_retest(self):
        broken = advance(None, levels("C", 84),
                         [bar(0, 101, 101.5, 99.5, 100), bar(1, 100, 100.3, 97.8, 98)],
                         evidence("bearish", 2, 0.1), RULES)
        self.assertEqual(broken["status"], "WAIT")
        result = advance(broken, levels("C", 84),
                         [bar(1, 98, 99.2, 97.8, 99), bar(2, 99, 99.2, 97.8, 98)],
                         evidence("bearish", 0.8, 0.15), RULES)
        self.assertEqual(result["status"], "READY")

    def test_t17_extended_requires_new_retest(self):
        extended = advance(ready(), levels(),
                           [bar(2, 101, 102, 101, 102), bar(3, 104, 106, 104, 105)],
                           evidence(), RULES)
        self.assertEqual(extended["status"], "EXTENDED")
        self.assertEqual(ready(extended, 4)["status"], "READY")

    def test_t18_terminal_id_and_new_setup(self):
        with TemporaryDirectory() as root:
            repo = Repository(Path(root) / "test.sqlite")
            self.addCleanup(repo.db.close)
            signal = dict(ready(), signal_id="old", symbol="SPY", candle_timestamp=START.isoformat(),
                          daily_bias="bullish", four_hour_bias="bullish",
                          wyckoff_classification="markup", wyckoff_confidence="low",
                          reason_codes=["structural_invalidation_touched"], status="INVALIDATED")
            with repo.db:
                repo.save(signal, None, RULES, START, False)
                self.assertEqual(repo.active("SPY"), {})
                repo.save(dict(signal, signal_id="new", status="WATCH"), None, RULES, START, False)
            self.assertEqual(repo.active("SPY")["A"]["signal_id"], "new")
            self.assertEqual(repo.db.execute("SELECT status FROM signals WHERE signal_id='old'").fetchone()[0],
                             "INVALIDATED")

    def test_t19_replay_prefix_invariance(self):
        schedule = sessions(date(2026, 8, 3), date(2026, 10, 5))
        raw_daily, raw_intra = {}, {}
        for index, session in enumerate(schedule):
            close = 100 + 0.05 * index + 2 * math.sin(index / 3)
            raw_daily[session.day] = Prices(close, close + 2, close - 2, close, 1300)
            for minute in range(0, session.minutes, 30):
                stamp = session.start + minute * MINUTE
                value = close + math.sin(minute / 90)
                raw_intra[stamp] = Prices(value, value + 0.8, value - 0.8, value, 100)
        with TemporaryDirectory() as root:
            left = Repository(Path(root) / "first.sqlite")
            right = Repository(Path(root) / "full.sqlite")
            self.addCleanup(left.db.close)
            self.addCleanup(right.db.close)
            prefix = list(schedule[-5].slots())[0][2]
            for repo, cutoff in ((left, prefix), (right, schedule[-1].end)):
                state, _ = analyze_symbol(repo, "SPY", (raw_daily, raw_intra, 30), cutoff,
                                          schedule, RULES, "fixture", cutoff, replay=True)
                self.assertEqual(state, "ok")
            for table in ("scans", "transitions"):
                query = f"SELECT * FROM {table} WHERE candle<=? ORDER BY candle"
                first = [tuple(row) for row in left.db.execute(query, (prefix.isoformat(),))]
                full = [tuple(row) for row in right.db.execute(query, (prefix.isoformat(),))]
                self.assertTrue(first)
                self.assertEqual(first, full)
            days, _ = expected(schedule, prefix)
            self.assertEqual(days[-1], schedule[-6].end)

    def test_t20_intrabar_ambiguity(self):
        signal = dict(ready(), reference_price=102)
        result = outcome(signal, bar(4, 103, 117, 97, 110), {})
        self.assertEqual(result["outcome"], "ambiguous")
        self.assertEqual(result["mfe"], 15)
        self.assertEqual(result["mae"], 5)

    def test_t21_delivery_failure_retries(self):
        with TemporaryDirectory() as root:
            repo = Repository(Path(root) / "test.sqlite")
            self.addCleanup(repo.db.close)
            with repo.db:
                repo.alert("first", "SPY", "normal", "first", START, 60, True)
                repo.alert("second", "SPY", "normal", "second", START, 60, True)
                repo.alert("third", "SPY", "high", "invalidation", START, 60, True)
            sent = []
            repo.deliver(lambda _: (_ for _ in ()).throw(OSError()), START)
            states = dict(repo.db.execute("SELECT event_id,status FROM alerts"))
            self.assertEqual(states, {"first": "retry", "second": "cooldown", "third": "retry"})
            repo.deliver(sent.append, START + timedelta(minutes=3))
            self.assertEqual(sent, ["invalidation", "first"])

    def test_t22_provider_failure(self):
        with TemporaryDirectory() as root:
            repo = Repository(Path(root) / "test.sqlite")
            self.addCleanup(repo.db.close)
            with patch("swing_signal_engine.scanner.safe_history", side_effect=TimeoutError()):
                self.assertEqual(run_scan(repo, {"SPY": "index"}, RULES, 30, START), 0)
            self.assertIsNone(repo.latest("SPY"))
            self.assertEqual(repo.db.execute("SELECT priority FROM alerts").fetchone()[0], "warning")

    def test_t24_no_execution_imports(self):
        source = DEFAULTS.parent / "swing_signal_engine"
        allowed_external = {"exchange_calendars", "httpx"}
        import sys
        for path in source.glob("*.py"):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    self.assertIn(name.split(".")[0], sys.stdlib_module_names | allowed_external)
            self.assertNotRegex(path.read_text(), r"submit_order|place_order|account_v2|trader/v1")

    def test_pullback_requires_renewed_demand(self):
        pullback = advance(None, levels("B"), [bar(0, 102, 103, 102, 103), bar(1, 102, 102, 100, 100.5)],
                           evidence(rv=0.7), RULES)
        self.assertEqual(pullback["status"], "WAIT")
        recovery = advance(pullback, levels("B"),
                           [bar(1, 102, 102, 100, 100.5), bar(2, 101.6, 102.2, 101.6, 102.1)],
                           evidence(rv=1.0), RULES)
        self.assertEqual(recovery["status"], "READY")

    def test_pivots_require_right_window(self):
        bars = [bar(i, 100, 102, 98, 101) for i in range(20)]
        bars.append(bar(20, 100, 120, 98, 101))
        self.assertEqual(zones(bars, "4H", RULES), [])
        bars.extend(bar(i, 100, 102, 98, 101) for i in (21, 22, 23))
        zone, = zones(bars, "4H", RULES)
        self.assertEqual(zone.confirmed_dates, (bars[-1].end.isoformat(),))


if __name__ == "__main__":
    unittest.main()
