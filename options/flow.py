"""E5 options flow engine: filters 32, 33 and 34 plus the bot rules (trade side, volume against open interest,
multi-strike activity, sweeps).

Inputs:
- the chain snapshot of the symbol (daily volume and open interest per contract, same max_dte and strike_range as
  the history below, so today and the average are measured the same way);
- the five-day average of option volume from /option/history/eod (one request per day, backfilled at startup);
- /option/history/trade_quote for the best gated contracts (every trade with the NBBO at that moment) since
  trade_lookback_minutes ago, to classify each trade as at the ask (buyer), at the bid (seller) or in between.
Cancelled, late, out-of-sequence, cabinet and multi-leg or complex trades are ignored (ThetaData condition codes in
bot.cfg), so spread legs do not look like sweeps. A sweep is a burst of trades at the ask within sweep_window_ms on
at least sweep_min_exchanges exchanges with at least sweep_min_size contracts, or a trade flagged as an
intermarket sweep (ISO) by its condition code. Open interest is yesterday's value (published each morning)."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from analysis.filters import Detection
from core.market_calendar import CLOCK
from core.theta_client import parse_et_timestamp, right_letter, to_float

logger = logging.getLogger("flow")

FLOW_META = {
    32: ("Doubled options contracts", "E5", "watch", "neutral",
         "Today's option volume (time-of-day adjusted) at least {doubled_vs_avg}x the {avg_days}-day average. Not "
         "directional by itself."),
    33: ("Call-option filters", "E5", "entry", "CALL",
         "Calls dominate puts (call/put volume at least {cp_ratio}) with unusual volume (at least {unusual_vs_avg}x the "
         "average); the mirror rule gives PUT. Direction is confirmed by trade side."),
    34: ("Strong-move prediction filter", "E5", "watch", "neutral",
         "In the first {early_minutes} minutes, contracts with volume of at least {big_contract_volume} on more than "
         "{big_strikes_min} strikes. Exploratory evidence."),
}


@dataclass
class FlowResult:
    bias: int = 0
    side_share: float = None
    side_premium: float = 0.0
    opposite_premium: float = 0.0
    sweeps: int = 0
    trades: int = 0
    call_volume: float = 0.0
    put_volume: float = 0.0
    cp_ratio: float = None
    vol_vs_avg: float = None
    voloi_contracts: int = 0
    multistrike: int = 0
    multi_expiry: int = 0
    conflict: bool = False
    detections: list = field(default_factory=list)
    notes: list = field(default_factory=list)


class FlowEngine:
    def __init__(self, cfg, theta, store, calendar, universe, chain_strike_range, chain_max_dte):
        self.theta = theta
        self.store = store
        self.calendar = calendar
        self.universe = universe
        self.p = {k: float(v) for k, v in cfg.section("flow").items()
                  if k not in ("sweep_iso_codes", "exclude_conditions")}
        self.iso = {int(x) for x in cfg.list("flow", "sweep_iso_codes")}
        self.exclude = {int(x) for x in cfg.list("flow", "exclude_conditions")}
        self.strike_range = chain_strike_range
        self.max_dte = chain_max_dte
        self.avg_days = int(self.p["avg_days"])

    # ------------------------------------------------------------------------------------------------ history
    async def volume_backfill(self):
        today = CLOCK.now().date()
        days = self.calendar.previous_sessions(today, self.avg_days)
        jobs = []
        for info in self.universe.all():
            if not info.option_roots:
                continue
            have = {r["day"] for r in self.store.query("SELECT day FROM opt_volume WHERE symbol=?", (info.symbol,))}
            for day in days:
                if day.isoformat() not in have:
                    jobs.append((info.symbol, info.option_roots[0], day))
        if not jobs:
            return 0
        logger.info("Option volume history: %d symbol-days to fetch", len(jobs))
        results = await asyncio.gather(*(self._volume_day(*job) for job in jobs))
        done = sum(1 for r in results if r)
        logger.info("Option volume history: %d of %d symbol-days stored", done, len(jobs))
        return done

    async def _volume_day(self, symbol, root, day):
        params = {"symbol": root, "expiration": "*", "start_date": day.strftime("%Y%m%d"),
                  "end_date": day.strftime("%Y%m%d"), "max_dte": self.max_dte, "strike_range": self.strike_range}
        result = await self.theta.history("/option/history/eod", params, eod=True)
        if not result.ok:
            return False
        calls = sum(to_float(r.get("volume")) or 0.0 for r in result.rows if right_letter(r.get("right")) == "C")
        puts = sum(to_float(r.get("volume")) or 0.0 for r in result.rows if right_letter(r.get("right")) == "P")
        self.store.execute("INSERT OR REPLACE INTO opt_volume (symbol, day, call_volume, put_volume) VALUES "
                           "(?, ?, ?, ?)", (symbol, day.isoformat(), calls, puts))
        return True

    def average(self, symbol):
        rows = self.store.query("SELECT call_volume, put_volume FROM opt_volume WHERE symbol=? ORDER BY day DESC "
                                "LIMIT ?", (symbol, self.avg_days))
        if len(rows) < max(2, self.avg_days - 2):
            return None
        return sum((r["call_volume"] or 0) + (r["put_volume"] or 0) for r in rows) / float(len(rows))

    # ------------------------------------------------------------------------------------------------ analysis
    def chain_metrics(self, symbol, chain, direction, day_fraction, minutes_since_open):
        p = self.p
        res = FlowResult()
        calls = [r for r in chain.values() if r["right"] == "C"]
        puts = [r for r in chain.values() if r["right"] == "P"]
        res.call_volume = sum(r["volume"] for r in calls)
        res.put_volume = sum(r["volume"] for r in puts)
        total = res.call_volume + res.put_volume
        res.cp_ratio = (res.call_volume / res.put_volume) if res.put_volume > 0 else None
        avg = self.average(symbol)
        if avg and day_fraction and day_fraction > 0.02:
            res.vol_vs_avg = total / (avg * day_fraction)
        side = calls if direction == "CALL" else puts
        hot = [r for r in side if r["open_interest"] > 0 and r["volume"] / r["open_interest"] >= p["vol_oi_min"]
               and r["volume"] >= 50]
        res.voloi_contracts = len(hot)
        res.multi_expiry = len({r["expiration"] for r in hot})
        best_run = 0
        for exp in {r["expiration"] for r in hot}:
            strikes = sorted({r["strike"] for r in side if r["expiration"] == exp})
            hot_strikes = {r["strike"] for r in hot if r["expiration"] == exp}
            run = 0
            for strike in strikes:
                run = run + 1 if strike in hot_strikes else 0
                best_run = max(best_run, run)
        res.multistrike = best_run
        if res.vol_vs_avg is not None and res.vol_vs_avg >= p["doubled_vs_avg"]:
            res.detections.append(Detection(32, "E5", "NEUTRAL", "watch", "1d", None, 0.6, False,
                                            note="option volume %.1fx the %d-day average" % (res.vol_vs_avg,
                                                                                               self.avg_days)))
        unusual = res.vol_vs_avg is not None and res.vol_vs_avg >= p["unusual_vs_avg"]
        if unusual and res.cp_ratio is not None:
            if res.cp_ratio >= p["cp_ratio"]:
                res.detections.append(Detection(33, "E5", "CALL", "entry", "1d", None, 0.7, False,
                                                note="calls dominate (C/P %.1f)" % res.cp_ratio))
            elif res.cp_ratio <= 1.0 / p["cp_ratio"]:
                res.detections.append(Detection(33, "E5", "PUT", "entry", "1d", None, 0.7, False,
                                                note="puts dominate (C/P %.2f)" % res.cp_ratio))
        if minutes_since_open is not None and minutes_since_open <= p["early_minutes"]:
            big = {r["strike"] for r in chain.values() if r["volume"] >= p["big_contract_volume"]}
            if len(big) > p["big_strikes_min"]:
                res.detections.append(Detection(34, "E5", "NEUTRAL", "watch", "1d", None, 0.6, False,
                                                note="%d strikes with volume >= %d early" % (
                                                    len(big), p["big_contract_volume"])))
        return res

    async def trade_side(self, res, contracts, direction, root):
        """Classify today's trades of the chosen contracts since trade_lookback_minutes ago."""
        p = self.p
        now = CLOCK.now()
        start = (now - timedelta(minutes=p["trade_lookback_minutes"])).replace(second=0, microsecond=0)
        sess = self.calendar.session(now.date())
        if sess and start < sess[0]:
            start = sess[0]
        pulls = contracts[:int(p["trade_pull_contracts"])]
        tasks = []
        for row in pulls:
            params = {"symbol": root, "expiration": row["expiration"], "strike": "%.3f" % row["strike"],
                      "right": "call" if row["right"] == "C" else "put", "date": now.strftime("%Y%m%d"),
                      "start_time": start.strftime("%H:%M:%S"), "end_time": "16:15:00"}
            tasks.append(self.theta.history("/option/history/trade_quote", params))
        results = await asyncio.gather(*tasks)
        ask_prem = bid_prem = 0.0
        trades = 0
        sweeps = 0
        for result in results:
            if not result.ok:
                continue
            bursts = {}
            for t in result.rows:
                cond = int(to_float(t.get("condition")) or 0)
                if cond in self.exclude:
                    continue
                price, size = to_float(t.get("price")), to_float(t.get("size"))
                bid, ask = to_float(t.get("bid")), to_float(t.get("ask"))
                if not price or not size or bid is None or not ask:
                    continue
                trades += 1
                premium = price * size * 100.0
                if price >= ask:
                    ask_prem += premium
                    stamp = parse_et_timestamp(t.get("trade_timestamp") or t.get("timestamp"))
                    if cond in self.iso and size >= p["sweep_min_size"]:
                        sweeps += 1
                    elif stamp is not None:
                        slot = int(stamp.timestamp() * 1000 // p["sweep_window_ms"])
                        b = bursts.setdefault(slot, {"size": 0.0, "ex": set()})
                        b["size"] += size
                        b["ex"].add(t.get("exchange"))
                elif price <= bid:
                    bid_prem += premium
            sweeps += sum(1 for b in bursts.values()
                          if b["size"] >= p["sweep_min_size"] and len(b["ex"]) >= p["sweep_min_exchanges"])
        res.trades = trades
        res.sweeps = sweeps
        res.side_premium = ask_prem
        res.opposite_premium = bid_prem
        if ask_prem + bid_prem > 0:
            res.side_share = ask_prem / (ask_prem + bid_prem)
        if res.side_share is not None:
            if res.side_share >= p["ask_side_strong"] and ask_prem >= p["min_premium_usd"]:
                res.bias = 1 if direction == "CALL" else -1
            elif res.side_share <= 1.0 - p["ask_side_strong"] and bid_prem >= p["min_premium_usd"]:
                res.conflict = True
        res.notes.append("%d trades, ask-side %s, premium at ask $%s, %d sweeps" % (
            trades, ("%.0f%%" % (res.side_share * 100)) if res.side_share is not None else "n/a",
            "{:,.0f}".format(ask_prem), sweeps))
        return res
