"""Read-only Interactive Brokers market data wrapper (ib_async).

Safety (Bader's live account):
- connects with readonly=True and fetches no account, position or order data at startup (StartupFetchNONE);
- every order and account method of the IB object is replaced by a function that raises, so no code path can
  place, cancel or exercise anything;
- market data type 1 (live) only, streaming reqMktData only (snapshot=False, regulatorySnapshot=False), because
  snapshots are charged to the account.
Other modules never touch the IB object; they use the methods of IBData.
"""

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone

from ib_async import IB, Index, Stock, StartupFetchNONE

from core.market_calendar import CLOCK
from settings import ET

logger = logging.getLogger("ibkr")

# Methods that could place, change or cancel orders, or pull account data the bot never needs. They are blocked on
# the IB object and on its low-level client. (ib_async always reads positions while connecting, even read-only; that
# read cannot place anything, so it is the one account call left open.)
BLOCKED_IB_METHODS = (
    "placeOrder", "cancelOrder", "reqGlobalCancel", "exerciseOptions", "whatIfOrder", "whatIfOrderAsync",
    "bracketOrder", "oneCancelsAll", "reqAccountUpdates",
    "reqAccountUpdatesAsync", "reqAccountUpdatesMulti", "reqAccountSummary",
    "reqExecutions", "reqExecutionsAsync", "reqCompletedOrders", "reqCompletedOrdersAsync", "reqOpenOrders",
    "reqAllOpenOrders", "reqAutoOpenOrders", "reqPnL", "reqPnLSingle",
)
BLOCKED_CLIENT_METHODS = ("placeOrder", "cancelOrder", "reqGlobalCancel", "exerciseOptions", "reqAccountUpdates",
                          "reqExecutions", "reqOpenOrders", "reqAllOpenOrders")

INFO_CODES = {2104, 2106, 2107, 2108, 2158, 2119, 2100, 2150}
KILL_CODES = {10197: "competing live session (same username logged in elsewhere)",
              10167: "delayed market data returned"}
# No live data for one symbol: that symbol gets no ticks, so it is stale and skipped. The kill switch trips only
# when too many symbols are affected (run_bot), so one missing subscription never silences the whole list.
NO_LIVE_CODES = {10089: "market data requires a subscription (delayed only)",
                 2186: "no real-time API subscription, IBKR offered delayed data",
                 354: "market data not subscribed",
                 10168: "market data not subscribed, delayed data not enabled"}


async def _skip_account_summary(*_args, **_kwargs):
    """ib_async asks for the account summary after every 1102 reconnect; the bot never uses account data."""
    return None


def _blocked(name):
    def _raise(*_args, **_kwargs):
        raise PermissionError("Blocked: %s is not allowed. The bot is alerts only and never trades." % name)
    return _raise


def bar_tuple(bar):
    """(epoch seconds of bar start UTC, open, high, low, close, volume) from an ib_async BarData."""
    stamp = bar.date
    if isinstance(stamp, datetime):
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        ts = int(stamp.timestamp())
    else:
        ts = int(datetime(stamp.year, stamp.month, stamp.day, 16, 0, tzinfo=ET).timestamp())
    volume = float(bar.volume) if bar.volume is not None and bar.volume > 0 else 0.0
    return (ts, float(bar.open), float(bar.high), float(bar.low), float(bar.close), volume)


class IBData:
    def __init__(self, cfg, universe, store, calendar):
        self.cfg = cfg
        self.universe = universe
        self.store = store
        self.calendar = calendar
        self.host = cfg.str("ibkr", "host")
        self.port = cfg.int("ibkr", "port")
        self.client_ids = [cfg.int("ibkr", "client_id")] + [int(x) for x in cfg.list("ibkr", "fallback_client_ids")]
        self.connect_timeout = cfg.float("ibkr", "connect_timeout_s")
        self.hist_sem = asyncio.Semaphore(cfg.int("ibkr", "history_concurrency"))
        self.hist_timeout = cfg.float("ibkr", "history_timeout_s")
        self.subscribe_timeout = cfg.float("ibkr", "subscribe_timeout_s")
        self.daily_duration = cfg.str("ibkr", "daily_duration")
        self.m30_months = cfg.int("ibkr", "m30_months")
        self.m5_weeks = cfg.int("ibkr", "m5_weeks")
        self.stall_s = cfg.float("ibkr", "stall_resubscribe_s")
        self.backoff = [float(x) for x in cfg.list("ibkr", "reconnect_backoff_s")]
        self.ib = IB()
        self._block_order_methods()
        self.contracts = {}
        self.live_bars = {}
        self.tickers = {}
        self.last_update = {}
        self.on_new_bar = None          # callback(symbol, completed_bar_tuple)
        self.on_forming_bar = None      # callback(symbol, forming_bar_tuple)
        self.kill_reasons = {}
        self.no_live = {}
        self._bars_cancelled = False
        self._link_lost = False
        self._resubscribing = False
        self.error_counts = {}
        self.connected_client_id = None
        self._reconnecting = False
        self.ib.errorEvent += self._on_error
        self.ib.disconnectedEvent += self._on_disconnected

    # ------------------------------------------------------------------------------------------------ safety
    def _block_order_methods(self):
        for name in BLOCKED_IB_METHODS:
            if hasattr(self.ib, name):
                setattr(self.ib, name, _blocked(name))
        self.ib.reqAccountSummaryAsync = _skip_account_summary
        for name in BLOCKED_CLIENT_METHODS:
            if hasattr(self.ib.client, name):
                setattr(self.ib.client, name, _blocked("client." + name))
        logger.info("Order-proof wrapper active: %d IB methods and %d client methods blocked (alerts only)",
                    len(BLOCKED_IB_METHODS), len(BLOCKED_CLIENT_METHODS))

    # ------------------------------------------------------------------------------------------------ connection
    async def connect(self):
        last_error = None
        for client_id in self.client_ids:
            try:
                await self.ib.connectAsync(self.host, self.port, clientId=client_id, timeout=self.connect_timeout,
                                           readonly=True, fetchFields=StartupFetchNONE)
                self.connected_client_id = client_id
                break
            except Exception as exc:  # ib_async raises several types (ConnectionRefused, TimeoutError, API errors)
                last_error = exc
                logger.warning("IBKR connect with clientId %s failed: %s", client_id, exc)
                try:
                    self.ib.disconnect()
                except Exception:
                    pass
        if self.connected_client_id is None:
            raise ConnectionError("Could not connect to IBKR at %s:%s: %s" % (self.host, self.port, last_error))
        self.ib.reqMarketDataType(1)
        server_time = await self.ib.reqCurrentTimeAsync()
        CLOCK.set_offset(server_time, self.cfg.float("ibkr", "max_clock_offset_s"))
        logger.info("Connected to IBKR %s:%s clientId %s, readonly=True, market data type 1 (live), server time %s",
                    self.host, self.port, self.connected_client_id, server_time)

    def is_connected(self):
        return self.ib.isConnected()

    def _on_disconnected(self):
        logger.error("IBKR disconnected")
        # ib_async has dropped every tick stream (its reset), so the reconnect must request them again
        self._drop_tickers(cancel=False)

    def _drop_tickers(self, cancel):
        """Forget the tick streams so the next subscribe_live requests them again. cancel=True first cancels them
        at IBKR (connection still up, e.g. after a 1101)."""
        if cancel:
            for symbol in list(self.tickers):
                try:
                    self.ib.cancelMktData(self.contracts[symbol])
                except Exception:
                    pass
        self.tickers.clear()

    async def ensure_connected(self):
        if self.ib.isConnected() or self._reconnecting:
            return self.ib.isConnected()
        self._reconnecting = True
        try:
            for wait_s in self.backoff:
                logger.warning("Reconnecting to IBKR in %.0f s", wait_s)
                await asyncio.sleep(wait_s)
                self.connected_client_id = None
                try:
                    await self.connect()
                except ConnectionError as exc:
                    logger.error("%s", exc)
                    continue
                await self.qualify()
                await self.subscribe_live()
                logger.info("IBKR reconnected and all subscriptions restored")
                return True
            return False
        finally:
            self._reconnecting = False

    def _on_error(self, req_id, code, message, contract):
        if code in INFO_CODES:
            return
        self.error_counts[code] = self.error_counts.get(code, 0) + 1
        symbol = getattr(contract, "symbol", "") if contract is not None else ""
        if code in KILL_CODES:
            previous = self.kill_reasons.get(code, "")
            names = sorted(set(previous.split(": ", 1)[-1].split(", ")) | {symbol}) if previous else [symbol]
            self.kill_reasons[code] = "%s: %s" % (KILL_CODES[code], ", ".join(n for n in names if n))
            logger.error("IBKR error %s (%s) %s: %s", code, KILL_CODES[code], symbol, message)
        elif code in NO_LIVE_CODES:
            self.no_live[symbol or "reqId %s" % req_id] = NO_LIVE_CODES[code]
            logger.error("IBKR error %s (%s) %s: no live data, the symbol is skipped", code, NO_LIVE_CODES[code],
                         symbol)
        elif code in (1100, 1300):
            logger.error("IBKR connectivity lost (%s): %s", code, message)
            self._link_lost = True
        elif code == 10182:
            if not self._bars_cancelled:
                logger.warning("IBKR cancelled the live 1-minute bar updates (10182): %s", message)
            self._bars_cancelled = True
        elif code == 1101:
            logger.warning("IBKR connectivity restored, data lost (1101): resubscribing")
            self._bars_cancelled = False
            self._link_lost = False
            self._drop_tickers(cancel=True)
            asyncio.get_event_loop().create_task(self.subscribe_live())
        elif code == 1102 and self._bars_cancelled:
            logger.warning("IBKR connectivity restored (1102), but the live bar updates were cancelled: resubscribing")
            self._bars_cancelled = False
            self._link_lost = False
            asyncio.get_event_loop().create_task(self.subscribe_live())
        elif code == 1102:
            logger.info("IBKR connectivity restored, data kept (1102)")
            self._link_lost = False
        else:
            logger.warning("IBKR message %s reqId %s %s: %s", code, req_id, symbol, message)

    def disconnect(self):
        try:
            for bars in self.live_bars.values():
                self.ib.cancelHistoricalData(bars)
            for contract in self.contracts.values():
                self.ib.cancelMktData(contract)
        except Exception as exc:
            logger.warning("Cancel on disconnect: %s", exc)
        self.ib.disconnect()

    # ------------------------------------------------------------------------------------------------ contracts
    async def qualify(self):
        raw = []
        for info in self.universe.all():
            if info.kind == "IND":
                raw.append(Index(info.symbol, info.ib_exchange, "USD"))
            else:
                raw.append(Stock(info.symbol, "SMART", "USD"))
        qualified = await self.ib.qualifyContractsAsync(*raw)
        for contract in qualified:
            if contract is not None and getattr(contract, "conId", 0):
                self.contracts[contract.symbol] = contract
                self.universe.get(contract.symbol).conid = contract.conId
        missing = [info.symbol for info in self.universe.all() if info.symbol not in self.contracts]
        logger.info("IBKR contracts qualified: %d of %d%s", len(self.contracts), len(self.universe.all()),
                    (" (missing: %s)" % ", ".join(missing)) if missing else "")
        return missing

    # ------------------------------------------------------------------------------------------------ history
    async def _hist(self, contract, end, duration, bar_size):
        async with self.hist_sem:
            try:
                return await asyncio.wait_for(
                    self.ib.reqHistoricalDataAsync(contract, end, duration, bar_size, "TRADES", True, formatDate=2,
                                                   timeout=self.hist_timeout),
                    self.hist_timeout + 10)
            except asyncio.TimeoutError:
                logger.warning("History timeout %s %s %s", contract.symbol, duration, bar_size)
                return []

    async def backfill_symbol(self, symbol):
        """Top up the SQLite cache for one symbol: daily (2Y), 30-minute (6M), 5-minute (4W). Bars of the current
        session are dropped; today comes from the live 1-minute subscription."""
        contract = self.contracts[symbol]
        today = CLOCK.now().date()
        today_start = int(datetime(today.year, today.month, today.day, 0, 0, tzinfo=ET).timestamp())
        counts = {}
        # daily
        last = self.store.last_bar_ts(symbol, "1d")
        duration = self.daily_duration
        if last:
            gap_days = (time.time() - last) / 86400.0
            if gap_days < 300:
                duration = "%d D" % (int(gap_days) + 5)
        bars = await self._hist(contract, "", duration, "1 day")
        rows = [bar_tuple(b) for b in bars]
        rows = [r for r in rows if datetime.fromtimestamp(r[0], ET).date() < today]
        counts["1d"] = self.store.save_bars(symbol, "1d", rows)
        # 30 minutes, in 1-month chunks
        counts["30m"] = await self._chunked(symbol, contract, "30m", "30 mins", "1 M", self.m30_months, 25,
                                            today_start)
        # 5 minutes, in 1-week chunks
        counts["5m"] = await self._chunked(symbol, contract, "5m", "5 mins", "1 W", self.m5_weeks, 6, today_start)
        return counts

    async def _chunked(self, symbol, contract, tf, bar_size, chunk, chunks, fresh_days, today_start):
        last = self.store.last_bar_ts(symbol, tf)
        if last and (time.time() - last) / 86400.0 < fresh_days:
            chunks = 1
        end = ""
        total = 0
        for _ in range(chunks):
            bars = await self._hist(contract, end, chunk, bar_size)
            if not bars:
                break
            rows = [bar_tuple(b) for b in bars]
            total += self.store.save_bars(symbol, tf, [r for r in rows if r[0] < today_start])
            first = bars[0].date
            if not isinstance(first, datetime):
                break
            end = first if first.tzinfo else first.replace(tzinfo=timezone.utc)
        return total

    async def backfill_all(self):
        t0 = time.perf_counter()
        symbols = [s for s in self.contracts]
        results = await asyncio.gather(*(self.backfill_symbol(s) for s in symbols), return_exceptions=True)
        for symbol, result in zip(symbols, results):
            if isinstance(result, Exception):
                logger.error("Backfill %s failed: %s", symbol, result)
            else:
                logger.info("Backfill %s: %s", symbol, result)
        logger.info("IBKR history backfill done for %d symbols in %.1f s", len(symbols), time.perf_counter() - t0)

    # ------------------------------------------------------------------------------------------------ live data
    async def subscribe_live(self):
        """keepUpToDate 1-minute bars (today so far plus updates) and streaming ticks for every symbol."""
        self.no_live = {}
        self._resubscribing = True
        try:
            for symbol, contract in self.contracts.items():
                await self._subscribe_symbol(symbol, contract)
        finally:
            self._resubscribing = False
        logger.info("Live data subscribed: %d bar lists, %d tick streams", len(self.live_bars), len(self.tickers))

    async def _subscribe_symbol(self, symbol, contract):
        old = self.live_bars.pop(symbol, None)
        if old is not None:
            try:
                self.ib.cancelHistoricalData(old)
            except Exception:
                pass
        try:
            bars = await asyncio.wait_for(
                self.ib.reqHistoricalDataAsync(contract, "", "1 D", "1 min", "TRADES", True, formatDate=2,
                                               keepUpToDate=True, timeout=self.subscribe_timeout),
                self.subscribe_timeout + 10)
        except asyncio.TimeoutError:
            logger.error("Live 1-minute subscription timed out for %s", symbol)
            return
        self.live_bars[symbol] = bars
        self.last_update[symbol] = time.time()
        bars.updateEvent += self._make_bar_handler(symbol)
        if self.on_new_bar is not None:
            for bar in list(bars)[:-1]:
                self.on_new_bar(symbol, bar_tuple(bar))
        if bars and self.on_forming_bar is not None:
            self.on_forming_bar(symbol, bar_tuple(bars[-1]))
        if symbol not in self.tickers:
            self.tickers[symbol] = self.ib.reqMktData(contract, "", snapshot=False, regulatorySnapshot=False)

    def _make_bar_handler(self, symbol):
        def handler(bars, has_new_bar):
            self.last_update[symbol] = time.time()
            if has_new_bar and len(bars) >= 2 and self.on_new_bar is not None:
                self.on_new_bar(symbol, bar_tuple(bars[-2]))
            if bars and self.on_forming_bar is not None:
                self.on_forming_bar(symbol, bar_tuple(bars[-1]))
        return handler

    async def resubscribe_stalled(self):
        """Resubscribe any symbol whose bar list has not updated for stall_resubscribe_s during regular hours."""
        # while IBKR reports the link down (1100) a request cannot succeed; the reconnect (1101/1102) resubscribes
        if not self.calendar.is_open() or self._link_lost or self._resubscribing:
            return []
        now = time.time()
        stalled = [s for s, t in self.last_update.items() if now - t > self.stall_s and s not in self.no_live]
        for symbol in stalled:
            logger.warning("%s bar updates stalled for %.0f s: resubscribing", symbol, now - self.last_update[symbol])
            try:
                await self._subscribe_symbol(symbol, self.contracts[symbol])
            except Exception:  # runs in the background; a failed resubscribe is retried at the next check
                logger.exception("Resubscribe of %s failed", symbol)
        return stalled

    # ------------------------------------------------------------------------------------------------ ticks
    def last_price(self, symbol):
        ticker = self.tickers.get(symbol)
        if ticker is None:
            return None
        for value in (ticker.last, ticker.marketPrice(), ticker.close):
            if value is not None and value == value and value > 0:
                return float(value)
        return None

    def tick_age_s(self, symbol):
        ticker = self.tickers.get(symbol)
        if ticker is None or ticker.time is None:
            return None
        stamp = ticker.time
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        # ib_async stamps each tick with the PC clock on arrival, so the age uses the same clock (no offset)
        return (datetime.now(timezone.utc) - stamp).total_seconds()

    def delayed_symbols(self):
        """Symbols whose stream is not live (market data type 2, 3 or 4). Delayed or frozen data is never used."""
        out = []
        for symbol, ticker in self.tickers.items():
            kind = getattr(ticker, "marketDataType", 1)
            if kind not in (None, 1):
                out.append(symbol)
        return out

    def bid_ask(self, symbol):
        ticker = self.tickers.get(symbol)
        if ticker is None:
            return None, None
        return ticker.bid, ticker.ask
