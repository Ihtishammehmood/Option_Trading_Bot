"""ThetaData adapter for the v3 Theta Terminal REST API (default http://127.0.0.1:25503/v3, terminal must be running).

Endpoints used (docs.thetadata.us / thetadata.net/docs):
  GET /v3/option/snapshot/greeks/all      -> bid, ask, delta, gamma, theta, vega, implied_vol, underlying_price, timestamp
  GET /v3/option/snapshot/open_interest   -> open interest
  GET /v3/option/snapshot/ohlc            -> day volume / count
Entitlements: a missing subscription (HTTP 401/403) raises EntitlementError and the affected column stays NaN so the contract
selector rejects as '*_unavailable' - nothing is fabricated. Run `python -m src.cli live-check` to verify real response columns.
"""
from __future__ import annotations
import asyncio
import logging
import httpx
import numpy as np
import pandas as pd
from src.core.config import ThetaConfig
from src.providers.base import (EntitlementError, MarketDataProvider, ProviderError, ProviderUnavailable, utcnow)

log = logging.getLogger("data_quality")
RIGHT = {"CALL": "CALL", "C": "CALL", "PUT": "PUT", "P": "PUT"}


def occ_symbol(root: str, exp: pd.Timestamp, right: str, strike: float) -> str:
    return f"{root}{exp:%y%m%d}{'C' if right == 'CALL' else 'P'}{int(round(strike * 1000)):08d}"


def rows_to_frame(payload) -> pd.DataFrame:
    """Accept list-of-records, {'response': [...]}, {'data': [...]} or columnar dict-of-lists."""
    if isinstance(payload, dict):
        for k in ("response", "data", "results"):
            if k in payload:
                payload = payload[k]; break
    if isinstance(payload, dict):
        return pd.DataFrame(payload)
    return pd.DataFrame(payload or [])


class ThetaDataProvider(MarketDataProvider):
    name = "thetadata"

    def __init__(self, cfg: ThetaConfig, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep, clock=utcnow):
        self.cfg, self._sleep, self._clock = cfg, sleep, clock
        self._client = httpx.AsyncClient(base_url=cfg.base_url, timeout=cfg.timeout_seconds, transport=transport)
        self._connected = False

    async def connect(self):
        await self._get("/v3/option/list/expirations", {"symbol": "SPY", "format": "json"})   # cheap reachability + entitlement probe
        self._connected = True

    async def disconnect(self):
        self._connected = False; await self._client.aclose()

    async def healthy(self) -> bool:
        try:
            await self._get("/v3/option/list/expirations", {"symbol": "SPY", "format": "json"}, retries=1); return True
        except ProviderError:
            return False

    async def _get(self, path: str, params: dict, retries: int | None = None) -> pd.DataFrame:
        """Validated request with retry/backoff on rate limits, 5xx and transport errors."""
        retries = self.cfg.max_retries if retries is None else retries
        last = ""
        for attempt in range(retries + 1):
            try:
                r = await self._client.get(path, params=params)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                last = f"transport:{type(e).__name__}"
            else:
                if r.status_code == 200:
                    try:
                        return rows_to_frame(r.json())
                    except ValueError as e:
                        raise ProviderError(f"thetadata: unparseable response from {path}: {e}")
                if r.status_code in (401, 403):
                    raise EntitlementError(f"thetadata {r.status_code} on {path}: {r.text[:150]} (subscription does not cover this request)")
                if r.status_code in (404, 204):
                    return pd.DataFrame()                                   # no data (e.g. market closed / no contracts)
                if r.status_code == 400:
                    raise ProviderError(f"thetadata 400 on {path}: {r.text[:150]} params={params}")
                last = f"http_{r.status_code}"
                if r.status_code == 429:
                    await self._sleep(float(r.headers.get("Retry-After", self.cfg.retry_backoff_seconds * 2 ** attempt)))
                    continue
            if attempt < retries:
                await self._sleep(self.cfg.retry_backoff_seconds * 2 ** attempt)
        raise ProviderUnavailable(f"thetadata {path} failed after {retries + 1} attempts ({last})")

    async def get_option_chain(self, symbol: str) -> pd.DataFrame:
        root = self.cfg.symbol_map.get(symbol, symbol)
        base = {"symbol": root, "expiration": "*", "right": "both", "format": "json", "max_dte": self.cfg.max_dte,
                "strike_range": self.cfg.strike_range}
        g = await self._get("/v3/option/snapshot/greeks/all", base)
        if g.empty:
            return pd.DataFrame()
        receipt = self._clock()
        out = pd.DataFrame({
            "expiration": pd.to_datetime(g["expiration"]), "strike": pd.to_numeric(g["strike"], errors="coerce"),
            "option_type": g["right"].astype(str).str.upper().map(RIGHT), "bid": pd.to_numeric(g["bid"], errors="coerce"),
            "ask": pd.to_numeric(g["ask"], errors="coerce"),
            "implied_volatility": pd.to_numeric(g.get("implied_vol"), errors="coerce"),
            "delta": pd.to_numeric(g.get("delta"), errors="coerce"), "gamma": pd.to_numeric(g.get("gamma"), errors="coerce"),
            "theta": pd.to_numeric(g.get("theta"), errors="coerce"), "vega": pd.to_numeric(g.get("vega"), errors="coerce"),
            "underlying_price": pd.to_numeric(g.get("underlying_price"), errors="coerce"),
            "quote_timestamp": pd.to_datetime(g["timestamp"]),              # exchange time (ET), tz-naive
        })
        out["underlying_symbol"] = symbol
        out["contract_id"] = [occ_symbol(symbol, e, r, k) for e, r, k in zip(out.expiration, out.option_type, out.strike)]
        key = ["expiration", "strike", "option_type"]
        for ep, col, src in (("/v3/option/snapshot/open_interest", "open_interest", "open_interest"),
                             ("/v3/option/snapshot/ohlc", "volume", "volume")):
            try:
                x = await self._get(ep, base)
                if not x.empty and src in x:
                    xx = pd.DataFrame({"expiration": pd.to_datetime(x["expiration"]), "strike": pd.to_numeric(x["strike"], errors="coerce"),
                                       "option_type": x["right"].astype(str).str.upper().map(RIGHT), col: pd.to_numeric(x[src], errors="coerce")})
                    out = out.merge(xx.drop_duplicates(key), on=key, how="left")
                else:
                    out[col] = np.nan
            except EntitlementError as e:
                log.warning("theta entitlement missing for %s: %s", ep, e); out[col] = np.nan
        out["provider"] = self.name
        out["receipt_timestamp"] = receipt
        bad = out["bid"].isna() | out["ask"].isna() | (out["bid"] <= 0) | (out["ask"] < out["bid"])
        out["data_quality_status"] = np.where(bad, "INVALID_QUOTE", "OK")
        return out.dropna(subset=["option_type", "strike"]).reset_index(drop=True)

    # ------------------------------------------------------------------ history / reference data
    @staticmethod
    def _col(df: pd.DataFrame, *names: str):
        low = {c.lower(): c for c in df.columns}
        for n in names:
            if n in low:
                return df[low[n]]
        return None

    @staticmethod
    def _yyyymmdd(d) -> str:
        return pd.Timestamp(d).strftime("%Y%m%d")

    async def _ohlc_days(self, path: str, symbol: str, d0, d1, extra: dict) -> pd.DataFrame:
        """Fetch 1m bars for [d0, d1]. Tries one ranged request per chunk (start_date/end_date); if the terminal rejects
        ranges (HTTP 400) it remembers that and falls back to one request per date."""
        frames = []
        chunk = pd.Timedelta(days=self.cfg.history_chunk_days)
        cur = pd.Timestamp(d0)
        while cur <= pd.Timestamp(d1):
            end = min(cur + chunk - pd.Timedelta(days=1), pd.Timestamp(d1))
            base = {"symbol": symbol, "interval": "1m", "format": "json", **extra}
            if getattr(self, "_range_ok", True):
                try:
                    frames.append(await self._get(path, {**base, "start_date": self._yyyymmdd(cur), "end_date": self._yyyymmdd(end)}))
                    cur = end + pd.Timedelta(days=1); continue
                except ProviderError as e:
                    if "400" not in str(e):
                        raise
                    self._range_ok = False
            for d in pd.date_range(cur, end, freq="D"):
                if d.weekday() < 5:
                    frames.append(await self._get(path, {**base, "date": self._yyyymmdd(d)}))
            cur = end + pd.Timedelta(days=1)
        frames = [f for f in frames if f is not None and not f.empty]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    async def get_history_bars_1m(self, symbol: str, d0, d1, session_close: str = "16:00") -> pd.DataFrame:
        """Historical 1-minute RTH bars labelled by bar START (ET naive) - the same convention as everything else in this project.
        Stocks/ETFs use /v3/stock/history/ohlc with the consolidated venue; indices (SPX) use /v3/index/history/ohlc (no volume)."""
        is_index = symbol in ("SPX", "VIX", "NDX", "RUT")
        raw = (await self._ohlc_days("/v3/index/history/ohlc", symbol, d0, d1, {}) if is_index else
               await self._ohlc_days("/v3/stock/history/ohlc", symbol, d0, d1, {"venue": self.cfg.history_venue}))
        if raw.empty:
            return pd.DataFrame()
        ts = self._col(raw, "timestamp", "bar_timestamp", "date_time", "datetime")
        if ts is None:
            raise ProviderError(f"thetadata ohlc response has no timestamp column: {list(raw.columns)}")
        vol = self._col(raw, "volume")
        df = pd.DataFrame({"bar_start": pd.to_datetime(ts), "open": pd.to_numeric(self._col(raw, "open"), errors="coerce"),
                           "high": pd.to_numeric(self._col(raw, "high"), errors="coerce"), "low": pd.to_numeric(self._col(raw, "low"), errors="coerce"),
                           "close": pd.to_numeric(self._col(raw, "close"), errors="coerce"),
                           "volume": pd.to_numeric(vol, errors="coerce").fillna(0.0) if vol is not None else 0.0})
        mins = df["bar_start"].dt.hour * 60 + df["bar_start"].dt.minute
        close_m = int(session_close[:2]) * 60 + int(session_close[3:])
        df = df[(mins >= 570) & (mins < close_m)].dropna(subset=["open", "high", "low", "close"])
        df = df.drop_duplicates("bar_start", keep="last").sort_values("bar_start")
        df["provider"], df["receipt_timestamp"] = self.name, self._clock()
        return df.reset_index(drop=True)

    async def get_calendar_year(self, year: int) -> dict:
        """{date: None (closed) | (open_time|None, close_time|None)} parsed defensively from /v3/calendar/year."""
        df = await self._get("/v3/calendar/year", {"year": year, "format": "json"})
        return parse_calendar(df)

    async def get_open_today(self) -> bool | None:
        """True/False if the terminal says whether the market is open today, None if it cannot be interpreted."""
        df = await self._get("/v3/calendar/open_today", {"format": "json"})
        if df.empty:
            return None
        row = df.iloc[0].to_dict()
        for k in ("is_open", "open", "market_open", "isopen"):
            if k in {x.lower() for x in row}:
                v = {x.lower(): val for x, val in row.items()}[k]
                if isinstance(v, (bool, np.bool_)): return bool(v)
                if str(v).lower() in ("true", "1", "yes", "open"): return True
                if str(v).lower() in ("false", "0", "no", "closed"): return False
        t = str(row.get("type", row.get("status", ""))).lower()
        if t:
            return t not in ("full_close", "closed", "weekend", "holiday")
        return None

    async def get_risk_free_rate(self) -> float | None:
        """Latest annualised rate from /v3/interest_rate/history/eod (decimal, e.g. 0.0425). None if unavailable."""
        end = pd.Timestamp(self._clock()).tz_convert("America/New_York").tz_localize(None).normalize()
        df = await self._get("/v3/interest_rate/history/eod", {"symbol": self.cfg.rate_symbol, "start_date": self._yyyymmdd(end - pd.Timedelta(days=10)),
                                                                "end_date": self._yyyymmdd(end), "format": "json"})
        if df.empty:
            return None
        v = self._col(df, "rate", "value", "close", "yield")
        if v is None:
            return None
        v = pd.to_numeric(v, errors="coerce").dropna()
        if v.empty:
            return None
        x = float(v.iloc[-1])
        return x / 100.0 if x > 1.0 else x                 # providers publish either 4.25 or 0.0425

    async def get_dividends(self, symbol: str, start, end) -> pd.DataFrame:
        """Dividend records (ex_date, amount) from /v3/corporate_action/dividend; empty frame if none/unparseable."""
        df = await self._get("/v3/corporate_action/dividend", {"symbol": symbol, "start_date": self._yyyymmdd(start), "end_date": self._yyyymmdd(end), "format": "json"})
        if df.empty:
            return df
        ex = self._col(df, "ex_date", "ex_dividend_date", "ex_dividend", "date")
        amt = self._col(df, "amount", "dividend", "cash_amount", "value")
        if ex is None or amt is None:
            log.warning("thetadata dividend response columns not understood: %s", list(df.columns))
            return pd.DataFrame()
        return pd.DataFrame({"ex_date": pd.to_datetime(ex), "amount": pd.to_numeric(amt, errors="coerce")}).dropna().sort_values("ex_date").reset_index(drop=True)


CLOSED_WORDS = {"full_close", "closed", "holiday", "weekend", "close", "market_closed"}


def _to_time(v):
    if v is None or (isinstance(v, float) and np.isnan(v)) or str(v).strip() in ("", "None", "null", "nan"):
        return None
    s = str(v).strip()
    try:
        if s.isdigit():                                     # milliseconds since midnight
            return (pd.Timestamp("2000-01-01") + pd.Timedelta(milliseconds=int(s))).time()
        return pd.Timestamp(s if len(s) > 5 else f"2000-01-01 {s}").time()
    except Exception:
        return None


def parse_calendar(df: pd.DataFrame) -> dict:
    """Tolerant calendar parser. Unknown shapes return {} (callers then rely on the rule-based calendar, never guess)."""
    if df is None or df.empty:
        return {}
    low = {c.lower(): c for c in df.columns}
    dcol = low.get("date")
    if dcol is None:
        return {}
    out = {}
    for _, r in df.iterrows():
        row = {k.lower(): v for k, v in r.items()}
        d = pd.Timestamp(str(row["date"])).date()
        typ = str(row.get("type", row.get("status", row.get("market_status", "")))).lower()
        is_open = row.get("is_open", row.get("open_flag"))
        o = _to_time(row.get("open", row.get("open_time", row.get("market_open"))))
        c = _to_time(row.get("close", row.get("close_time", row.get("market_close"))))
        if (is_open is not None and str(is_open).lower() in ("false", "0")) or typ in CLOSED_WORDS or (o is None and c is None and typ in ("", "none") and "open" in low and str(row.get("open")).lower() in ("false", "0")):
            out[d] = None
        else:
            out[d] = (o, c)
    return out
