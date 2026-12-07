import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backtesting.options_replay import (
    OptionQuoteObservation,
    ReplayCandidate,
    ReplayConfig,
    load_replay_dataset,
    replay_candidates,
    save_replay_report,
)
from backtesting.options_data import load_option_market_data, replay_candidates_from_option_data
from backtesting.engine import BacktestConfig, BacktestStrategy, run_backtest
from backtesting.daily_proxy import DailyUpsideLaunchOptionProxy
from settings import ET

SAME_AS_SNAPSHOT = object()


def replay_config():
    return ReplayConfig(
        premium_stop_pct={"ITM": 0.30, "ATM": 0.40, "OTM": 0.50},
        round_trip_commission_per_contract=0.10,
    )


def candidate(candidate_id="c1", bucket="0DTE", tier="ITM", **overrides):
    values = {
        "candidate_id": candidate_id,
        "timestamp": datetime(2026, 12, 4, 10, 0, tzinfo=ET),
        "symbol": "AAPL",
        "engine": "E1",
        "direction": "CALL",
        "bucket": bucket,
        "tier": tier,
        "contract_symbol": "AAPL261204C00100000",
        "expiration": date(2026, 12, 4),
        "underlying_stop": 98.0,
        "option_target2": 4.0,
        "baseline_eligible": True,
        "v27_eligible": True,
    }
    values.update(overrides)
    return ReplayCandidate(**values)


def observation(
    candidate_id,
    stamp,
    bid=2.0,
    ask=2.1,
    underlying=100.0,
    quote_time=SAME_AS_SNAPSHOT,
):
    return OptionQuoteObservation(
        candidate_id=candidate_id,
        timestamp=stamp,
        provider_quote_time=stamp if quote_time is SAME_AS_SNAPSHOT else quote_time,
        bid=bid,
        ask=ask,
        underlying_close=underlying,
    )


def test_replay_exits_on_bid_premium_stop_and_uses_0dte_reason_code():
    item = candidate()
    quotes = [
        observation("c1", item.timestamp),
        observation("c1", item.timestamp + timedelta(minutes=1), bid=1.39, ask=1.45),
    ]

    result = replay_candidates([item], quotes, replay_config())

    assert result.trades[0].exit_reason == "EARLY_0DTE_BID_STOP"
    assert result.trades[0].exit_bid == 1.39
    assert result.trades[0].return_pct == pytest.approx(((1.39 - 2.1) * 100 - 0.1) / (2.1 * 100) * 100)
    assert result.metrics["0DTE"]["baseline"]["completed"] == 1


def test_replay_rejects_missing_stale_and_wide_quotes_without_making_up_results():
    item = candidate(bucket="1-Day")
    quotes = [
        observation("c1", item.timestamp, quote_time=None),
        observation(
            "c1", item.timestamp + timedelta(seconds=1), bid=1.0, ask=1.5,
        ),
    ]
    stale = observation(
        "c1",
        item.timestamp + timedelta(seconds=2),
        quote_time=item.timestamp - timedelta(seconds=6),
    )

    result = replay_candidates([item], quotes + [stale], replay_config())

    assert result.trades[0].exit_reason == "NO_VALID_ENTRY_QUOTE"
    assert result.trades[0].return_pct is None
    assert result.bucket_acceptance["1-Day"]["comparable"] is False


def test_replay_uses_15_45_new_york_eod_close_for_expiry_within_seven_days():
    start = datetime(2026, 12, 4, 15, 44, tzinfo=ZoneInfo("America/New_York"))
    item = candidate(
        timestamp=start,
        bucket="1-Week",
        expiration=date(2026, 12, 9),
        option_target2=10.0,
    )
    quotes = [
        observation("c1", start, bid=2.0, ask=2.1),
        observation("c1", start + timedelta(minutes=2), bid=2.2, ask=2.3),
    ]

    result = replay_candidates([item], quotes, replay_config())

    assert result.trades[0].exit_reason == "EOD_CLOSE_1545_LE_7DTE"


def test_bucket_acceptance_is_not_passed_from_aggregate_results():
    first = candidate(candidate_id="base-loss", bucket="1-Day", tier="ITM")
    second = candidate(
        candidate_id="v27-win",
        bucket="1-Day",
        tier="ATM",
        baseline_eligible=False,
        v27_eligible=True,
        option_target2=2.8,
    )
    quotes = []
    for item, final_bid in ((first, 1.0), (second, 3.0)):
        quotes.extend([
            observation(item.candidate_id, item.timestamp),
            observation(item.candidate_id, item.timestamp + timedelta(minutes=1), bid=final_bid, ask=final_bid + 0.1),
        ])

    result = replay_candidates([first, second], quotes, replay_config())

    assert result.bucket_acceptance["1-Day"]["passed"] is True
    assert result.bucket_acceptance["0DTE"]["passed"] is False
    assert result.acceptance_passed is False
    assert result.metrics["1-Day"]["tiers"]["ATM"]["v27"]["signals"] == 1


def test_jsonl_dataset_load_and_report_round_trip(tmp_path):
    item = candidate(bucket="1-Day")
    quotes = [
        observation("c1", item.timestamp),
        observation("c1", item.timestamp + timedelta(minutes=1), bid=4.1, ask=4.2),
    ]
    candidates_path = tmp_path / "candidates.jsonl"
    observations_path = tmp_path / "quotes.jsonl"
    candidates_path.write_text(
        json.dumps({
            **item.__dict__,
            "timestamp": item.timestamp.isoformat(),
            "expiration": item.expiration.isoformat(),
        }) + "\n",
        encoding="utf-8",
    )
    observations_path.write_text(
        "".join(json.dumps({
            **row.__dict__,
            "timestamp": row.timestamp.isoformat(),
            "provider_quote_time": row.provider_quote_time.isoformat(),
        }) + "\n" for row in quotes),
        encoding="utf-8",
    )

    loaded_candidates, loaded_quotes = load_replay_dataset(candidates_path, observations_path)
    result = replay_candidates(loaded_candidates, loaded_quotes, replay_config())
    report_path = tmp_path / "report.json"
    save_replay_report(report_path, result)

    assert len(loaded_candidates) == 1
    assert len(loaded_quotes) == 2
    assert json.loads(report_path.read_text(encoding="utf-8"))["acceptance_passed"] is False


def test_loads_option_csv_schema_and_preserves_quote_timestamp_semantics(tmp_path):
    source = tmp_path / "options.csv"
    source.write_text(
        "ticker,expiry,timestamp_ny,type,strike,last,bid,ask,volume,open_interest,iv,spot,source,vix\n"
        "AAPL,2026-12-04,2026-12-04 10:00:00,CALL,100,2.05,2.00,2.10,50,300,0.25,100,yfinance,\n"
        "AAPL,2026-12-04,2026-12-04 10:01:00,CALL,100,2.20,2.15,2.25,55,300,0.26,101,yfinance,\n"
        "AAPL,2026-12-04,2026-12-04 10:00:00,PUT,100,1.95,1.90,2.00,40,250,0.24,100,yfinance,\n",
        encoding="utf-8",
    )

    dataset = load_option_market_data(source)

    assert dataset.coverage() == {
        "rows": 3,
        "tickers": ["AAPL"],
        "contracts": 2,
        "timestamps": 2,
        "first_timestamp": "2026-12-04T10:00:00-05:00",
        "last_timestamp": "2026-12-04T10:01:00-05:00",
        "sources": ["yfinance"],
        "valid_nbbo_rows": 3,
    }
    rows = dataset.contracts["AAPL|20261204|100.000|C"]
    assert rows[0].iv == pytest.approx(0.25)
    assert rows[1].spot == pytest.approx(101.0)
    observations = dataset.observations_for_candidate(
        "candidate-1", "AAPL", date(2026, 12, 4), "CALL", 100.0
    )
    assert len(observations) == 2
    assert observations[0].provider_quote_time is None

    timestamped = dataset.observations_for_candidate(
        "candidate-1",
        "AAPL",
        date(2026, 12, 4),
        "C",
        100.0,
        timestamp_is_provider_quote_time=True,
    )
    assert timestamped[0].provider_quote_time == timestamped[0].timestamp
    directory_dataset = load_option_market_data(tmp_path)
    assert directory_dataset.coverage()["rows"] == 3


def test_loader_rejects_duplicate_contract_timestamp_and_missing_columns(tmp_path):
    source = tmp_path / "options.csv"
    header = "ticker,expiry,timestamp_ny,type,strike,last,bid,ask,volume,open_interest,iv,spot,source,vix\n"
    row = "AAPL,2026-12-04,2026-12-04 10:00:00,CALL,100,2.05,2.00,2.10,50,300,0.25,100,yfinance,\n"
    source.write_text(header + row + row, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate observation"):
        load_option_market_data(source)

    source.write_text("ticker,expiry\nAAPL,2026-12-04\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required columns"):
        load_option_market_data(source)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="no CSV option data files"):
        load_option_market_data(empty)


def test_csv_option_data_can_drive_the_contract_replay(tmp_path):
    source = tmp_path / "options.csv"
    source.write_text(
        "ticker,expiry,timestamp_ny,type,strike,last,bid,ask,volume,open_interest,iv,spot,source,vix\n"
        "AAPL,2026-12-04,2026-12-04 10:00:00,CALL,100,2.05,2.00,2.10,50,300,0.25,100,yfinance,\n"
        "AAPL,2026-12-04,2026-12-04 10:01:00,CALL,100,1.42,1.40,1.50,55,300,0.26,101,yfinance,\n",
        encoding="utf-8",
    )
    market_data = load_option_market_data(source)
    item = candidate(timestamp=datetime(2026, 12, 4, 10, 0, tzinfo=ZoneInfo("America/New_York")))

    unverified = replay_candidates_from_option_data([item], market_data, replay_config())
    assert unverified.trades[0].exit_reason == "NO_VALID_ENTRY_QUOTE"

    verified = replay_candidates_from_option_data(
        [item],
        market_data,
        replay_config(),
        timestamp_is_provider_quote_time=True,
    )
    assert verified.trades[0].exit_reason == "EARLY_0DTE_BID_STOP"
    assert verified.trades[0].exit_bid == pytest.approx(1.40)


def test_loads_bracketed_wide_chain_rows_as_compact_call_and_put_quotes(tmp_path):
    source = tmp_path / "aapl_2021_2023.csv"
    source.write_text(
        "[QUOTE_UNIXTIME], [QUOTE_READTIME], [QUOTE_DATE], [EXPIRE_DATE], [DTE], "
        "[UNDERLYING_LAST], [C_DELTA], [C_GAMMA], [C_VEGA], [C_THETA], [C_RHO], "
        "[C_IV], [C_VOLUME], [C_LAST], [C_BID], [C_ASK], [P_BID], [P_ASK], "
        "[P_SIZE], [P_LAST], [P_DELTA], [P_GAMMA], [P_VEGA], [P_THETA], [P_RHO], "
        "[P_IV], [P_VOLUME], [STRIKE]\n"
        "1609794000, 2021-01-04 16:00, 2021-01-04, 2021-01-15, 11, 130, "
        "0.55, 0.02, 0.10, -0.03, 0.01, 0.25, 100, 4.1, 4.0, 4.2, "
        "3.0, 3.2, 10x10, 3.1, -0.45, 0.02, 0.09, -0.02, -0.01, 0.28, 80, 130\n"
        "1609880400, 2021-01-05 16:00, 2021-01-05, 2021-01-15, 10, 132, "
        "0.56, 0.02, 0.10, -0.03, 0.01, 0.26, 110, 4.4, 4.3, 4.5, "
        "2.8, 3.0, 10x10, 2.9, -0.44, 0.02, 0.09, -0.02, -0.01, 0.27, 90, 130\n",
        encoding="utf-8",
    )

    market_data = load_option_market_data(source)

    assert market_data.coverage() == {
        "rows": 4,
        "tickers": ["AAPL"],
        "contracts": 2,
        "timestamps": 2,
        "first_timestamp": "2021-01-04T16:00:00-05:00",
        "last_timestamp": "2021-01-05T16:00:00-05:00",
        "sources": ["historical_csv"],
        "valid_nbbo_rows": 4,
    }
    calls = market_data.observations_for_candidate(
        "call", "AAPL", date(2021, 1, 15), "CALL", 130
    )
    puts = market_data.observations_for_candidate(
        "put", "AAPL", date(2021, 1, 15), "PUT", 130
    )
    assert calls[0].timestamp == datetime(
        2021, 1, 4, 16, 0, tzinfo=ZoneInfo("America/New_York")
    )
    assert calls[0].bid == pytest.approx(4.0)
    assert calls[0].ask == pytest.approx(4.2)
    assert calls[1].underlying_close == pytest.approx(132.0)
    assert puts[0].bid == pytest.approx(3.0)
    assert calls[0].provider_quote_time is None
    assert calls[0].timestamp == market_data.observations_for_candidate(
        "call",
        "AAPL",
        date(2021, 1, 15),
        "CALL",
        130,
        timestamp_is_provider_quote_time=True,
    )[0].provider_quote_time
    with pytest.raises(RuntimeError, match="stored compactly"):
        _ = market_data.contracts


def test_wide_chain_loader_rejects_timestamp_field_disagreement(tmp_path):
    source = tmp_path / "aapl_history.csv"
    source.write_text(
        "[QUOTE_UNIXTIME], [QUOTE_READTIME], [QUOTE_DATE], [EXPIRE_DATE], [DTE], "
        "[UNDERLYING_LAST], [C_DELTA], [C_IV], [C_VOLUME], [C_LAST], [C_BID], "
        "[C_ASK], [P_BID], [P_ASK], [P_LAST], [P_VOLUME], [P_IV], [P_DELTA], [STRIKE]\n"
        "1609794000, 2021-01-05 16:00, 2021-01-04, 2021-01-15, 11, 130, "
        "0.55, 0.25, 100, 4.1, 4.0, 4.2, 3.0, 3.2, 3.1, 80, 0.28, -0.45, 130\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="QUOTE_UNIXTIME does not match QUOTE_READTIME"):
        load_option_market_data(source)


def test_wide_chain_loader_rejects_duplicate_contract_snapshots(tmp_path):
    source = tmp_path / "aapl_history.csv"
    header = (
        "[QUOTE_UNIXTIME], [QUOTE_READTIME], [QUOTE_DATE], [EXPIRE_DATE], [DTE], "
        "[UNDERLYING_LAST], [C_DELTA], [C_IV], [C_VOLUME], [C_LAST], [C_BID], "
        "[C_ASK], [P_BID], [P_ASK], [P_LAST], [P_VOLUME], [P_IV], [P_DELTA], [STRIKE]\n"
    )
    row = (
        "1609794000, 2021-01-04 16:00, 2021-01-04, 2021-01-15, 11, 130, "
        "0.55, 0.25, 100, 4.1, 4.0, 4.2, 3.0, 3.2, 3.1, 80, 0.28, -0.45, 130\n"
    )
    source.write_text(header + row + row, encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate expiry/strike/timestamp"):
        load_option_market_data(source)


def test_daily_options_file_loads_contract_bars_for_backtrader_and_replay(tmp_path):
    source = tmp_path / "AAPL_options_daily_backtest.csv"
    source.write_text(
        "trade_date,symbol,occ_symbol,expiration,dte,strike,right,open,high,low,close,"
        "volume,count,bid,ask,bid_size,ask_size,mid,spread,spread_pct,quote_valid,"
        "open_interest,underlying_open,underlying_high,underlying_low,underlying_close,"
        "underlying_volume,moneyness,last_trade\n"
        "2025-12-04,AAPL,AAPL251219C00235000,2025-12-19,15,235,C,2,2.2,1.9,2.1,"
        "100,10,1.95,2.05,20,20,2,0.1,0.05,1,100,280,282,279,281,1000000,1.0,"
        "2025-12-04T15:59:00\n"
        "2025-12-05,AAPL,AAPL251219C00235000,2025-12-19,14,235,C,2.2,2.5,2.1,2.4,"
        "110,11,2.3,2.4,20,20,2.35,0.1,0.04,1,110,281,283,280,282,1100000,1.0,"
        "2025-12-05T15:59:00\n"
        "2025-12-08,AAPL,AAPL251219C00235000,2025-12-19,11,235,C,2.5,2.8,2.4,2.7,"
        "120,12,2.6,2.7,20,20,2.65,0.1,0.04,1,120,282,284,281,283,1200000,1.0,"
        "2025-12-08T15:59:00\n"
        "2025-12-09,AAPL,AAPL251219C00235000,2025-12-19,10,235,C,2.7,3.0,2.6,2.9,"
        "130,13,2.8,2.9,20,20,2.85,0.1,0.04,1,130,283,285,282,284,1300000,1.0,"
        "2025-12-09T15:59:00\n",
        encoding="utf-8",
    )

    market_data = load_option_market_data(source)
    bars = market_data.option_bars("AAPL251219C00235000")

    assert list(bars.columns) == ["open", "high", "low", "close", "volume"]
    assert len(bars) == 4
    assert bars.index[0] == datetime(
        2025, 12, 4, 16, tzinfo=ZoneInfo("America/New_York")
    )
    observations = market_data.observations_for_candidate(
        "daily",
        "AAPL",
        date(2025, 12, 19),
        "CALL",
        235,
    )
    assert len(observations) == 4
    assert observations[0].provider_quote_time is None
    assert observations[0].underlying_close == pytest.approx(281)
    underlying = market_data.underlying_bars("AAPL")
    assert len(underlying) == 4
    assert underlying.iloc[0]["close"] == pytest.approx(281)

    class BuyThenClose(BacktestStrategy):
        def next(self):
            if len(self) == 1:
                self.buy()
            elif len(self) == 3 and self.position:
                self.close()

    result = run_backtest(
        bars,
        BuyThenClose,
        BacktestConfig(
            initial_cash=1000,
            commission_rate=0,
            contract_multiplier=100,
            stake=1,
            max_position_pct=25,
        ),
        symbol="AAPL251219C00235000",
    )
    assert result.closed_trades == 1
    assert result.ending_value > result.starting_cash
