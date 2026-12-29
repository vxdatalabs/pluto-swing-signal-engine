import os
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from swing_signal_engine import schwab_history as schwab
from swing_signal_engine.browser import read_watchlist, scan_summary
from swing_signal_engine.data import MINUTE, UTC, Prices, sessions
from swing_signal_engine.scanner import DEFAULTS, analyze_symbol, run_scan, settings
from swing_signal_engine.storage import Repository

NOW = datetime(2026, 12, 28, 19, 0, tzinfo=UTC)
RULES, _ = settings(DEFAULTS)
WATCHLIST = dict.fromkeys(("GOOD", "DENIED", "LIMIT", "SKIPPED"), "fixture")


class SchwabOperations(unittest.TestCase):
    def setUp(self):
        throttle = patch.object(schwab, "rate_limit_until", 0.0)
        throttle.start()
        self.addCleanup(throttle.stop)

    def test_live_history_fails_closed_without_opt_in_and_current_token(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(schwab.MarketDataError, schwab.ACCESS_DENIED):
                schwab.shared_authorization()
        env = {"PLUTO_ENABLE_SCHWAB_HISTORY": "1",
               "PLUTO_SCHWAB_ACCESS_TOKEN": "fixture-only",
               "PLUTO_SCHWAB_ACCESS_EXPIRES_AT": str(time.time() - 1)}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(schwab.MarketDataError, schwab.AUTH_REQUIRED):
                schwab.shared_authorization()
        env["PLUTO_SCHWAB_ACCESS_EXPIRES_AT"] = str(time.time() + 90)
        with patch.dict(os.environ, env, clear=True):
            authorization = schwab.shared_authorization()
            self.assertEqual(authorization.value, "fixture-only")
            self.assertNotIn("fixture-only", repr(authorization))

    def test_authentication_retries_only_with_new_generation(self):
        old = schwab.Authorization("fixture-old", (1, 10))
        new = schwab.Authorization("fixture-new", (1, 20))
        for replacement, statuses, expected, authorities in (
            (old, [401], schwab.AUTH_REQUIRED, [old.value]),
            (schwab.Authorization("fixture-different", old.generation), [401], schwab.AUTH_REQUIRED, [old.value]),
            (schwab.Authorization(old.value, new.generation), [401], schwab.AUTH_REQUIRED, [old.value]),
            (new, [401, 200, 401], schwab.AUTH_REQUIRED, [old.value, new.value, new.value]),
            (new, [200, 401, 200], None, [old.value, old.value, new.value]),
            (new, [403], schwab.ACCESS_DENIED, [old.value]),
            (new, [429], schwab.RATE_LIMITED, [old.value]),
        ):
            with self.subTest(statuses=statuses, replacement=replacement):
                client = Mock()
                client.get.side_effect = [httpx.Response(code, json={"candles": []},
                                                         headers={"Retry-After": "30"}) for code in statuses]
                with patch.object(schwab, "shared_authorization", side_effect=[old, replacement]) as bearer:
                    with patch.object(schwab.httpx, "Client") as transport:
                        transport.return_value.__enter__.return_value = client
                        if expected:
                            with self.assertRaisesRegex(schwab.MarketDataError, expected) as error:
                                schwab.history_payloads("SPY", NOW)
                            if expected == schwab.RATE_LIMITED:
                                self.assertIn("30 seconds", str(error.exception))
                        else:
                            schwab.history_payloads("SPY", NOW)
                self.assertEqual(bearer.call_count, 2 if 401 in statuses else 1)
                self.assertEqual([call.kwargs["headers"]["Authorization"] for call in client.get.call_args_list],
                                 [f"Bearer {value}" for value in authorities])

    def test_retry_after_blocks_new_history_without_touching_token(self):
        response = httpx.Response(429, headers={"Retry-After": "30"})
        with patch.object(schwab, "monotonic", return_value=100):
            with self.assertRaisesRegex(schwab.MarketDataError, "30 seconds"):
                schwab.check_status(response)
        with patch.object(schwab, "monotonic", return_value=110):
            with patch.object(schwab, "shared_authorization") as bearer:
                with self.assertRaisesRegex(schwab.MarketDataError, "20 seconds"):
                    schwab.history_payloads("SPY", NOW)
                bearer.assert_not_called()


class FailureObservability(unittest.TestCase):
    def test_revised_completed_candle_does_not_publish_cached_signals(self):
        schedule = sessions(date(2026, 11, 2), date(2026, 12, 28))
        close = next(schedule[-1].slots())[2]
        sample = Prices(100, 101, 99, 100, 20)
        daily = {session.day: sample for session in schedule}
        intra = {
            start + i * 15 * MINUTE: sample
            for session in schedule for _, start, end in session.slots()
            for i in range((end - start) // (15 * MINUTE))
        }
        with TemporaryDirectory() as root:
            repo = Repository(Path(root) / "fixture.sqlite")
            self.addCleanup(repo.db.close)
            args = (close, schedule, RULES, "schwab", NOW)
            self.assertEqual(analyze_symbol(repo, "SPY", (daily, intra, 15), *args)[0], "ok")
            self.assertEqual(analyze_symbol(repo, "SPY", (daily, intra, 15), *args), ("ok", []))
            before = repo.db.execute("SELECT candle, inputs FROM scans ORDER BY candle").fetchall()
            intra[close - 15 * MINUTE] = Prices(100, 101, 99, 100, 50)
            state, contexts = analyze_symbol(repo, "SPY", (daily, intra, 15), *args)
            self.assertIn("Stale data (provider revised", state)
            self.assertEqual(contexts, [])
            self.assertEqual(repo.db.execute("SELECT candle, inputs FROM scans ORDER BY candle").fetchall(), before)

    def test_missing_and_stale_candles_are_distinct(self):
        schedule = sessions(date(2026, 12, 23), date(2026, 12, 28))
        previous, short, current = schedule
        close = next(current.slots())[2]
        sample = Prices(100, 101, 99, 100, 20)
        daily = {previous.day: sample, short.day: sample}
        stale = {short.start: sample}
        incomplete = stale | {current.start + i * 15 * MINUTE: sample for i in range(16) if i != 4}
        repo = Mock()
        args = (close, schedule, RULES, "schwab", NOW)
        state, contexts = analyze_symbol(repo, "SPY", (daily, stale, 15), *args)
        self.assertIn(schwab.STALE_DATA, state)
        state, contexts = analyze_symbol(repo, "SPY", (daily, incomplete, 15), *args)
        self.assertIn("Missing candles (1 missing", state)
        self.assertFalse(contexts)
        repo.latest.assert_not_called()

    def test_partial_scan_preserves_cached_timestamp_and_hides_cached_setup(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "fixture.sqlite"
            repo = Repository(path)
            self.addCleanup(repo.db.close)
            stamped = "2026-12-28T18:30:00+00:00"
            with repo.db:
                for symbol in WATCHLIST:
                    repo.scan(symbol, stamped, {}, {})
                    repo.db.execute("INSERT INTO signals VALUES(?,?,?,?,?)", (
                        symbol, symbol, "A", "READY", '{"status":"READY"}'))
            outcomes = {}
            source = [None, schwab.MarketDataError(schwab.ACCESS_DENIED),
                      schwab.MarketDataError(schwab.RATE_LIMITED, "retry after 30 seconds")]
            with patch("swing_signal_engine.scanner.safe_history", side_effect=source) as fetch:
                with patch("swing_signal_engine.scanner.analyze_symbol", return_value=("ok", [])):
                    with patch("swing_signal_engine.scanner.display"):
                        good = run_scan(repo, WATCHLIST, RULES, 15, NOW,
                                        deliver_alerts=False, outcomes=outcomes)
            self.assertEqual(good, 1)
            self.assertEqual(fetch.call_count, 3)
            summary = scan_summary(WATCHLIST, outcomes)
            self.assertIn("1 current · 2 failed · 1 not attempted", summary["message"])
            rows = read_watchlist(path, WATCHLIST, NOW - timedelta(minutes=15), summary)
            self.assertTrue(rows[0]["setups"])
            self.assertIn("Access denied", rows[1]["state"])
            self.assertIn("30 seconds", rows[2]["state"])
            self.assertIn("Not attempted", rows[3]["state"])
            self.assertTrue(all(row["candle"] == stamped for row in rows))
            self.assertTrue(all(not row["setups"] for row in rows[1:]))
            pending = read_watchlist(path, WATCHLIST, NOW, {"running": True})
            self.assertTrue(all(not row["setups"] for row in pending))
