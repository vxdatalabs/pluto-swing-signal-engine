# Pluto Swing Signal Engine

A local, signal-only research application for swing-trade setups. It combines daily directional context with completed regular-session 4H candles, then explains whether a setup has enough evidence to progress from WATCH or WAIT to READY. This portfolio edition includes a reproducible synthetic-data demo and an optional, read-only Schwab history adapter.

## What it demonstrates

- **Market-data engineering.** Validate OHLCV, align candles to US exchange sessions, account for early closes and daylight saving time, and reject incomplete intraday aggregates.
- **Technical analysis.** Combine daily and intraday bias, SMA and ATR, confirmed pivot zones, comparable relative volume, and provisional Wyckoff evidence. Four setup families cover breakouts, pullbacks, breakdowns, and rejections.
- **Signal lifecycle.** Track WATCH, WAIT, READY, EXTENDED, and INVALIDATED. Show the entry zone, invalidation level, targets, reward-to-risk, and the confirmation checks that passed or failed.
- **Operational safety.** Serialize scans targeting the same database, pace dashboard history requests, handle provider errors, and suppress actionable results when freshness or readiness checks fail.
- **Research persistence.** SQLite records decision inputs, setup IDs, transitions, deduplicated local alerts, and hypothetical outcomes. On-demand history uses a separate database.

## Architecture

```mermaid
flowchart LR
  CSV["Synthetic or supplied CSV"] --> Ingest["Validate OHLCV"]
  Schwab["Schwab price-history GET"] --> Safe["Pacing and provider error handling"]
  Safe --> Ingest
  Ingest --> Bars["Exchange calendar and completed daily / 4H candles"]
  Bars --> Analysis["Trend, pivots, volume, Wyckoff, ATR"]
  Analysis --> Setups["Setup rules and state transitions"]
  Setups --> Watch["Watchlist SQLite store"]
  Setups --> Demand["On-demand SQLite store"]
  Watch --> UI["Local browser dashboard"]
  Demand --> UI
  Watch --> Research["CLI research report and replay"]
```

The Python core uses `exchange-calendars` for session boundaries, `httpx` for optional HTTPS requests, and `sqlite3` for persistence. The dashboard uses a small local HTTP server and plain HTML, CSS, and JavaScript. Tests use `unittest`, temporary databases, and mocked HTTP responses.

## Run the offline dashboard

Use Python 3.11 or later. The demo has been verified with Python 3.13 on macOS.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m examples.generate_demo
python -m swing_signal_engine.scanner browser
```

Open the local dashboard at [127.0.0.1:8765](http://127.0.0.1:8765) if your browser does not open automatically. Use `browser --port 8766` if port 8765 is occupied. **Run scan** refreshes the 40-symbol table. Select a symbol to inspect its bias, zones, and setup details. Under **On-Demand Analysis**, enter **XOM**, which the generator supplies outside the permanent watchlist. **Clear result** clears the panel while keeping the symbol’s setup history. The synthetic generator takes an optional `--through YYYY-MM-DD` for repeatable dated fixtures and refuses to overwrite existing files.

The dashboard uses America/Chicago timestamps. A standard US session yields an 8:30 a.m.–12:30 p.m. bar and a 12:30–3:00 p.m. closing bar. An early close uses its own calendar boundary. The default publication buffer is 15 minutes.

## Watchlist

| Group | Symbols |
|---|---|
| Broad market and financials | SPY, QQQ, IWM, JPM |
| Technology, semiconductors, and media | NVDA, MU, TSLA, AMZN, AAPL, GOOGL, AMD, AVGO, META, MSFT, PLTR, APP, ARM, ALAB, CRDO, NBIS, RDDT, SNDK, INTC, NFLX |
| Cybersecurity | PANW, CRWD, S |
| Additional equities | SPCX, ANT, COIN, MSTR, HOOD, RKLB, ASTS, IONQ, RGTI, SOFI, TEM, OKLO, SMR |

The ticker list is configuration. The demo generates fictional OHLCV for all 40 watchlist symbols plus XOM. Live Schwab coverage and history readiness for PANW, CRWD, and S are pending supervised validation. [Watchlist configuration](config/watchlist.json)

## Optional Schwab market data

The standalone adapter calls Schwab’s equity and ETF price-history endpoint using a user-supplied, already-issued access token. It uses daily and native 15-minute regular-session OHLCV. Authorization and token issuance remain with the operator’s own approved Schwab application. The adapter has no token-file dependency or token-renewal flow. This portfolio adapter is mocked in tests and awaits live validation. [Schwab Developer Portal](https://developer.schwab.com/products/trader-api--individual) · [Price-history reference](https://schwab-py.readthedocs.io/en/stable/client.html#price-history)

Use a separate local configuration. The example only creates files under the ignored `var/` directory.

```sh
mkdir -p var/schwab-config
cp config/watchlist.json var/schwab-config/
python - <<'PY'
import json
from pathlib import Path

rules = json.loads(Path("config/signal_rules.json").read_text())
rules.update(provider="schwab", database="var/schwab-signals.sqlite")
Path("var/schwab-config/signal_rules.json").write_text(json.dumps(rules, indent=2))
PY
```

Supply these environment variables from your local credential manager or shell. The values below are placeholders. Set the capacity acknowledgement only after checking the app's shared market-data capacity.

| Environment variable | Example placeholder |
|---|---|
| `PLUTO_ENABLE_SCHWAB_HISTORY` | `1` |
| `PLUTO_CONFIRM_HISTORY_CAPACITY` | `1` |
| `PLUTO_SCHWAB_ACCESS_TOKEN` | `<access token from your approved Schwab application>` |
| `PLUTO_SCHWAB_ACCESS_EXPIRES_AT` | `<expiration as Unix epoch seconds>` |

To open a supervised dashboard with the separate configuration, use `python -m swing_signal_engine.scanner --config var/schwab-config browser`. Keep credentials in process environment variables and generated state under `var/`. [Security and data handling](docs/SECURITY.md)

## Testing and limits

```sh
python -m unittest discover -s tests -v
python -m swing_signal_engine.scanner validate
```

The second command checks coverage against the default CSV configuration after generating demo files. Offline tests cover session boundaries, stale inputs, incomplete aggregates, state transitions, replay causality, deduplication, on-demand isolation, contention, and mocked authorization and rate-limit failures. The originating operational build passed 44 offline tests. This standalone edition passed **39 offline tests** in a clean Python 3.13 environment. Its end-to-end fixture checked all 40 watchlist symbols and a separate XOM on-demand scan with outbound HTTP blocked.

The engine evaluates the underlying equity or ETF and produces research signals. Historical and synthetic outcomes are hypothetical. Venue coverage, revisions, and volume definitions can vary by provider. A short price history can prevent readiness, and a same-candle target/stop touch can leave the outcome ambiguous. The standalone adapter uses operator-confirmed capacity and process-local rate-limit handling. Shared applications require their own coordination. The dashboard is a local tool and binds to loopback.

## License

Released under the [MIT License](LICENSE). The Wyckoff chart-labeler data model retains its [original MIT notice](docs/WYCKOFF-LICENSE).
