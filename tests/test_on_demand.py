import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from swing_signal_engine import browser, on_demand, schwab_history
from swing_signal_engine.data import ET, UTC, expected, sessions
from swing_signal_engine.scanner import DEFAULTS, run_scan, settings
from swing_signal_engine.storage import Repository

RULES, WATCHLIST = settings(DEFAULTS)


class OnDemandSafety(unittest.TestCase):
    def test_symbol_normalization(self):
        self.assertEqual(on_demand.normalize_symbol("  brk/b "), "BRK/B")
        self.assertEqual(on_demand.normalize_symbol("qqq"), "QQQ")
        for bad in (None, " ", "$SPX", "/ES", "SPY 261231", "SPY?x", "A"*16, "ß"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                on_demand.normalize_symbol(bad)

    def test_pacer_includes_idle_check_before_start(self):
        clock = [20.0]

        def advance(seconds):
            clock[0] += seconds

        pacer = on_demand.HistoryPacer()
        with patch.object(on_demand, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(on_demand, "sleep", side_effect=advance):
            pacer.wait()
            pacer.wait(lambda: advance(0.3))
            self.assertAlmostEqual(pacer.last_start, 22.35)
            pacer.wait()
            self.assertAlmostEqual(pacer.last_start, 24.40)

    def test_live_capacity_requires_operator_confirmation(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(schwab_history.MarketDataError, "capacity"):
                on_demand.ensure_idle()
        with patch.dict(os.environ, {"PLUTO_CONFIRM_HISTORY_CAPACITY": "1"}, clear=True):
            on_demand.ensure_idle()

    def test_same_store_cli_scan_is_excluded_by_dashboard_slot(self):
        with TemporaryDirectory() as root:
            path = Path(root).resolve() / "permanent.sqlite"
            repo = Repository(path)
            self.addCleanup(repo.db.close)
            with on_demand.scan_slot(path), patch("swing_signal_engine.scanner.safe_history") as fetch:
                with self.assertRaisesRegex(schwab_history.MarketDataError, "already running"):
                    run_scan(repo, {"SPY": "Index"}, RULES, 15, datetime.now(UTC), deliver_alerts=False)
                fetch.assert_not_called()
                child = subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import sys
from swing_signal_engine.on_demand import BUSY, scan_slot
from swing_signal_engine.schwab_history import MarketDataError
try:
    with scan_slot(Path(sys.argv[1])):
        sys.exit(1)
except MarketDataError as error:
    sys.exit(0 if error.status == BUSY else 2)
""", str(path)], capture_output=True, timeout=5)
                self.assertEqual(child.returncode, 0, child.stderr.decode())

    def test_schwab_failures_use_existing_classes_and_no_unvalidated_history(self):
        auth = schwab_history.Authorization("fixture-only", (1, 1))
        for code, payload, label in (
            (400, {}, "Symbol unavailable"), (404, {}, "Symbol unavailable"),
            (200, {"symbol": "QQQ", "candles": []}, "Symbol unavailable"),
            (401, {}, schwab_history.AUTH_REQUIRED), (403, {}, schwab_history.ACCESS_DENIED),
            (429, {}, schwab_history.RATE_LIMITED),
        ):
            with self.subTest(code=code):
                client = Mock()
                client.get.return_value = httpx.Response(code, json=payload)
                idle = Mock()
                pacer = Mock()
                pacer.wait.side_effect = lambda check: check()
                with patch.object(schwab_history, "shared_authorization", return_value=auth), \
                     patch.object(schwab_history.httpx, "Client") as transport, \
                     patch.object(schwab_history, "rate_limit_until", 0.0), \
                     schwab_history.dashboard_history(pacer, idle):
                    transport.return_value.__enter__.return_value = client
                    with self.assertRaisesRegex(schwab_history.MarketDataError, label):
                        schwab_history.history_payloads("SPY", datetime.now(UTC))
                self.assertGreaterEqual(idle.call_count, 2)
                self.assertEqual(client.get.call_count, 1)

    def test_dashboard_routes_exclude_overlap_and_reuse_isolated_state(self):
        with TemporaryDirectory() as root:
            path = Path(root).resolve() / "permanent.sqlite"
            scratch = path.with_name("permanent-on-demand.sqlite")
            now = datetime(2026, 12, 29, 21, 30, tzinfo=UTC)
            cutoff = now - timedelta(minutes=RULES["publication_delay_minutes"])
            day = cutoff.astimezone(ET).date()
            _, ends = expected(sessions(day-timedelta(days=14), day), cutoff)
            stamp = ends[-1].isoformat()
            calls = []
            pending = []
            testcase = self

            def scanner(repo, symbols, rules, interval, observed, **options):
                symbol = next(iter(symbols))
                db = Path(repo.db.execute("PRAGMA database_list").fetchone()[2])
                calls.append((symbol, db))
                if db == scratch:
                    testcase.assertEqual(options["coordination_path"], path)
                    testcase.assertFalse(options["deliver_alerts"])
                    previous = repo.active(symbol)
                    if previous:
                        testcase.assertEqual(previous["A"]["signal_id"], "preserved")
                    if calls.count((symbol, db)) == 3:
                        state = "Stale data (provider revised completed inputs)"
                        repo.health(symbol, state, now, False)
                        options["outcomes"][symbol] = state
                        return
                    with repo.db:
                        repo.scan(symbol, stamp, {}, {})
                        repo.db.execute(
                            """INSERT OR IGNORE INTO signals VALUES('preserved',?,'A','WAIT',
                            '{"signal_id":"preserved","setup_type":"A","status":"WAIT"}')""", (symbol,)
                        )
                    repo.health(symbol, "ok", now, False)
                options["outcomes"][symbol] = "ok"

            class Worker:
                def __init__(self, target, daemon, args=()):
                    self.target, self.args = target, args
                def start(self):
                    pending.append(lambda: self.target(*self.args))

            class Server:
                server_port = 8765

                def __init__(self, address, handler):
                    self.handler = handler

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    pass

                def serve_forever(self):
                    def request(method, route, payload=None, token=None):
                        handler = object.__new__(self.handler)
                        body = json.dumps(payload).encode() if payload is not None else b""
                        handler.path = route
                        handler.rfile = io.BytesIO(body)
                        handler.headers = {"Host": "127.0.0.1:8765", "X-Pluto-Token": token,
                                           "Content-Length": str(len(body))}
                        response = Mock()
                        handler.reply = response
                        getattr(handler, method)()
                        return response.call_args.args

                    token = request("do_GET", "/api/instance")[1]["token"]
                    endpoint = "/api/on-demand"
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": "QQQ"})[0], 403)
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": "QQQ"}, token)[0], 409)
                    pending.pop()()
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": "/ES"}, token)[0], 400)
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": " qqq "}, token)[0], 202)
                    testcase.assertEqual(request("do_POST", "/api/scan", token=token)[0], 409)
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": "DIA"}, token)[0], 409)
                    testcase.assertTrue(request("do_GET", "/api/results")[1]["on_demand"]["running"])
                    pending.pop()()
                    result = request("do_GET", "/api/results")[1]
                    testcase.assertEqual(len(result["watchlist"]), 40)
                    testcase.assertEqual(result["on_demand"]["result"]["setups"][0]["signal_id"], "preserved")
                    testcase.assertIsNotNone(result["on_demand"]["completed_at"])
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": "QQQ"}, token)[0], 202)
                    pending.pop()()
                    testcase.assertEqual(request("do_POST", endpoint, {"symbol": "QQQ"}, token)[0], 202)
                    pending.pop()()
                    stale = request("do_GET", "/api/results")[1]["on_demand"]["result"]
                    testcase.assertEqual(stale["candle"], stamp)
                    testcase.assertIn("provider revised", stale["state"])
                    testcase.assertEqual(stale["setups"], [])

            with patch.object(browser, "ThreadingHTTPServer", Server), \
                 patch.object(browser, "Thread", Worker), patch.object(browser, "run_scan", scanner), \
                 patch.object(browser, "ensure_idle"), patch.object(browser, "datetime") as clock:
                clock.now.return_value = now
                browser.serve(path, WATCHLIST, RULES, 15, 8765, False)
            self.assertEqual(calls, [("SPY", path), ("QQQ", scratch), ("QQQ", scratch), ("QQQ", scratch)])
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("select count(*) from signals").fetchone()[0], 0)
