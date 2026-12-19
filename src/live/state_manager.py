"""SQLite persistence: signals, notification queue, system state, lockouts, manual positions, audit events.

All timestamps are stored as UTC ISO-8601 strings. Writes are committed immediately (WAL mode) so a crash never loses a signal.
"""
from __future__ import annotations
import json
import sqlite3
import threading
from pathlib import Path
import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals(
  signal_id TEXT PRIMARY KEY, created_at TEXT, symbol TEXT, direction TEXT, signal_type TEXT, strategy_version TEXT,
  contract_id TEXT, status TEXT, dedupe_key TEXT, valid_until TEXT, invalidation_reason TEXT, payload TEXT, config_hash TEXT);
CREATE INDEX IF NOT EXISTS ix_sig_dedupe ON signals(dedupe_key, created_at);
CREATE TABLE IF NOT EXISTS notifications(
  notif_id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT UNIQUE, kind TEXT, signal_id TEXT, text TEXT,
  status TEXT, attempts INTEGER DEFAULT 0, next_attempt_at TEXT, created_at TEXT, updated_at TEXT, delivered_at TEXT,
  telegram_message_id TEXT, last_error TEXT, expires_at TEXT);
CREATE INDEX IF NOT EXISTS ix_notif_status ON notifications(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS system_state(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, state TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS risk_lockouts(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, until TEXT, detail TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS manual_positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, contract_id TEXT, qty INTEGER, entry_price REAL, multiplier INTEGER,
  opened_at TEXT, status TEXT, closed_at TEXT, exit_price REAL, pnl REAL, signal_id TEXT);
CREATE TABLE IF NOT EXISTS signal_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT, kind TEXT, ts TEXT, detail TEXT, UNIQUE(signal_id, kind));
CREATE TABLE IF NOT EXISTS equity_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, equity REAL, source TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, type TEXT, detail TEXT);
"""

TERMINAL_NOTIF = ("DELIVERED", "FAILED", "EXPIRED", "INVALIDATED")


def iso(ts) -> str:
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.isoformat()


class StateManager:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL"); self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def _x(self, sql, args=()):
        with self._lock:
            return self.db.execute(sql, args)

    def close(self):
        with self._lock:
            self.db.close()

    # ---------------- kv / system
    def set_kv(self, k, v): self._x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))
    def get_kv(self, k, default=None):
        r = self._x("SELECT value FROM kv WHERE key=?", (k,)).fetchone(); return r["value"] if r else default
    def set_system_state(self, ts, state, reason=""): self._x("INSERT INTO system_state(ts,state,reason) VALUES(?,?,?)", (iso(ts), state, reason))
    def last_system_state(self):
        r = self._x("SELECT * FROM system_state ORDER BY id DESC LIMIT 1").fetchone(); return dict(r) if r else None
    def audit(self, ts, typ, detail): self._x("INSERT INTO audit(ts,type,detail) VALUES(?,?,?)", (iso(ts), typ, json.dumps(detail, default=str)))

    # ---------------- signals
    def insert_signal(self, s: dict) -> bool:
        """False if signal_id already exists (idempotent)."""
        try:
            self._x("INSERT INTO signals(signal_id,created_at,symbol,direction,signal_type,strategy_version,contract_id,status,dedupe_key,"
                    "valid_until,payload,config_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (s["signal_id"], iso(s["created_at"]), s["symbol"], s["direction"], s["signal_type"], s["strategy_version"],
                     s["contract_id"], s["status"], s["dedupe_key"], iso(s["valid_until"]), json.dumps(s["payload"], default=str),
                     s.get("config_hash", "")))
            return True
        except sqlite3.IntegrityError:
            return False

    def get_signal(self, sid) -> dict | None:
        r = self._x("SELECT * FROM signals WHERE signal_id=?", (sid,)).fetchone()
        if not r: return None
        d = dict(r); d["payload"] = json.loads(d["payload"]); return d

    def set_signal_status(self, sid, status, reason=None):
        self._x("UPDATE signals SET status=?, invalidation_reason=COALESCE(?,invalidation_reason) WHERE signal_id=?", (status, reason, sid))

    def recent_signal_by_key(self, key, since) -> dict | None:
        r = self._x("SELECT * FROM signals WHERE dedupe_key=? AND created_at>=? ORDER BY created_at DESC LIMIT 1", (key, iso(since))).fetchone()
        return dict(r) if r else None

    def recent_signal_for(self, symbol, direction, since) -> dict | None:
        r = self._x("SELECT * FROM signals WHERE symbol=? AND direction=? AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                    (symbol, direction, iso(since))).fetchone()
        return dict(r) if r else None

    def active_signals(self) -> list[dict]:
        rows = self._x("SELECT * FROM signals WHERE status NOT IN ('INVALIDATED','EXPIRED','FAILED') ").fetchall()
        out = []
        for r in rows:
            d = dict(r); d["payload"] = json.loads(d["payload"]); out.append(d)
        return out

    def add_signal_event(self, sid, kind, ts, detail="") -> bool:
        try:
            self._x("INSERT INTO signal_events(signal_id,kind,ts,detail) VALUES(?,?,?,?)", (sid, kind, iso(ts), detail)); return True
        except sqlite3.IntegrityError:
            return False

    def signal_event_kinds(self, sid) -> set[str]:
        return {r["kind"] for r in self._x("SELECT kind FROM signal_events WHERE signal_id=?", (sid,)).fetchall()}

    # ---------------- notification queue
    def enqueue_notification(self, key: str, kind: str, text: str, now, signal_id: str | None = None, expires_at=None,
                             initial_status: str = "QUEUED") -> int | None:
        """Idempotent on `key`. Returns notif_id, or None if that key was already enqueued (duplicate suppressed)."""
        try:
            cur = self._x("INSERT INTO notifications(idempotency_key,kind,signal_id,text,status,attempts,next_attempt_at,created_at,updated_at,expires_at)"
                          " VALUES(?,?,?,?,?,0,?,?,?,?)",
                          (key, kind, signal_id, text, initial_status, iso(now), iso(now), iso(now), iso(expires_at) if expires_at is not None else None))
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def claim_due(self, now, limit=10) -> list[dict]:
        """Atomically move due QUEUED rows to SENDING and return them."""
        with self._lock:
            rows = self.db.execute("SELECT * FROM notifications WHERE status='QUEUED' AND next_attempt_at<=? ORDER BY notif_id LIMIT ?",
                                   (iso(now), limit)).fetchall()
            for r in rows:
                self.db.execute("UPDATE notifications SET status='SENDING', attempts=attempts+1, updated_at=? WHERE notif_id=?", (iso(now), r["notif_id"]))
            return [dict(r) | {"attempts": r["attempts"] + 1} for r in rows]

    def mark_delivered(self, nid, now, message_id): self._x("UPDATE notifications SET status='DELIVERED', delivered_at=?, telegram_message_id=?, updated_at=?, last_error=NULL WHERE notif_id=?", (iso(now), str(message_id), iso(now), nid))
    def mark_failed(self, nid, now, err): self._x("UPDATE notifications SET status='FAILED', last_error=?, updated_at=? WHERE notif_id=?", (str(err)[:500], iso(now), nid))
    def mark_notif(self, nid, now, status, err=None): self._x("UPDATE notifications SET status=?, last_error=COALESCE(?,last_error), updated_at=? WHERE notif_id=?", (status, err, iso(now), nid))
    def requeue(self, nid, now, next_at, err): self._x("UPDATE notifications SET status='QUEUED', next_attempt_at=?, last_error=?, updated_at=? WHERE notif_id=?", (iso(next_at), str(err)[:500], iso(now), nid))

    def get_notification(self, nid) -> dict | None:
        r = self._x("SELECT * FROM notifications WHERE notif_id=?", (nid,)).fetchone(); return dict(r) if r else None

    def notifications_for_signal(self, sid) -> list[dict]:
        return [dict(r) for r in self._x("SELECT * FROM notifications WHERE signal_id=? ORDER BY notif_id", (sid,)).fetchall()]

    def pending_notifications(self) -> list[dict]:
        return [dict(r) for r in self._x("SELECT * FROM notifications WHERE status IN ('QUEUED','SENDING') ORDER BY notif_id").fetchall()]

    def recover_sending(self, now) -> int:
        """After a crash, SENDING rows are ambiguous (Telegram may or may not have received them). They are re-queued
        (at-least-once delivery: a rare duplicate is preferred to a lost signal)."""
        cur = self._x("UPDATE notifications SET status='QUEUED', next_attempt_at=?, updated_at=?, last_error='recovered_after_restart' WHERE status='SENDING'", (iso(now), iso(now)))
        return cur.rowcount

    # ---------------- lockouts & manual positions
    def add_lockout(self, kind, until, detail, now): self._x("INSERT INTO risk_lockouts(kind,until,detail,created_at) VALUES(?,?,?,?)", (kind, iso(until), detail, iso(now)))
    def active_lockouts(self, now) -> list[dict]:
        return [dict(r) for r in self._x("SELECT * FROM risk_lockouts WHERE until>? ORDER BY id", (iso(now),)).fetchall()]

    def open_manual(self, symbol, contract, qty, price, mult, now, signal_id=None) -> int:
        return self._x("INSERT INTO manual_positions(symbol,contract_id,qty,entry_price,multiplier,opened_at,status,signal_id) VALUES(?,?,?,?,?,?,'OPEN',?)",
                       (symbol, contract, qty, price, mult, iso(now), signal_id)).lastrowid
    def close_manual(self, pos_id, price, now):
        r = self._x("SELECT * FROM manual_positions WHERE id=? AND status='OPEN'", (pos_id,)).fetchone()
        if not r: return None
        pnl = (price - r["entry_price"]) * r["qty"] * r["multiplier"]
        self._x("UPDATE manual_positions SET status='CLOSED', closed_at=?, exit_price=?, pnl=? WHERE id=?", (iso(now), price, pnl, pos_id)); return pnl
    def manual_positions(self, status=None) -> list[dict]:
        q = "SELECT * FROM manual_positions" + (" WHERE status=?" if status else "")
        return [dict(r) for r in self._x(q, (status,) if status else ()).fetchall()]

    # ---------------- equity snapshots (IBKR NetLiquidation) for day/week/peak baselines
    def record_equity(self, ts, equity: float, source: str = "ibkr"):
        self._x("INSERT INTO equity_snapshots(ts,equity,source) VALUES(?,?,?)", (iso(ts), float(equity), source))

    def first_equity_since(self, since) -> float | None:
        r = self._x("SELECT equity FROM equity_snapshots WHERE ts>=? ORDER BY ts ASC LIMIT 1", (iso(since),)).fetchone()
        return r["equity"] if r else None

    def peak_equity(self) -> float | None:
        r = self._x("SELECT MAX(equity) m FROM equity_snapshots").fetchone()
        return r["m"] if r and r["m"] is not None else None
