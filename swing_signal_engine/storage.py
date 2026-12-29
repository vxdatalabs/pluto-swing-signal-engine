"""Transactional snapshots, signal history, research observations and alert outbox."""
import json
import sqlite3
import zlib
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import mean

from .data import CT


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    symbol TEXT, candle TEXT, status TEXT, context TEXT NOT NULL, inputs BLOB NOT NULL,
    PRIMARY KEY(symbol,candle)
);
CREATE TABLE IF NOT EXISTS signals (
    signal_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, setup_type TEXT NOT NULL,
    status TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_setup
    ON signals(symbol,setup_type) WHERE status != 'INVALIDATED';
CREATE TABLE IF NOT EXISTS transitions (
    signal_id TEXT, candle TEXT, status TEXT, payload TEXT NOT NULL,
    PRIMARY KEY(signal_id,candle)
);
CREATE TABLE IF NOT EXISTS observations (
    signal_id TEXT, candle TEXT, basis TEXT, payload TEXT NOT NULL,
    PRIMARY KEY(signal_id,candle,basis)
);
CREATE TABLE IF NOT EXISTS health (
    symbol TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summaries (
    session TEXT, slot TEXT, created TEXT, payload TEXT NOT NULL,
    PRIMARY KEY(session,slot)
);
CREATE TABLE IF NOT EXISTS alerts (
    event_id TEXT PRIMARY KEY, symbol TEXT, priority TEXT, message TEXT, created TEXT,
    status TEXT, attempts INTEGER DEFAULT 0, next_attempt TEXT, error TEXT
);
"""


class Repository:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def latest(self, symbol):
        row = self.db.execute("SELECT max(candle) FROM scans WHERE symbol=?", (symbol,)).fetchone()
        return row[0]

    def active(self, symbol):
        rows = self.db.execute("SELECT payload FROM signals WHERE symbol=? AND status!='INVALIDATED'",
                               (symbol,))
        return {signal["setup_type"]: signal for signal in (json.loads(row[0]) for row in rows)}

    def scan(self, symbol, candle, context, inputs):
        result = self.db.execute("INSERT OR IGNORE INTO scans VALUES(?,?,?,?,?)",
                                 (symbol, candle, "complete", encode(context),
                                  zlib.compress(encode(inputs).encode())))
        return bool(result.rowcount)

    def save(self, signal, old, rules, observed_at, alerts_enabled):
        signal = dict(signal)
        old_status = old["status"] if old else None
        status = signal["status"]
        changed = old_status != status or (status == "WAIT" and old and
                                          bool(old.get("impulse")) != bool(signal.get("impulse")))
        key = signal["signal_id"]
        candle = signal["candle_timestamp"]
        event_id = f"{key}:{candle}"
        if changed:
            priority = ("high" if status in ("READY", "INVALIDATED") or
                        (status == "EXTENDED" and old_status == "READY")
                        else "low" if status == "WATCH" else "normal")
            message = format_signal(signal)
            signal["alert_delivery_status"] = self.alert(
                event_id, signal["symbol"], priority, message, observed_at,
                rules["cooldown_minutes"], alerts_enabled
            )
            signal["alert_event_id"] = event_id
        else:
            signal["alert_delivery_status"] = "no transition"
        payload = encode(signal)
        self.db.execute("""INSERT INTO signals VALUES(?,?,?,?,?)
                        ON CONFLICT(signal_id) DO UPDATE SET status=excluded.status,payload=excluded.payload""",
                        (key, signal["symbol"], signal["setup_type"], status, payload))
        if changed:
            self.db.execute("INSERT INTO transitions VALUES(?,?,?,?)", (key, candle, status, payload))
        return signal

    def alert(self, event_id, symbol, priority, message, now, cooldown, enabled):
        timestamp = now.isoformat()
        status = "pending" if enabled else "local"
        if enabled and priority in ("low", "normal"):
            earliest = (now - timedelta(minutes=cooldown)).isoformat()
            recent = self.db.execute("""SELECT 1 FROM alerts WHERE symbol=? AND priority=?
                                     AND status IN ('sent','pending','retry') AND created>?""",
                                     (symbol, priority, earliest)).fetchone()
            if recent:
                status = "cooldown"
        self.db.execute("INSERT OR IGNORE INTO alerts VALUES(?,?,?,?,?,?,0,?,NULL)",
                        (event_id, symbol, priority, message, timestamp, status, timestamp))
        return status

    def health(self, symbol, state, now, enabled):
        stamp = now.isoformat()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT state FROM health WHERE symbol=?", (symbol,)).fetchone()
            if row and row[0] == state:
                return
            self.db.execute("INSERT OR REPLACE INTO health VALUES(?,?,?)", (symbol, state, stamp))
            if state != "ok":
                self.alert(f"health:{symbol}:{stamp}", symbol, "warning", f"{symbol} — {state}",
                           now, 0, enabled)

    def evaluate(self, symbol, bar, contiguous):
        # Continue tracking after the setup lifecycle ends. First READY and
        # first EXTENDED each anchor a separate hypothetical observation.
        rows = self.db.execute("""SELECT t.signal_id,t.status,t.candle,t.payload
            FROM transitions t JOIN signals s USING(signal_id)
            WHERE s.symbol=? AND t.status IN ('READY','EXTENDED') AND t.candle<?
            AND NOT EXISTS (SELECT 1 FROM transitions p WHERE p.signal_id=t.signal_id
                            AND p.status=t.status AND p.candle<t.candle)""",
                               (symbol, bar.end.isoformat())).fetchall()
        for row in rows:
            last = self.db.execute("""SELECT payload FROM observations WHERE signal_id=? AND basis=?
                                   ORDER BY candle DESC LIMIT 1""", (row[0], row[1])).fetchone()
            prior = json.loads(last[0]) if last else {}
            if prior.get("outcome"):
                continue
            signal = json.loads(row[3])
            if signal["target_1"] is None:
                continue
            result = outcome(signal, bar, prior, contiguous)
            self.db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?)",
                            (row[0], bar.end.isoformat(), row[1], encode(result)))

    def deliver(self, sender, now):
        """Serialize delivery across scanner processes. Transport is at-least-once."""
        stamp = now.isoformat()
        while True:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute("""SELECT * FROM alerts WHERE status IN ('pending','retry')
                                      AND next_attempt<=? ORDER BY
                                      CASE priority WHEN 'high' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                                      created LIMIT 1""", (stamp,)).fetchone()
                if row is None:
                    return
                attempts = row["attempts"] + 1
                try:
                    sender(row["message"])
                except Exception as error:
                    delay = timedelta(minutes=min(60, 2 ** min(attempts, 6)))
                    status, retry, detail = "retry", (now + delay).isoformat(), type(error).__name__
                else:
                    status, retry, detail = "sent", stamp, None
                self.db.execute("""UPDATE alerts SET status=?,attempts=?,next_attempt=?,error=?
                                WHERE event_id=?""", (status, attempts, retry, detail, row["event_id"]))

    def report(self):
        groups = defaultdict(list)
        query = """SELECT s.*, (SELECT min(candle) FROM transitions
                                WHERE signal_id=s.signal_id AND status='READY') AS first_ready
                   FROM signals s"""
        for row in self.db.execute(query):
            groups["all"].append(row)
            groups[f"symbol/{row['symbol']}"].append(row)
            groups[f"setup/{row['setup_type']}"].append(row)
        report = {}
        for group, rows in groups.items():
            transitions, evaluations = defaultdict(set), defaultdict(list)
            confirmations, durations = [], []
            false_breakouts, breakout_impulses = 0, 0
            for row in rows:
                signal = json.loads(row["payload"])
                start = datetime.fromisoformat(signal["created_at"])
                durations.append((datetime.fromisoformat(signal["updated_at"]) - start).total_seconds() / 3600)
                if row["first_ready"]:
                    confirmations.append((datetime.fromisoformat(row["first_ready"]) - start).total_seconds() / 3600)
                false_breakouts += signal["false_breakout"]
                breakout_impulses += bool(signal["impulse"] and signal["breakout_level"] is not None)
                for state, in self.db.execute("SELECT status FROM transitions WHERE signal_id=?", (row[0],)):
                    transitions[state].add(row[0])
                for basis in ("READY", "EXTENDED"):
                    result = self.db.execute("""SELECT payload FROM observations WHERE signal_id=?
                                             AND basis=? ORDER BY candle DESC LIMIT 1""",
                                             (row[0], basis)).fetchone()
                    if result:
                        evaluations[basis].append(json.loads(result[0]))
            report[group] = {"unique_setups_by_state": {state: len(ids) for state, ids in transitions.items()},
                             "setups": len(rows), "fraction_reaching_ready": len(confirmations) / len(rows),
                             "false_breakouts": false_breakouts,
                             "breakout_impulses": breakout_impulses,
                             "false_breakout_fraction": (false_breakouts / breakout_impulses
                                                         if breakout_impulses else None),
                             "average_hours_to_ready": mean(confirmations) if confirmations else None,
                             "average_observed_duration_hours": mean(durations),
                             "hypothetical": {basis: summarize(values) for basis, values in evaluations.items()}}
        return report


def outcome(signal, bar, prior, contiguous=True):
    if not contiguous:
        return dict(prior, outcome="data gap")
    side = 1 if signal["direction"] == "bullish" else -1
    entry = signal["reference_price"]
    if side * (signal["target_1"] - entry) <= 0:
        return {"outcome": "target already passed at observation start"}
    favorable, adverse = (bar.high, bar.low) if side == 1 else (bar.low, bar.high)
    target = side * (favorable - signal["target_1"]) >= 0
    stop = side * (adverse - signal["invalidation_level"]) <= 0
    status = ("ambiguous" if target and stop else "target" if target else "invalidation" if stop else None)
    return {"mfe": max(prior.get("mfe", 0), side * (favorable - entry)),
            "mae": max(prior.get("mae", 0), side * (entry - adverse)), "outcome": status,
            "excursion_basis": "full completed candle including any terminal candle"}


def summarize(values):
    counts = defaultdict(int)
    for row in values:
        counts[row.get("outcome") or "open"] += 1
    excursions = [row for row in values if "mfe" in row]
    return {"outcomes": dict(counts), "average_mfe": mean(row["mfe"] for row in excursions) if excursions else None,
            "average_mae": mean(row["mae"] for row in excursions) if excursions else None}


def format_signal(signal):
    def price(value):
        return f"${value:.2f}" if value is not None else "unavailable"

    stamp = datetime.fromisoformat(signal["candle_timestamp"])
    checks = signal["confirmation_checks"]
    passed = ", ".join(key.replace("_", " ") for key, ok in checks.items() if ok) or "none"
    pending = ", ".join(key.replace("_", " ") for key, ok in checks.items() if not ok) or "none"
    low, high = map(price, signal["entry_zone"])
    target = price(signal["target_1"])
    second = price(signal["target_2"])
    trigger = signal["breakout_level"]
    trigger_text = (f" | Break {'above' if signal['direction'] == 'bullish' else 'below'} "
                    f"{price(trigger)}" if trigger is not None else "")
    rr = signal["reward_risk_ratio"]
    rr_label = f"{rr:.2f}:1" if rr is not None else "unavailable"
    reasons = ", ".join(reason.replace("_", " ") for reason in signal["reason_codes"])
    countertrend = " (countertrend)" if signal.get("countertrend") else ""
    reason = f" Reason — {reasons}." if signal["status"] == "INVALIDATED" else ""
    return (f"{signal['symbol']} {signal['status']} • Setup {signal['setup_type']} {signal['direction']}{countertrend}\n"
            f"Daily {signal['daily_bias']} | 4H {signal['four_hour_bias']} | "
            f"Wyckoff {signal['wyckoff_classification']} ({signal['wyckoff_confidence']})\n"
            f"Close {price(signal['reference_price'])} | Entry {low}–{high}{trigger_text} | "
            f"Invalidation {price(signal['invalidation_level'])} | Targets {target}, {second} | R/R {rr_label}\n"
            f"Passed — {passed}. Pending — {pending}.{reason}\n"
            f"{signal['next_condition']} Data through {stamp.astimezone(CT):%Y-%m-%d %H:%M %Z}.")
