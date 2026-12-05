import os
import time
from datetime import datetime, timedelta
import pandas as pd

from alpaca.common.exceptions import APIError
from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.requests import OptionBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetStatus
from alpaca.trading.requests import GetOptionContractsRequest

# ==========================================
# 1. CONFIGURATION
# ==========================================
API_KEY = "YOUR_API_KEY"
SECRET_KEY = "YOUR_SECRET_KEY"

SYMBOL = "AAPL"
DAYS_BACK = 365
TIMEFRAME = TimeFrame(1, TimeFrameUnit.Minute)  # Change to 5 or 15 mins to reduce file size
BATCH_SIZE = 50                                 # Number of contracts per API call
OUTPUT_DIR = "aapl_options_data"

# Rate Limit Settings (Alpaca Free Tier = 200 req/min -> ~0.35s delay)
# If on Algo Trader Plus (10,000 req/min), you can lower REQUEST_DELAY to 0.05
REQUEST_DELAY = 0.35
MAX_RETRIES = 5

os.makedirs(OUTPUT_DIR, exist_ok=True)

# ==========================================
# 2. RATE-LIMIT SAFE API WRAPPER
# ==========================================
def execute_with_retry(func, *args, **kwargs):
    """Executes an Alpaca API call with exponential backoff on HTTP 429 errors."""
    for attempt in range(MAX_RETRIES):
        try:
            time.sleep(REQUEST_DELAY)  # Proactive pacing
            return func(*args, **kwargs)
        except APIError as e:
            if e.status_code == 429:
                wait_time = (2 ** attempt) * 5  # 5s, 10s, 20s, 40s, 80s
                print(f"[Rate Limit 429] Sleeping for {wait_time}s before retry {attempt + 1}/{MAX_RETRIES}...")
                time.sleep(wait_time)
            else:
                raise e
        except Exception as e:
            wait_time = (2 ** attempt) * 2
            print(f"[Network/API Error] {e}. Retrying in {wait_time}s...")
            time.sleep(wait_time)
            
    raise RuntimeError(f"Failed API call after {MAX_RETRIES} retries.")

# ==========================================
# 3. FETCH ALL ACTIVE & EXPIRED CONTRACTS
# ==========================================
def fetch_all_contracts(trading_client, underlying, start_date):
    """Retrieves both expired and active option symbols since start_date."""
    all_symbols = []
    
    for status in [AssetStatus.INACTIVE, AssetStatus.ACTIVE]:
        page_token = None
        print(f"Fetching {status.value} contracts for {underlying}...")
        
        while True:
            req = GetOptionContractsRequest(
                underlying_symbols=[underlying],
                status=status,
                expiration_date_gte=start_date,
                limit=10000,
                page_token=page_token
            )
            res = execute_with_retry(trading_client.get_option_contracts, req)
            
            batch_symbols = [c.symbol for c in res.option_contracts]
            all_symbols.extend(batch_symbols)
            
            page_token = res.next_page_token
            if not page_token:
                break
                
    return sorted(list(set(all_symbols)))

# ==========================================
# 4. DOWNLOAD INTRADAY BARS IN BATCHES
# ==========================================
def main():
    trading_client = TradingClient(API_KEY, SECRET_KEY)
    option_client = OptionHistoricalDataClient(API_KEY, SECRET_KEY)

    end_date = datetime.now().date()
    start_date = end_date - timedelta(days=DAYS_BACK)

    # Step 1: Get list of all option contracts
    symbols = fetch_all_contracts(trading_client, SYMBOL, start_date)
    total_contracts = len(symbols)
    print(f"Found {total_contracts} total {SYMBOL} contracts over the past {DAYS_BACK} days.")

    start_dt = datetime.combine(start_date, datetime.min.time())
    end_dt = datetime.combine(end_date, datetime.max.time())

    # Step 2: Fetch historical bars in chunks and save incrementally
    total_batches = (total_contracts + BATCH_SIZE - 1) // BATCH_SIZE

    for batch_idx in range(total_batches):
        batch_file = os.path.join(OUTPUT_DIR, f"batch_{batch_idx:04d}.parquet")
        
        # Skip if already downloaded (allows seamless resuming if interrupted)
        if os.path.exists(batch_file):
            print(f"Batch {batch_idx + 1}/{total_batches} already exists. Skipping.")
            continue

        start_i = batch_idx * BATCH_SIZE
        batch_symbols = symbols[start_i : start_i + BATCH_SIZE]

        bar_req = OptionBarsRequest(
            symbol_or_symbols=batch_symbols,
            timeframe=TIMEFRAME,
            start=start_dt,
            end=end_dt,
        )

        bars = execute_with_retry(option_client.get_option_bars, bar_req)
        
        if not bars.df.empty:
            bars.df.to_parquet(batch_file)
            print(f"[{batch_idx + 1}/{total_batches}] Saved {len(bars.df)} rows -> {batch_file}")
        else:
            # Save an empty marker file so we don't re-query empty contracts on resume
            pd.DataFrame().to_parquet(batch_file)
            print(f"[{batch_idx + 1}/{total_batches}] No bars returned for this batch.")

    # Step 3: Optional - Combine all batch files into one master Parquet file
    print("Merging all batch files into master dataset...")
    all_files = [
        os.path.join(OUTPUT_DIR, f) 
        for f in sorted(os.listdir(OUTPUT_DIR)) 
        if f.endswith(".parquet")
    ]
    
    dfs = [pd.read_parquet(f) for f in all_files if os.path.getsize(f) > 0]
    if dfs:
        master_df = pd.concat(dfs)
        master_path = f"{SYMBOL.lower()}_options_1yr_intraday.parquet"
        master_df.to_parquet(master_path)
        print(f"Done! Master dataset saved to {master_path} ({len(master_df):,} total rows).")
    else:
        print("No data was downloaded.")

if __name__ == "__main__":
    main()
