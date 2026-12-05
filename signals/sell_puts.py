"""Strategy 7b: cash-secured puts, as a SHADOW strategy on the forward-test channel.

Rules exactly as declared in `review/results/p2_shelf.md` section 9 variant b - the only row in Round 1b that
cleared both the bootstrap interval and the n >= 100 floor (131 trades, +2.06% on the cash at risk, 83% win,
max drawdown -9.1%, Tier A):

  universe   Bader's 15 names, from [strategy_7b] symbols
  contract   PUT, delta 0.25 to 0.30, 30 to 45 DTE
  condition  IV rank above 50. Variant b deliberately has NO support condition - that was variant a's
             binding constraint (38 trades against 131) and a put seller does not need price at support to
             collect premium.
  exit       buy back at 50% of the credit, or hold to expiry
  assignment if the put is in the money at expiry, the shares are assigned and the instruction is to close
             them at the NEXT OPEN

THIS IS A SELL-SIDE ALERT AND IT IS NOT THE SAME TRADE AS THE REST OF THE BOT. The subscriber receives a
credit and must set aside strike x 100 in cash. The template says so in both languages, because a reader who
treats it like the usual debit alert has the risk backwards.

Three deliberate separations from the live bot:

  * rows are stored with `kind='SELL_PUT'`. `SignalManager.open_signals()` selects `kind='ENTRY'`, so the live
    state machine never sees these and cannot act on them.
  * alerts go only to the forward-test channel. If its chat id is empty the alert is LOGGED and not sent -
    not written to the outbox, because an outbox full of shadow alerts is noise that looks like output.
  * nothing here touches the subscriber channels, the score, the gates or the existing exits.

The credit is the BID and a buy-back is the ASK, which is the same accounting the review uses from the other
side: you sell at the bid and pay the ask to get out.
"""

import json
import logging
import time
from datetime import datetime, timedelta

from options.chain import mid, spread_pct

logger = logging.getLogger("sell_puts")

KIND = "SELL_PUT"


class SellPuts:
    def __init__(self, cfg, store, chain, gates, iv_rank, telegram, formatter, universe):
        self.store = store
        self.chain = chain
        self.gates = gates
        self.ivr = iv_rank
        self.tg = telegram
        self.fmt = formatter
        self.universe = universe
        self.enabled = cfg.bool("strategy_7b", "enabled")
        self.symbols = [s.strip().upper() for s in cfg.list("strategy_7b", "symbols")]
        self.delta_lo = cfg.float("strategy_7b", "min_delta")
        self.delta_hi = cfg.float("strategy_7b", "max_delta")
        self.dte_lo = cfg.int("strategy_7b", "min_dte")
        self.dte_hi = cfg.int("strategy_7b", "max_dte")
        self.iv_rank_min = cfg.float("strategy_7b", "min_iv_rank")
        self.take_profit = cfg.float("strategy_7b", "take_profit_fraction")
        self.channel = cfg.str("strategy_7b", "channel")
        self.max_open = cfg.int("strategy_7b", "max_open_per_symbol")

    # ------------------------------------------------------------------------------------ selection
    def pick(self, chain, iv_rank):
        """The best put for 7b in this chain, or (None, reason).

        Best = the widest credit relative to the cash at risk among the contracts that pass, which is the
        quantity the strategy is actually paid on. Ties go to the tighter spread.
        """
        if iv_rank is None:
            return None, "no IV rank"
        if iv_rank <= self.iv_rank_min:
            return None, "IV rank %.0f is not above %.0f" % (iv_rank, self.iv_rank_min)
        rows = [r for r in chain.values() if r.get("right") == "P" and r.get("delta") is not None
                and r.get("dte") is not None]
        in_band = [r for r in rows
                   if self.dte_lo <= r["dte"] <= self.dte_hi
                   and self.delta_lo <= abs(r["delta"]) <= self.delta_hi]
        if not in_band:
            return None, "no put between delta %.2f-%.2f and %d-%d DTE" % (
                self.delta_lo, self.delta_hi, self.dte_lo, self.dte_hi)
        passed = []
        for row in in_band:
            band = (self.dte_lo, self.dte_hi, self.delta_lo, self.delta_hi)
            ok, soft, _results = self.gates.contract(row, "PUT", "swing", band, row.get("underlying"))
            if ok and not soft:
                passed.append(row)
        if not passed:
            return None, "%d candidates, none passed the contract gates" % len(in_band)

        def yield_on_cash(r):
            credit = r.get("bid") or 0.0
            strike = r.get("strike") or 0.0
            return (credit / strike) if strike else 0.0

        passed.sort(key=lambda r: (-yield_on_cash(r), spread_pct(r) or 1.0))
        return passed[0], None

    def open_count(self, symbol):
        rows = self.store.query("SELECT COUNT(*) AS n FROM signals WHERE kind=? AND symbol=? AND "
                                "state IN ('SENT','ACTIVE')", (KIND, symbol))
        return int(rows[0]["n"]) if rows else 0

    # --------------------------------------------------------------------------------------- alerting
    def values_for(self, symbol, row, iv_rank):
        credit = float(row.get("bid") or 0.0)
        strike = float(row.get("strike") or 0.0)
        cash = strike * 100.0
        return {
            "symbol": symbol,
            "strike": "%.2f" % strike,
            "expiry": row.get("expiration") or "n/a",
            "dte": "%d" % int(row.get("dte") or 0),
            "delta": "%.2f" % abs(float(row.get("delta") or 0.0)),
            "credit": "%.2f" % credit,
            "credit_total": "%.0f" % (credit * 100.0),
            "cash": "%.0f" % cash,
            "yield_pct": "%.2f" % ((credit / strike * 100.0) if strike else 0.0),
            "iv_rank": "%.0f" % iv_rank,
            "take_profit": "%.2f" % (credit * self.take_profit),
            "take_profit_pct": "%.0f" % (self.take_profit * 100.0),
            "breakeven": "%.2f" % (strike - credit),
        }

    async def announce(self, template, values, signal_id):
        """Send to the forward-test channel, or LOG when it has no chat id."""
        text = self.fmt.render(template, values)
        if not self.tg.chats.get(self.channel):
            logger.info("[7b shadow, no %s chat id] %s\n%s", self.channel, signal_id, text)
            return None
        return await self.tg.send(self.channel, template, text, signal_id=signal_id)

    async def scan(self, now):
        """One pass over the universe. Returns the signal ids opened."""
        if not self.enabled:
            return []
        opened = []
        for symbol in self.symbols:
            try:
                if self.open_count(symbol) >= self.max_open:
                    continue
                info = self.universe.symbols.get(symbol)
                root = (info.option_roots[0] if info and info.option_roots else symbol)
                chain, _results = await self.chain.fetch(root, self.dte_hi)
                if not chain:
                    continue
                iv_now = next((r.get("iv") for r in chain.values() if r.get("iv")), None)
                iv_rank = self.ivr.rank(symbol, iv_now)
                row, reason = self.pick(chain, iv_rank)
                if row is None:
                    logger.info("7b %s: %s", symbol, reason)
                    continue
                signal_id = "%s_7B_%s" % (symbol, now.strftime("%Y%m%d%H%M"))
                values = self.values_for(symbol, row, iv_rank)
                message_id = await self.announce("sell_put_alert", values, signal_id)
                self.store.execute(
                    "INSERT OR REPLACE INTO signals (id, created_ts, symbol, direction, engine, kind, "
                    "trade_type, contract_key, root, expiration, strike, opt_right, state, channel, "
                    "message_id, underlying_at_alert, option_mid_at_alert, opt_entry, payload) "
                    "VALUES (?, ?, ?, 'PUT', 'S7B', ?, 'cash_secured_put', ?, ?, ?, ?, 'P', 'SENT', ?, ?, ?, "
                    "?, ?, ?)",
                    (signal_id, int(time.time()), symbol, KIND, row.get("key"), root,
                     row.get("expiration"), row.get("strike"), self.channel, message_id,
                     row.get("underlying"), mid(row), row.get("bid"),
                     json.dumps({"strategy": "7b", "iv_rank": iv_rank, "delta": row.get("delta"),
                                 "dte": row.get("dte"), "shadow": True})))
                self.store.log_state(signal_id, "NEW", "SENT", "7b cash-secured put sold")
                opened.append(signal_id)
                logger.info("7b SOLD %s %s put, credit %.2f, IV rank %.0f",
                            symbol, row.get("strike"), row.get("bid") or 0.0, iv_rank)
            except Exception:  # one symbol must never stop the pass
                logger.exception("7b scan failed for %s", symbol)
        return opened

    # ---------------------------------------------------------------------------------------- exits
    async def update(self, now):
        """Take profit at 50% of the credit, or settle at expiry. Returns the ids closed."""
        if not self.enabled:
            return []
        rows = self.store.query("SELECT * FROM signals WHERE kind=? AND state IN ('SENT','ACTIVE')", (KIND,))
        closed = []
        for sig in rows:
            try:
                credit = float(sig.get("opt_entry") or 0.0)
                if credit <= 0:
                    continue
                expiry = datetime.strptime(sig["expiration"], "%Y%m%d").date()
                quote = await self.chain.quote(sig["root"], sig["expiration"], sig["strike"], "P")
                ask = (quote or {}).get("ask")
                under = (quote or {}).get("underlying")
                target = credit * self.take_profit
                if ask and float(ask) <= target:
                    await self._close(sig, "take_profit", credit, float(ask), under)
                    closed.append(sig["id"])
                    continue
                if now.date() >= expiry:
                    itm = under is not None and float(under) < float(sig["strike"])
                    await self._close(sig, "assigned" if itm else "expired", credit, 0.0, under)
                    closed.append(sig["id"])
            except Exception:
                logger.exception("7b update failed for %s", sig.get("id"))
        return closed

    async def _close(self, sig, outcome, credit, buyback, under):
        """Settle one position. `buyback` is what it costs to get out; 0 at a worthless expiry."""
        net = (credit - buyback) / credit * 100.0 if credit else 0.0
        self.store.execute("UPDATE signals SET state='CLOSED', closed_ts=?, outcome=?, last_opt_mid=? "
                           "WHERE id=?", (int(time.time()), outcome.upper(), buyback, sig["id"]))
        self.store.log_state(sig["id"], sig["state"], "CLOSED", "7b %s" % outcome)
        values = {"symbol": sig["symbol"], "strike": "%.2f" % float(sig["strike"]),
                  "credit": "%.2f" % credit, "buyback": "%.2f" % buyback,
                  "net_pct": "%+.0f" % net,
                  "underlying": ("%.2f" % float(under)) if under is not None else "n/a"}
        template = "followup_sell_assigned" if outcome == "assigned" else "followup_sell_closed"
        await self.announce(template, values, sig["id"])
        logger.info("7b %s %s: credit %.2f, buy-back %.2f, net %+.0f%%",
                    sig["symbol"], outcome, credit, buyback, net)
