"""Load timestamped option-chain rows from the project's supported CSV formats."""

from dataclasses import dataclass
from datetime import date, datetime
import math
from pathlib import Path
from typing import Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from backtesting.options_replay import (
    OptionQuoteObservation,
    ReplayCandidate,
    ReplayConfig,
    ReplayResult,
    replay_candidates,
)

NEW_YORK = ZoneInfo("America/New_York")
REQUIRED_COLUMNS = {
    "ticker",
    "expiry",
    "timestamp_ny",
    "type",
    "strike",
    "last",
    "bid",
    "ask",
    "volume",
    "open_interest",
    "iv",
    "spot",
    "source",
    "vix",
}
WIDE_COLUMNS = {
    "quote_unixtime",
    "quote_readtime",
    "quote_date",
    "expire_date",
    "dte",
    "underlying_last",
    "strike",
    "c_delta",
    "c_iv",
    "c_volume",
    "c_last",
    "c_bid",
    "c_ask",
    "p_bid",
    "p_ask",
    "p_last",
    "p_delta",
    "p_iv",
    "p_volume",
}
WIDE_OPTIONAL_COLUMNS = {
    "c_gamma",
    "c_vega",
    "c_theta",
    "c_rho",
    "p_gamma",
    "p_vega",
    "p_theta",
    "p_rho",
}
DAILY_OPTION_COLUMNS = {
    "trade_date",
    "symbol",
    "occ_symbol",
    "expiration",
    "dte",
    "strike",
    "right",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "bid",
    "ask",
    "underlying_open",
    "underlying_high",
    "underlying_low",
    "underlying_close",
    "underlying_volume",
}
WIDE_VALUE_COLUMNS = (
    "quote_unixtime",
    "expiry",
    "dte",
    "strike",
    "spot",
    "c_delta",
    "c_gamma",
    "c_vega",
    "c_theta",
    "c_rho",
    "c_iv",
    "c_volume",
    "c_last",
    "c_bid",
    "c_ask",
    "p_bid",
    "p_ask",
    "p_last",
    "p_volume",
    "p_iv",
    "p_delta",
    "p_gamma",
    "p_vega",
    "p_theta",
    "p_rho",
)


@dataclass(frozen=True)
class _WideOptionFrame:
    ticker: str
    frame: pd.DataFrame


@dataclass(frozen=True)
class _DailyOptionFrame:
    frame: pd.DataFrame


@dataclass(frozen=True)
class OptionMarketRow:
    ticker: str
    expiry: date
    timestamp: datetime
    right: str
    strike: float
    last: Optional[float]
    bid: Optional[float]
    ask: Optional[float]
    volume: Optional[float]
    open_interest: Optional[float]
    iv: Optional[float]
    spot: Optional[float]
    source: str
    vix: Optional[float]

    @property
    def contract_key(self):
        return "%s|%s|%.3f|%s" % (
            self.ticker,
            self.expiry.strftime("%Y%m%d"),
            self.strike,
            self.right,
        )

    @property
    def spread_pct(self):
        if self.bid is None or self.ask is None or self.bid <= 0 or self.ask <= self.bid:
            return None
        mid = (self.bid + self.ask) / 2.0
        return (self.ask - self.bid) / mid

    @property
    def valid_nbbo(self):
        return self.spread_pct is not None


@dataclass(frozen=True)
class OptionMarketData:
    rows: Tuple[OptionMarketRow, ...]
    wide_frames: Tuple[_WideOptionFrame, ...] = ()
    daily_frames: Tuple[_DailyOptionFrame, ...] = ()

    @property
    def contracts(self) -> Dict[str, Tuple[OptionMarketRow, ...]]:
        if self.wide_frames:
            raise RuntimeError(
                "wide option files are stored compactly; query observations_for_candidate instead"
            )
        grouped = {}
        for row in self.rows:
            grouped.setdefault(row.contract_key, []).append(row)
        return {key: tuple(value) for key, value in grouped.items()}

    def coverage(self):
        timestamps = {row.timestamp for row in self.rows}
        tickers = {row.ticker for row in self.rows}
        sources = {row.source for row in self.rows}
        contract_keys = {row.contract_key for row in self.rows}
        valid_nbbo_rows = sum(row.valid_nbbo for row in self.rows)
        row_count = len(self.rows)
        for wide in self.wide_frames:
            frame = wide.frame
            tickers.add(wide.ticker)
            sources.add("historical_csv")
            row_count += len(frame) * 2
            contract_keys.update(
                "%s|%s|%.3f|%s" % (wide.ticker, expiry, strike, right)
                for expiry, strike in frame[["expiry", "strike"]].drop_duplicates().itertuples(
                    index=False, name=None
                )
                for right in ("C", "P")
            )
            timestamps.update(
                pd.to_datetime(frame["quote_unixtime"].unique(), unit="s", utc=True)
                .tz_convert(NEW_YORK)
                .to_pydatetime()
            )
            for side in ("c", "p"):
                bid = frame[side + "_bid"]
                ask = frame[side + "_ask"]
                valid_nbbo_rows += int(((bid > 0) & (ask > bid)).sum())
        for daily in self.daily_frames:
            frame = daily.frame
            tickers.update(frame["symbol"].unique())
            sources.add("historical_csv")
            row_count += len(frame)
            contract_keys.update(
                "%s|%s|%.3f|%s" % (symbol, expiry, strike, right)
                for symbol, expiry, strike, right in frame[
                    ["symbol", "expiration", "strike", "right"]
                ].drop_duplicates().itertuples(index=False, name=None)
            )
            timestamps.update(
                pd.DatetimeIndex(frame["timestamp"]).unique().to_pydatetime()
            )
            valid_nbbo_rows += int(
                ((frame["bid"] > 0) & (frame["ask"] > frame["bid"])).sum()
            )
        timestamps = sorted(timestamps)
        return {
            "rows": row_count,
            "tickers": sorted(tickers),
            "contracts": len(contract_keys),
            "timestamps": len(timestamps),
            "first_timestamp": timestamps[0].isoformat() if timestamps else None,
            "last_timestamp": timestamps[-1].isoformat() if timestamps else None,
            "sources": sorted(sources),
            "valid_nbbo_rows": valid_nbbo_rows,
        }

    def observations_for_candidate(
        self,
        candidate_id,
        ticker,
        expiration,
        right,
        strike,
        *,
        timestamp_is_provider_quote_time=False,
    ):
        """Adapt one contract's rows to the replay schema.

        By default, the source timestamp is treated as the observation time
        only. Opt in to provider quote time only if the dataset documentation
        guarantees it is the actual quote timestamp.
        """
        ticker = ticker.upper()
        right = _normalize_right(right)
        if isinstance(expiration, datetime):
            raise TypeError("expiration must be a date")
        if not isinstance(expiration, date):
            expiration = date.fromisoformat(str(expiration))
        key = "%s|%s|%.3f|%s" % (
            ticker,
            expiration.strftime("%Y%m%d"),
            float(strike),
            right,
        )
        observations = [
            OptionQuoteObservation(
                candidate_id=candidate_id,
                timestamp=row.timestamp,
                provider_quote_time=(
                    row.timestamp if timestamp_is_provider_quote_time else None
                ),
                bid=row.bid,
                ask=row.ask,
                underlying_close=row.spot,
            )
            for row in self._narrow_contracts().get(key, ())
        ]
        for wide in self.wide_frames:
            if wide.ticker != ticker:
                continue
            frame = wide.frame
            selected = frame[
                (frame["expiry"] == expiration.isoformat())
                & (frame["strike"] == float(strike))
            ]
            side = "c" if right == "C" else "p"
            for row in selected.itertuples(index=False):
                timestamp = datetime.fromtimestamp(row.quote_unixtime, NEW_YORK)
                observations.append(
                    OptionQuoteObservation(
                        candidate_id=candidate_id,
                        timestamp=timestamp,
                        provider_quote_time=(
                            timestamp if timestamp_is_provider_quote_time else None
                        ),
                        bid=_number_or_none(getattr(row, side + "_bid")),
                        ask=_number_or_none(getattr(row, side + "_ask")),
                        underlying_close=_number_or_none(row.spot),
                    )
                )
        for daily in self.daily_frames:
            frame = daily.frame
            selected = frame[
                (frame["symbol"] == ticker)
                & (frame["expiration"] == expiration.isoformat())
                & (frame["strike"] == float(strike))
                & (frame["right"] == right)
            ]
            for row in selected.itertuples(index=False):
                observations.append(
                    OptionQuoteObservation(
                        candidate_id=candidate_id,
                        timestamp=row.timestamp.to_pydatetime(),
                        provider_quote_time=(
                            row.timestamp.to_pydatetime()
                            if timestamp_is_provider_quote_time
                            else None
                        ),
                        bid=_number_or_none(row.bid),
                        ask=_number_or_none(row.ask),
                        underlying_close=_number_or_none(row.underlying_close),
                    )
                )
        return tuple(sorted(observations, key=lambda row: row.timestamp))

    def option_bars(self, occ_symbol):
        """Return one contract's daily option OHLCV bars for Backtrader."""
        contract = str(occ_symbol).strip().upper()
        if not contract:
            raise ValueError("occ_symbol must not be empty")
        frames = [
            daily.frame.loc[
                daily.frame["occ_symbol"] == contract,
                ["timestamp", "open", "high", "low", "close", "volume"],
            ]
            for daily in self.daily_frames
        ]
        frames = [frame for frame in frames if not frame.empty]
        if not frames:
            raise ValueError("no daily option bars found for %s" % contract)
        bars = pd.concat(frames, ignore_index=True)
        if bars["timestamp"].duplicated().any():
            raise ValueError("duplicate daily bars found for %s" % contract)
        bars = bars.set_index("timestamp").sort_index()
        bars.index.name = "timestamp"
        return bars

    def underlying_bars(self, ticker):
        """Return deduplicated daily underlying OHLCV bars from the daily options file."""
        symbol = str(ticker).strip().upper()
        if not symbol:
            raise ValueError("ticker must not be empty")
        columns = [
            "underlying_open",
            "underlying_high",
            "underlying_low",
            "underlying_close",
            "underlying_volume",
        ]
        frames = [
            daily.frame.loc[daily.frame["symbol"] == symbol, ["timestamp", *columns]]
            for daily in self.daily_frames
        ]
        frames = [frame for frame in frames if not frame.empty]
        if not frames:
            raise ValueError("no daily underlying bars found for %s" % symbol)
        combined = pd.concat(frames, ignore_index=True)
        conflicts = combined.groupby("timestamp", sort=False)[columns].nunique(
            dropna=False
        )
        if (conflicts > 1).any().any():
            raise ValueError("conflicting underlying bars found for %s" % symbol)
        bars = combined.drop_duplicates(subset=["timestamp"]).set_index("timestamp")
        bars = bars.rename(
            columns={
                "underlying_open": "open",
                "underlying_high": "high",
                "underlying_low": "low",
                "underlying_close": "close",
                "underlying_volume": "volume",
            }
        )
        bars.index.name = "timestamp"
        return bars.sort_index()

    def _narrow_contracts(self):
        grouped = {}
        for row in self.rows:
            grouped.setdefault(row.contract_key, []).append(row)
        return grouped


def _normalize_right(value):
    normalized = str(value).strip().upper()
    if normalized in ("CALL", "C"):
        return "C"
    if normalized in ("PUT", "P"):
        return "P"
    raise ValueError("option type must be CALL/PUT or C/P")


def _optional_float(value, column, row_number):
    if pd.isna(value) or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("row %d has invalid %s value" % (row_number, column)) from exc
    if not math.isfinite(result):
        return None
    return result


def _number_or_none(value):
    if pd.isna(value):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _timestamp_ny(value, row_number):
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("row %d has invalid timestamp_ny" % row_number) from exc
    if pd.isna(timestamp):
        raise ValueError("row %d has invalid timestamp_ny" % row_number)
    if timestamp.tzinfo is None:
        return timestamp.to_pydatetime().replace(tzinfo=NEW_YORK)
    return timestamp.tz_convert(NEW_YORK).to_pydatetime()


def _normalized_column(column):
    return str(column).strip().strip("[]").strip().lower()


def _inferred_ticker(path, override):
    if override:
        return str(override).strip().upper()
    prefix = Path(path).stem.split("_", 1)[0]
    if not prefix or not prefix.isalnum():
        raise ValueError(
            "wide option CSV needs ticker=... when it cannot be inferred from its filename"
        )
    return prefix.upper()


def _load_narrow_file(source_path, seen):
    frame = pd.read_csv(source_path)
    frame.columns = [_normalized_column(column) for column in frame.columns]
    if not frame.columns.is_unique:
        raise ValueError("option CSV column names must be unique")
    if frame.empty:
        return []
    missing = sorted(REQUIRED_COLUMNS - set(frame.columns))
    if missing:
        raise ValueError("option CSV missing required columns: %s" % ", ".join(missing))

    records = []
    for index, row in frame.iterrows():
        row_number = index + 2
        ticker = str(row["ticker"]).strip().upper()
        if not ticker or ticker == "NAN":
            raise ValueError("row %d has empty ticker" % row_number)
        try:
            expiration = date.fromisoformat(str(row["expiry"]).strip()[:10])
        except (TypeError, ValueError) as exc:
            raise ValueError("row %d has invalid expiry" % row_number) from exc
        timestamp = _timestamp_ny(row["timestamp_ny"], row_number)
        right = _normalize_right(row["type"])
        strike = _optional_float(row["strike"], "strike", row_number)
        if strike is None or strike <= 0:
            raise ValueError("row %d strike must be positive" % row_number)
        values = {
            column: _optional_float(row[column], column, row_number)
            for column in (
                "last",
                "bid",
                "ask",
                "volume",
                "open_interest",
                "iv",
                "spot",
                "vix",
            )
        }
        source = str(row["source"]).strip()
        if not source or source.lower() == "nan":
            source = "unknown"
        market_row = OptionMarketRow(
            ticker=ticker,
            expiry=expiration,
            timestamp=timestamp,
            right=right,
            strike=strike,
            source=source,
            **values,
        )
        identity = market_row.contract_key, timestamp
        if identity in seen:
            raise ValueError(
                "duplicate observation for %s at %s"
                % (market_row.contract_key, timestamp.isoformat())
            )
        seen.add(identity)
        records.append(market_row)
    return records


def _load_wide_file(source_path, ticker):
    chunks = []
    required = WIDE_COLUMNS
    try:
        reader = pd.read_csv(
            source_path,
            usecols=lambda column: _normalized_column(column)
            in required | WIDE_OPTIONAL_COLUMNS,
            dtype=str,
            chunksize=100_000,
        )
        for chunk in reader:
            original_columns = list(chunk.columns)
            normalized = [_normalized_column(column) for column in original_columns]
            if len(set(normalized)) != len(normalized):
                raise ValueError("option CSV column names must be unique")
            chunk.columns = normalized
            missing = sorted(required - set(chunk.columns))
            if missing:
                raise ValueError(
                    "wide option CSV missing required columns: %s" % ", ".join(missing)
                )
            quote_epoch = pd.to_numeric(chunk["quote_unixtime"], errors="coerce")
            if quote_epoch.isna().any():
                raise ValueError("wide option CSV contains an invalid QUOTE_UNIXTIME")
            quote_epoch = quote_epoch.astype("int64")
            quote_time_ny = pd.to_datetime(
                quote_epoch, unit="s", utc=True
            ).dt.tz_convert(NEW_YORK)
            quote_date = chunk["quote_date"].str.strip()
            if (quote_time_ny.dt.strftime("%Y-%m-%d") != quote_date).any():
                raise ValueError("QUOTE_UNIXTIME does not match QUOTE_DATE")
            read_time = pd.to_datetime(
                chunk["quote_readtime"].str.strip(), errors="coerce"
            )
            if read_time.isna().any() or (
                read_time.dt.strftime("%Y-%m-%d %H:%M")
                != quote_time_ny.dt.strftime("%Y-%m-%d %H:%M")
            ).any():
                raise ValueError("QUOTE_UNIXTIME does not match QUOTE_READTIME")
            expiration = pd.to_datetime(
                chunk["expire_date"].str.strip(), errors="coerce"
            )
            if expiration.isna().any():
                raise ValueError("wide option CSV contains an invalid EXPIRE_DATE")
            strike = pd.to_numeric(chunk["strike"], errors="coerce")
            if strike.isna().any() or (strike <= 0).any():
                raise ValueError("wide option CSV contains an invalid STRIKE")

            values = pd.DataFrame(
                {
                    "quote_unixtime": quote_epoch.to_numpy(),
                    "expiry": expiration.dt.strftime("%Y-%m-%d").to_numpy(),
                    "strike": strike.to_numpy(dtype="float64"),
                    "spot": pd.to_numeric(
                        chunk["underlying_last"], errors="coerce"
                    ).to_numpy(dtype="float64"),
                }
            )
            for column in WIDE_VALUE_COLUMNS:
                if column in values.columns or column == "expiry":
                    continue
                source_column = {
                    "spot": "underlying_last",
                }.get(column, column)
                if source_column not in chunk.columns:
                    values[column] = float("nan")
                else:
                    values[column] = pd.to_numeric(
                        chunk[source_column], errors="coerce"
                    ).to_numpy(dtype="float64")
            chunks.append(values)
    except pd.errors.EmptyDataError as exc:
        raise ValueError("option CSV contains no rows") from exc
    if not chunks:
        raise ValueError("option CSV contains no option rows")
    frame = pd.concat(chunks, ignore_index=True, copy=False)
    if frame.duplicated(subset=["quote_unixtime", "expiry", "strike"]).any():
        raise ValueError("wide option CSV contains duplicate expiry/strike/timestamp rows")
    return _WideOptionFrame(ticker=_inferred_ticker(source_path, ticker), frame=frame)


def _load_daily_file(source_path):
    chunks = []
    try:
        reader = pd.read_csv(
            source_path,
            usecols=lambda column: _normalized_column(column) in DAILY_OPTION_COLUMNS,
            dtype=str,
            chunksize=100_000,
        )
        for chunk in reader:
            normalized_columns = [_normalized_column(column) for column in chunk.columns]
            if len(set(normalized_columns)) != len(normalized_columns):
                raise ValueError("option CSV column names must be unique")
            chunk.columns = normalized_columns
            missing = sorted(DAILY_OPTION_COLUMNS - set(chunk.columns))
            if missing:
                raise ValueError(
                    "daily option CSV missing required columns: %s" % ", ".join(missing)
                )
            trade_date = pd.to_datetime(chunk["trade_date"].str.strip(), errors="coerce")
            expiration = pd.to_datetime(chunk["expiration"].str.strip(), errors="coerce")
            strike = pd.to_numeric(chunk["strike"], errors="coerce")
            if trade_date.isna().any():
                raise ValueError("daily option CSV contains an invalid TRADE_DATE")
            if expiration.isna().any():
                raise ValueError("daily option CSV contains an invalid EXPIRATION")
            if strike.isna().any() or (strike <= 0).any():
                raise ValueError("daily option CSV contains an invalid STRIKE")
            frame = pd.DataFrame(
                {
                    "trade_date": trade_date.dt.strftime("%Y-%m-%d"),
                    "timestamp": (
                        trade_date.dt.tz_localize(NEW_YORK) + pd.Timedelta(hours=16)
                    ),
                    "symbol": chunk["symbol"].str.strip().str.upper(),
                    "occ_symbol": chunk["occ_symbol"].str.strip().str.upper(),
                    "expiration": expiration.dt.strftime("%Y-%m-%d"),
                    "strike": strike.to_numpy(dtype="float64"),
                    "right": chunk["right"].map(_normalize_right).to_numpy(),
                }
            )
            if (
                frame["symbol"].isna().any()
                or frame["occ_symbol"].isna().any()
                or (frame["symbol"] == "").any()
                or (frame["occ_symbol"] == "").any()
                or (frame["symbol"] == "NAN").any()
                or (frame["occ_symbol"] == "NAN").any()
            ):
                raise ValueError("daily option CSV contains an empty symbol")
            for column in (
                "open",
                "high",
                "low",
                "close",
                "volume",
                "bid",
                "ask",
                "underlying_open",
                "underlying_high",
                "underlying_low",
                "underlying_close",
                "underlying_volume",
            ):
                frame[column] = pd.to_numeric(
                    chunk[column], errors="coerce"
                ).to_numpy(dtype="float64")
            chunks.append(frame)
    except pd.errors.EmptyDataError as exc:
        raise ValueError("option CSV contains no rows") from exc
    if not chunks:
        raise ValueError("option CSV contains no option rows")
    frame = pd.concat(chunks, ignore_index=True, copy=False)
    if frame.duplicated(subset=["trade_date", "occ_symbol"]).any():
        raise ValueError("daily option CSV contains duplicate contract/date rows")
    frame = frame.drop(columns=["trade_date"], errors="ignore")
    return _DailyOptionFrame(frame=frame)


def load_option_market_data(path, *, ticker=None) -> OptionMarketData:
    """Load narrow option rows or compact wide call/put chain snapshots.

    The wide schema is retained as a numeric DataFrame, not expanded into
    Python objects. Missing and invalid quote values remain missing for replay
    validation. Duplicate narrow observations are rejected.
    """
    source_path = Path(path)
    if source_path.is_dir():
        csv_files = sorted(source_path.glob("*.csv"))
        if not csv_files:
            raise ValueError("no CSV option data files found in %s" % source_path)
    else:
        csv_files = [source_path]
    records = []
    wide_frames = []
    daily_frames = []
    seen = set()
    for csv_file in csv_files:
        header = pd.read_csv(csv_file, nrows=0)
        columns = {_normalized_column(column) for column in header.columns}
        if REQUIRED_COLUMNS.issubset(columns):
            records.extend(_load_narrow_file(csv_file, seen))
        elif WIDE_COLUMNS.issubset(columns):
            wide_frames.append(_load_wide_file(csv_file, ticker))
        elif DAILY_OPTION_COLUMNS.issubset(columns):
            daily_frames.append(_load_daily_file(csv_file))
        else:
            required = min(
                (REQUIRED_COLUMNS, WIDE_COLUMNS, DAILY_OPTION_COLUMNS),
                key=lambda schema: len(schema - columns),
            )
            missing = sorted(required - columns)
            raise ValueError(
                "option CSV missing required columns: %s" % ", ".join(missing)
            )
    if not records and not wide_frames and not daily_frames:
        raise ValueError("option CSV contains no option rows")
    records.sort(key=lambda item: (item.timestamp, item.contract_key))
    return OptionMarketData(tuple(records), tuple(wide_frames), tuple(daily_frames))


def replay_candidates_from_option_data(
    candidates,
    market_data: OptionMarketData,
    config: ReplayConfig,
    *,
    timestamp_is_provider_quote_time=False,
) -> ReplayResult:
    """Run replay candidates against matching contracts loaded from CSV."""
    candidate_rows = tuple(candidates)
    if any(not isinstance(candidate, ReplayCandidate) for candidate in candidate_rows):
        raise TypeError("candidates must contain ReplayCandidate values")
    if not isinstance(market_data, OptionMarketData):
        raise TypeError("market_data must be an OptionMarketData value")
    observations = []
    for candidate in candidate_rows:
        observations.extend(
            market_data.observations_for_candidate(
                candidate.candidate_id,
                candidate.symbol,
                candidate.expiration,
                candidate.direction,
                _candidate_strike(candidate.contract_symbol, candidate.symbol),
                timestamp_is_provider_quote_time=timestamp_is_provider_quote_time,
            )
        )
    return replay_candidates(candidate_rows, observations, config)


def _candidate_strike(contract_symbol, ticker):
    """Read the numeric strike from the standard OCC option symbol."""
    if not contract_symbol.startswith(ticker):
        raise ValueError("contract symbol does not match candidate ticker")
    suffix = contract_symbol[len(ticker):]
    if len(suffix) < 15:
        raise ValueError("contract symbol must use the standard OCC format")
    strike_text = suffix[-8:]
    if not strike_text.isdigit():
        raise ValueError("contract symbol has an invalid OCC strike")
    return int(strike_text) / 1000.0
