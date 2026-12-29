import json
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from swing_signal_engine import browser
from swing_signal_engine.data import CT
from swing_signal_engine.storage import Repository


class WatchlistCounts(unittest.TestCase):
    def test_data_current_and_history_ready_are_separate(self):
        cutoff = datetime(2026, 12, 29, 12, 24, tzinfo=CT)
        stamp = "2026-12-28T21:00:00+00:00"
        watchlist = dict.fromkeys(("SPY", "ANT", "GOOGL", "RDDT", "NFLX"), "fixture")
        with TemporaryDirectory() as root:
            path = Path(root) / "signals.sqlite"
            with closing(Repository(path).db) as db, db:
                for symbol in ("SPY", "ANT", "GOOGL", "NFLX"):
                    data = {"daily": {"ready_history": symbol != "ANT", "fast_period": 50},
                            "local": {"ready_history": True}}
                    db.execute("INSERT INTO scans VALUES(?,?,'complete',?,'unused')",
                               (symbol, stamp, json.dumps(data)))
                    state = ("Stale data (provider revised completed inputs)"
                             if symbol in ("GOOGL", "NFLX") else "ok")
                    db.execute("INSERT INTO health VALUES(?,?,?)", (symbol, state, cutoff.isoformat()))

            rows = browser.read_watchlist(path, watchlist, cutoff, {"unattempted_symbols": ["NFLX"]})
            fields = ("data_current", "history_ready", "insufficient_history", "failed")
            self.assertEqual([sum(row[key] for row in rows) for key in fields], [2, 1, 1, 1])
            self.assertEqual(rows[1]["state"], "Insufficient history (requires 50 completed daily candles)")
            self.assertIn("provider revised", rows[2]["state"])
            self.assertEqual(rows[3]["state"], "No saved scan")
            self.assertTrue(rows[4]["state"].startswith("Not attempted"))
            pending = browser.read_watchlist(path, watchlist, cutoff, {"running": True})
            self.assertTrue(all(not row[key] for row in pending for key in fields))
            expired = browser.read_watchlist(path, watchlist, cutoff + timedelta(minutes=20))
            self.assertFalse(expired[0]["data_current"])
            self.assertFalse(expired[0]["failed"])
