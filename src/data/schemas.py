"""Raw-file schemas (as delivered) and the canonical internal schemas."""
RAW_UNDERLYING = ["trade_date", "ts_et", "ts_utc", "open", "high", "low", "close", "volume", "source_file"]
RAW_OPTION_VOLUME = ["trade_date", "ts_et", "ts_utc", "contract_id", "symbol", "expiration", "strike",
                     "right", "volume", "high", "low", "vwap", "count", "close", "open", "source_file"]
RAW_CONTRACTS = ["contract_id", "symbol", "expiration", "strike", "right"]

UNDERLYING_COLS = ["timestamp", "symbol", "open", "high", "low", "close", "volume"]

# Fields the strategy spec wants but the compiled files do NOT provide. Never fabricate them.
SPEC_OPTION_FIELDS = ["bid", "ask", "last", "volume", "open_interest", "implied_volatility",
                      "delta", "gamma", "theta", "vega", "underlying_price", "contract_multiplier"]
