"""SQLite storage (WAL mode): cached bars, detections, candidates, signals, state changes, outcomes, IV history,
option volume history and health samples."""

import json
import logging
import sqlite3
import threading
import time

from settings import DB_FILE

logger = logging.getLogger("store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL, tf TEXT NOT NULL, ts INTEGER NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (symbol, tf, ts)
);
CREATE TABLE IF NOT EXISTS detections (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, symbol TEXT, fid INTEGER, engine TEXT, direction TEXT,
    tf TEXT, level REAL, strength REAL, provisional INTEGER, note TEXT
);
CREATE INDEX IF NOT EXISTS ix_detections_sym_ts ON detections (symbol, ts);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, symbol TEXT, direction TEXT, engine TEXT, setup_tf TEXT,
    level REAL, score REAL, grade TEXT, decision TEXT, reasons TEXT, axes TEXT, contract TEXT, gates TEXT
);
CREATE INDEX IF NOT EXISTS ix_candidates_sym_ts ON candidates (symbol, ts);
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY, created_ts INTEGER, symbol TEXT, direction TEXT, engine TEXT, setup_tf TEXT, grade TEXT,
    score REAL, kind TEXT, trade_type TEXT, contract_key TEXT, root TEXT, expiration TEXT, strike REAL, opt_right TEXT,
    level REAL, trigger_level REAL, invalidation REAL, target1 REAL, target2 REAL, entry_max REAL,
    valid_until INTEGER, time_stop_bars INTEGER, state TEXT, channel TEXT, chat_id TEXT, message_id TEXT,
    underlying_at_alert REAL, option_mid_at_alert REAL, triggered_ts INTEGER, t1_ts INTEGER, closed_ts INTEGER,
    outcome TEXT, mfe_und REAL, mae_und REAL, mfe_opt REAL, mae_opt REAL, last_opt_mid REAL, payload TEXT,
    opt_entry REAL, opt_stop REAL, opt_target1 REAL, opt_target2 REAL, last_opt_bid REAL,
    tier TEXT, premium_stop_pct REAL, close_reason TEXT, exit_price REAL,
    alert_trigger_price REAL, subsequent_available_price REAL, price_diff_pct REAL, exit_latency_ms REAL,
    expiry_bucket TEXT, last_opt_bid_ts INTEGER
);
CREATE INDEX IF NOT EXISTS ix_signals_state ON signals (state);
CREATE TABLE IF NOT EXISTS state_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT, ts INTEGER, from_state TEXT, to_state TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, ts INTEGER NOT NULL,
    event_type TEXT NOT NULL, details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_signal_events_signal_ts ON signal_events (signal_id, ts);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT, ts INTEGER, kind TEXT, channel TEXT, chat_id TEXT,
    message_id TEXT, reply_to TEXT, dry_run INTEGER, path TEXT
);
CREATE TABLE IF NOT EXISTS iv_history (
    symbol TEXT NOT NULL, day TEXT NOT NULL, iv30 REAL, n_points INTEGER, PRIMARY KEY (symbol, day)
);
CREATE TABLE IF NOT EXISTS iv_backfill_done (
    symbol TEXT NOT NULL, day TEXT NOT NULL, status TEXT, PRIMARY KEY (symbol, day)
);
CREATE TABLE IF NOT EXISTS opt_volume (
    symbol TEXT NOT NULL, day TEXT NOT NULL, call_volume REAL, put_volume REAL, PRIMARY KEY (symbol, day)
);
CREATE TABLE IF NOT EXISTS health (
    ts INTEGER, cycle_s REAL, stale INTEGER, rss_bot_mb REAL, cpu_bot REAL, rss_java_mb REAL, cpu_java REAL,
    rss_tws_mb REAL, cpu_tws REAL, kill INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY, value TEXT
);
"""


class Store:
    def __init__(self, path=DB_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        # contract-price levels (call 9) for databases created before these columns existed
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(signals)")}
        # last_opt_bid added 2026-11-07: the strategy guard values exits at the bid, and a mid flatters
        # a long-option result by about half a spread
        additions = {
            "opt_entry": "REAL",
            "opt_stop": "REAL",
            "opt_target1": "REAL",
            "opt_target2": "REAL",
            "last_opt_bid": "REAL",
            "tier": "TEXT",
            "premium_stop_pct": "REAL",
            "close_reason": "TEXT",
            "exit_price": "REAL",
            "alert_trigger_price": "REAL",
            "subsequent_available_price": "REAL",
            "price_diff_pct": "REAL",
            "exit_latency_ms": "REAL",
            "expiry_bucket": "TEXT",
            "last_opt_bid_ts": "INTEGER",
        }
        for name, sql_type in additions.items():
            if name not in columns:
                self.conn.execute("ALTER TABLE signals ADD COLUMN %s %s" % (name, sql_type))
        self.conn.commit()
        logger.info("SQLite store ready: %s", path)

    def close(self):
        with self.lock:
            self.conn.commit()
            self.conn.close()

    def execute(self, sql, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def executemany(self, sql, rows):
        with self.lock:
            self.conn.executemany(sql, rows)
            self.conn.commit()

    def query(self, sql, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def scalar(self, sql, params=()):
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
            return row[0] if row else None

    # ---------------------------------------------------------------------------------------------- key value
    def kv_get(self, key, default=None):
        value = self.scalar("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(value) if value is not None else default

    def kv_set(self, key, value):
        self.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value)))

    # ---------------------------------------------------------------------------------------------- bars
    def save_bars(self, symbol, tf, rows):
        """rows: iterable of (ts_epoch_utc, open, high, low, close, volume)."""
        data = [(symbol, tf, int(r[0]), r[1], r[2], r[3], r[4], r[5]) for r in rows]
        if data:
            self.executemany("INSERT OR REPLACE INTO bars (symbol, tf, ts, open, high, low, close, volume) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", data)
        return len(data)

    def load_bars(self, symbol, tf, since_ts=0):
        with self.lock:
            cur = self.conn.execute("SELECT ts, open, high, low, close, volume FROM bars WHERE symbol=? AND tf=? "
                                    "AND ts>=? ORDER BY ts", (symbol, tf, int(since_ts)))
            return cur.fetchall()

    def last_bar_ts(self, symbol, tf):
        return self.scalar("SELECT MAX(ts) FROM bars WHERE symbol=? AND tf=?", (symbol, tf))

    # ---------------------------------------------------------------------------------------------- records
    def add_detections(self, rows):
        if rows:
            self.executemany("INSERT INTO detections (ts, symbol, fid, engine, direction, tf, level, strength, "
                             "provisional, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

    def add_candidate(self, row):
        self.execute("INSERT INTO candidates (ts, symbol, direction, engine, setup_tf, level, score, grade, decision, "
                     "reasons, axes, contract, gates) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

    def add_health(self, row):
        self.execute("INSERT INTO health (ts, cycle_s, stale, rss_bot_mb, cpu_bot, rss_java_mb, cpu_java, "
                     "rss_tws_mb, cpu_tws, kill, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

    def log_state(self, signal_id, from_state, to_state, note=""):
        self.execute("INSERT INTO state_log (signal_id, ts, from_state, to_state, note) VALUES (?, ?, ?, ?, ?)",
                     (signal_id, int(time.time()), from_state, to_state, note))

    def add_signal_event(self, signal_id, event_type, details):
        self.execute("INSERT INTO signal_events (signal_id, ts, event_type, details) VALUES (?, ?, ?, ?)",
                     (signal_id, int(time.time()), event_type, json.dumps(details, default=str, sort_keys=True)))

    def add_message(self, signal_id, kind, channel, chat_id, message_id, reply_to, dry_run, path):
        self.execute("INSERT INTO messages (signal_id, ts, kind, channel, chat_id, message_id, reply_to, dry_run, "
                     "path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (signal_id, int(time.time()), kind, channel, str(chat_id), str(message_id),
                      str(reply_to) if reply_to else None, 1 if dry_run else 0, path))
