import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from examples.generate_demo import generate
from swing_signal_engine.browser import read_watchlist
from swing_signal_engine.data import CT, UTC
from swing_signal_engine.scanner import DEFAULTS, run_scan, settings
from swing_signal_engine.storage import Repository


class SyntheticDemo(unittest.TestCase):
    def test_full_watchlist_and_on_demand_run_without_network(self):
        rules, watchlist = settings(DEFAULTS)
        now = datetime(2026, 12, 29, 15, 30, tzinfo=CT).astimezone(UTC)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            generate(root / "import", now.astimezone(CT).date(), [*watchlist, "XOM"])
            path = root / "watchlist.sqlite"
            on_demand = root / "on-demand.sqlite"
            config = dict(rules, provider="csv", csv_directory=str(root / "import"))
            repo, scratch = Repository(path), Repository(on_demand)
            with closing(repo.db), closing(scratch.db):
                with patch("httpx.Client.send", side_effect=AssertionError("offline fixture sent HTTP")) as send:
                    with redirect_stdout(StringIO()):
                        self.assertEqual(run_scan(repo, watchlist, config, 30, now), 37)
                        self.assertEqual(run_scan(scratch, {"XOM": "On-demand"}, config, 30, now,
                                                  coordination_path=path), 1)
                    send.assert_not_called()
                self.assertIsNone(repo.latest("XOM"))
                self.assertIsNotNone(scratch.latest("XOM"))
                self.assertIsNone(scratch.latest("SPY"))
            cutoff = now - timedelta(minutes=config["publication_delay_minutes"])
            rows = read_watchlist(path, watchlist, cutoff)
            self.assertEqual(sum(row["data_current"] for row in rows), 37)
