"""Serve the swing scanner's local results view."""
import json
import sqlite3
import webbrowser
from contextlib import closing
from datetime import datetime, timedelta
from errno import EADDRINUSE
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock, Thread

from .data import CT, ET, UTC, expected, sessions
from .on_demand import BUSY, HistoryPacer, ensure_idle, normalize_symbol
from .scanner import run_scan
from .schwab_history import STALE_DATA, MarketDataError, dashboard_history
from .storage import Repository, encode

ASSETS = Path(__file__).with_name("web")
ROUTES = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
}


def read_watchlist(path, watchlist, cutoff, status=None):
    status = status or {}
    today = cutoff.astimezone(ET).date()
    _, closes = expected(sessions(today - timedelta(days=14), today), cutoff)
    wanted = closes[-1].isoformat() if closes else None
    rows = []
    with closing(sqlite3.connect(":memory:") if not path.exists() else
                 sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for symbol, category in watchlist.items():
            row = {"symbol": symbol, "category": category, "context": None, "setups": [],
                   "candle": None, "checked": None, "state": "No saved scan"}
            failed = False
            if {"scans", "signals", "health"} <= tables:
                health = db.execute("SELECT state, updated_at FROM health WHERE symbol=?",
                                    (symbol,)).fetchone()
                scan = db.execute("SELECT candle, context FROM scans WHERE symbol=? ORDER BY candle DESC LIMIT 1",
                                  (symbol,)).fetchone()
                if health:
                    row["checked"] = health[1]
                if scan:
                    row["candle"], row["context"] = scan[0], json.loads(scan[1])
                    row["setups"] = [json.loads(record[0]) for record in db.execute(
                        "SELECT payload FROM signals WHERE symbol=? AND status!='INVALIDATED' ORDER BY setup_type",
                        (symbol,)
                    )]
                    if "transitions" in tables:
                        row["setups"].extend(json.loads(record[0]) for record in db.execute(
                            """SELECT t.payload FROM transitions t JOIN signals s USING(signal_id)
                               WHERE s.symbol=? AND t.candle=? AND t.status='INVALIDATED'
                               ORDER BY s.setup_type""", (symbol, scan[0])
                        ))
                if health and health[0] != "ok":
                    row["state"] = health[0]
                    failed = not health[0].startswith("Not attempted")
                elif scan and health:
                    row["state"] = "ok" if scan[0] == wanted else f"{STALE_DATA} (awaiting latest completed candle)"
                elif scan:
                    row["state"] = f"{STALE_DATA} (saved results have no feed verification)"
            if status.get("running"):
                row["state"] = "Scan in progress"
                failed = False
            elif symbol in status.get("unattempted_symbols", ()):
                if not row["state"].startswith("Not attempted"):
                    row["state"] = "Not attempted in the latest scan"
                failed = False
            context = row["context"] or {}
            row["data_current"] = row["state"] == "ok"
            row["history_ready"] = row["data_current"] and all(
                (context.get(frame) or {}).get("ready_history") is True for frame in ("daily", "local")
            )
            row["failed"] = failed
            row["insufficient_history"] = False
            for frame, label in (("daily", "daily"), ("local", "4H")):
                trend = context.get(frame)
                if row["state"] == "ok" and trend and trend.get("ready_history") is False:
                    row["insufficient_history"] = True
                    required = trend.get("fast_period")
                    row["state"] = (f"Insufficient history (requires {required} completed {label} candles)"
                                    if required else "Insufficient history")
            if row["state"] != "ok":
                row["setups"] = []
            rows.append(row)
    return rows


def request_existing_scan(port, instance):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        connection.request("GET", "/api/instance")
        response = connection.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(4096))
        if not isinstance(data, dict) or data.get("instance") != instance:
            return False
        connection.request("POST", "/api/scan", headers={"X-Pluto-Token": data["token"]})
        status = connection.getresponse().status
        if status == 409:
            raise MarketDataError(BUSY)
        return status == 202


def scan_summary(watchlist, outcomes):
    current = sum(state == "ok" for state in outcomes.values())
    unattempted = [symbol for symbol in watchlist if symbol not in outcomes or
                   outcomes[symbol].startswith("Not attempted")]
    failed = len(watchlist) - current - len(unattempted)
    label = "Scan complete" if current == len(watchlist) else "Partial scan" if current else "Scan failed"
    message = f"{label}. {current} current · {failed} failed · {len(unattempted)} not attempted."
    return {"running": False, "message": message, "current": current, "failed": failed,
            "unattempted_symbols": unattempted}


def serve(path, watchlist, rules, interval, port, open_browser):
    instance = sha256(encode([str(path.resolve()), list(watchlist.items()), rules, interval, "on-demand-v1"]).encode()).hexdigest()
    token = token_urlsafe(24)
    lock = Lock()
    job = {"running": False, "message": None}
    symbol_job = {"running": False}
    pacer = HistoryPacer()
    symbol_path = path.with_name(f"{path.stem}-on-demand.sqlite")

    def scan_once():
        outcomes = {}
        error_message = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            repo = Repository(path)
            check_capacity = ensure_idle if rules["provider"] == "schwab" else None
            with closing(repo.db), dashboard_history(pacer, check_capacity):
                run_scan(repo, watchlist, rules, interval, datetime.now(UTC), deliver_alerts=False,
                         outcomes=outcomes)
        except MarketDataError as error:
            error_message = str(error)
        except Exception as error:
            print(f"Swing scan interrupted ({type(error).__name__})", flush=True)
        finally:
            with lock:
                summary = scan_summary(watchlist, outcomes)
                if error_message:
                    summary["message"] = f"{error_message}. {summary['message']}"
                job.update(summary)

    def scan_symbol(symbol):
        outcomes = {}
        state = "Scan failed"
        try:
            check_capacity = ensure_idle if rules["provider"] == "schwab" else None
            if check_capacity:
                check_capacity()
            symbol_path.parent.mkdir(parents=True, exist_ok=True)
            repo = Repository(symbol_path)
            with closing(repo.db), dashboard_history(pacer, check_capacity):
                run_scan(repo, {symbol: "On-demand symbol"}, {**rules, "database": str(symbol_path)},
                         interval, datetime.now(UTC), deliver_alerts=False, outcomes=outcomes,
                         coordination_path=path)
                state = outcomes.get(symbol, state)
        except MarketDataError as error:
            state = str(error)
        except Exception as error:
            print(f"On-demand scan interrupted ({type(error).__name__})", flush=True)
        finally:
            with lock:
                symbol_job.update(running=False, state=state, completed_at=datetime.now(UTC).isoformat())

    def start_scan(symbol=None):
        with lock:
            if symbol_job["running"] or (symbol and job["running"]):
                return False
            if symbol:
                symbol_job.clear()
                symbol_job.update(running=True, symbol=symbol, id=token_urlsafe(12))
                Thread(target=scan_symbol, args=(symbol,), daemon=True).start()
            elif not job["running"]:
                job.clear()
                job.update(running=True, message=None)
                Thread(target=scan_once, daemon=True).start()
            return True

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, mime="application/json"):
            body = body if isinstance(body, bytes) else encode(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{mime}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def local_host(self):
            return self.headers.get("Host") in (f"127.0.0.1:{server.server_port}", f"localhost:{server.server_port}")

        def do_GET(self):
            if not self.local_host():
                self.reply(403, {"error": "Open the local dashboard URL."})
            elif self.path == "/api/instance":
                self.reply(200, {"instance": instance, "token": token})
            elif self.path == "/api/results":
                with lock:
                    status = dict(job)
                    on_demand = dict(symbol_job)
                cutoff = datetime.now(UTC) - timedelta(minutes=rules["publication_delay_minutes"])
                if on_demand.get("completed_at"):
                    symbol = on_demand["symbol"]
                    row, = read_watchlist(symbol_path, {symbol: "On-demand symbol"}, cutoff)
                    if on_demand["state"] != "ok":
                        row.update(state=on_demand["state"], setups=[])
                    on_demand["result"] = row
                self.reply(200, {"watchlist": read_watchlist(path, watchlist, cutoff, status),
                                 "job": status, "token": token, "timezone": CT.key,
                                 "provider": rules["provider"], "on_demand": on_demand})
            elif self.path in ROUTES:
                filename, mime = ROUTES[self.path]
                self.reply(200, (ASSETS / filename).read_bytes(), mime)
            else:
                self.reply(404, {"error": "Page not found."})

        def do_POST(self):
            if (not self.local_host() or self.headers.get("X-Pluto-Token") != token):
                self.reply(403, {"error": "Reload the dashboard and try again."})
                return
            symbol = None
            if self.path == "/api/on-demand":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 256:
                        raise ValueError
                    payload = json.loads(self.rfile.read(length))
                    symbol = normalize_symbol(payload.get("symbol") if isinstance(payload, dict) else None)
                except (ValueError, UnicodeError):
                    self.reply(400, {"error": "Enter a valid Schwab equity or ETF ticker."})
                    return
            elif self.path != "/api/scan":
                self.reply(404, {"error": "Page not found."})
                return
            if start_scan(symbol):
                self.reply(202, {"running": True})
            else:
                self.reply(409, {"error": f"{BUSY}. Wait for it to finish."})

        def log_message(self, *_):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as error:
        if error.errno != EADDRINUSE:
            raise
        try:
            reused = request_existing_scan(port, instance)
        except MarketDataError as busy:
            raise SystemExit(str(busy)) from None
        except (OSError, HTTPException, ValueError, KeyError):
            reused = False
        if not reused:
            raise SystemExit(f"Port {port} is used by a different service or dashboard configuration. "
                             "Stop that dashboard or pass --port with a free port.") from None
        url = f"http://127.0.0.1:{port}"
        print(f"Scan requested • {url}", flush=True)
        if open_browser:
            webbrowser.open(url)
        return
    with server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"Pluto Swing Signals • {url} • Ctrl+C to stop", flush=True)
        start_scan()
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
