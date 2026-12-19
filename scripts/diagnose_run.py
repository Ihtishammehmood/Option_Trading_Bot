"""Explain a backtest run: why there were (few) trades. Usage: python scripts/diagnose_run.py [run_folder]"""
import glob, os, sys
import pandas as pd

run = sys.argv[1] if len(sys.argv) > 1 else sorted(glob.glob("outputs/backtests/run_*"))[-1]
print("RUN:", run)
for n in ["data_quality", "signals", "rejected_signals", "orders", "risk_events"]:
    df = pd.read_csv(os.path.join(run, n + ".csv"))
    print(f"\n=== {n}: {len(df)} rows")
    if n == "data_quality" and len(df): print(df.to_string(max_colwidth=90))
    if n == "rejected_signals" and len(df):
        print(df.groupby("rejection_stage")["rejection_reason"].apply(lambda s: s.str.slice(0, 70).value_counts().head(8)))
    if n == "signals" and len(df): print(df.signal_status.value_counts())
    if n == "risk_events" and len(df): print(df.detail.str.slice(0, 80).value_counts().head(5))
eq = pd.read_csv(os.path.join(run, "equity_curve.csv"))
print("\nequity rows:", len(eq), eq.timestamp.iloc[0] if len(eq) else "", "->", eq.timestamp.iloc[-1] if len(eq) else "")
