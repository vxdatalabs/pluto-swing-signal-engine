"""Generate deterministic synthetic regular-session OHLCV for the CSV adapter."""

import argparse
import csv
import hashlib
import math
from datetime import date, datetime, timedelta
from pathlib import Path

from swing_signal_engine.data import ET, MINUTE, sessions

HEADER = ("timestamp", "open", "high", "low", "close", "volume")


def write_csv(path, rows):
    with path.open("x", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADER)
        writer.writerows(rows)


def generate(directory, last, watchlist):
    schedule = sessions(last - timedelta(days=470), last)
    directory.mkdir(parents=True, exist_ok=True)
    for symbol in watchlist:
        seed = int.from_bytes(hashlib.sha256(symbol.encode()).digest()[:3])
        base = 25 + seed % 140
        daily, intraday = [], []
        previous = float(base)
        for index, session in enumerate(schedule):
            center = base + index * (0.03 + (seed % 7) / 120) + 5 * math.sin(index / 5 + seed % 13)
            opening = previous + math.sin(index + seed % 3) / 4
            parts = []
            for offset in range(session.minutes // 30):
                fraction = (offset + 1) / (session.minutes // 30)
                close = opening + (center - opening) * fraction + math.sin(5 * fraction) / 3
                start = parts[-1][3] if parts else opening
                volume = 25_000 + (seed + index * 599 + offset * 211) % 20_000
                parts.append((start, max(start, close) + 0.30, min(start, close) - 0.30, close, volume))
            previous = parts[-1][3]
            daily.append((session.day.isoformat(), opening, max(row[1] for row in parts),
                          min(row[2] for row in parts), previous, sum(row[4] for row in parts)))
            if index >= len(schedule) - 50:
                intraday.extend(((session.start + 30 * offset * MINUTE).isoformat(), *row)
                                for offset, row in enumerate(parts))
        write_csv(directory / f"{symbol}.daily.csv", daily)
        write_csv(directory / f"{symbol}.intraday.csv", intraday)


def main():
    import json

    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Generates the configured watchlist plus XOM for the on-demand demo.",
    )
    parser.add_argument("--directory", type=Path, default=Path("var/import"))
    parser.add_argument("--through", type=date.fromisoformat, default=datetime.now(ET).date())
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    watchlist = json.loads((root / "config/watchlist.json").read_text())
    symbols = (*watchlist, "XOM")
    generate(args.directory, args.through, symbols)
    print(f"Synthetic OHLCV generated for {len(symbols)} symbols in {args.directory}")


if __name__ == "__main__":
    main()
