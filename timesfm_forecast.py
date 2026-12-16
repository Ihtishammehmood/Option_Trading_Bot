
"""
Real-world Time Series Forecasting with Google TimesFM 2.5

Features:
- Downloads AAPL historical prices using Yahoo Finance
- Supports custom CSV datasets
- Uses pretrained TimesFM 2.5
- CPU inference
- Chronological holdout evaluation
- MAE, RMSE and sMAPE
- Forecast quantile intervals
- Saves forecasts and evaluation results
- Generates visualization
"""

import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import torch
import timesfm
import yfinance as yf

from sklearn.metrics import mean_absolute_error, mean_squared_error


# ============================================================
# 1. CONFIGURATION
# ============================================================

OUTPUT_DIR = Path("timesfm_results")
OUTPUT_DIR.mkdir(exist_ok=True)

# CPU configuration
torch.set_num_threads(4)

MODEL_CONTEXT = 1024
CPU_BATCH_SIZE = 1

MODEL_ID = "google/timesfm-2.5-200m-pytorch"


# ============================================================
# 2. LOAD REAL-WORLD DATA
# ============================================================

def load_data(args):

    if args.csv:

        print(f"Loading CSV: {args.csv}")

        df = pd.read_csv(args.csv)

        if args.date_col not in df.columns:
            raise ValueError(
                f"Date column '{args.date_col}' not found."
            )

        if args.target_col not in df.columns:
            raise ValueError(
                f"Target column '{args.target_col}' not found."
            )

        df[args.date_col] = pd.to_datetime(
            df[args.date_col], errors="coerce"
        )

        df[args.target_col] = pd.to_numeric(
            df[args.target_col], errors="coerce"
        )

        df = df.dropna(subset=[args.date_col])
        df = df.sort_values(args.date_col)

        df = df.groupby(
            args.date_col, as_index=False
        )[args.target_col].last()

        series = pd.Series(
            df[args.target_col].values.astype(np.float32),
            index=pd.DatetimeIndex(df[args.date_col]),
            name=args.target_col
        )

    else:

        print(f"Downloading {args.ticker} historical data...")

        df = yf.Ticker(args.ticker).history(
            period=args.period,
            auto_adjust=True
        )

        if df.empty:
            raise ValueError("No historical data was downloaded.")

        series = df["Close"].copy()

        # Normalize Yahoo Finance timestamps
        series.index = (
            pd.to_datetime(series.index)
            .tz_localize(None)
            .normalize()
        )

        series.name = "Close"

    # Clean the target series
    series = pd.to_numeric(series, errors="coerce")

    series = series.replace(
        [np.inf, -np.inf], np.nan
    )

    # Interpolate missing observations where possible
    series = series.interpolate(
        method="time",
        limit_area="inside"
    )

    series = series.dropna().sort_index()

    if len(series) < 100:
        raise ValueError(
            "At least 100 valid observations are recommended."
        )

    if not np.isfinite(series.values).all():
        raise ValueError("Series contains invalid numeric values.")

    print("\nDataset information")
    print("-------------------")
    print("Observations:", len(series))
    print("Start date:", series.index.min())
    print("End date:", series.index.max())
    print("Latest value:", series.iloc[-1])

    return series


# ============================================================
# 3. LOAD PRETRAINED TIMESFM MODEL
# ============================================================

def load_model(horizon):

    print("\nLoading TimesFM 2.5 model...")

    model = timesfm.TimesFM_2p5_200M_torch.from_pretrained(
        MODEL_ID
    )

    model.compile(
        timesfm.ForecastConfig(
            max_context=MODEL_CONTEXT,
            max_horizon=horizon,
            normalize_inputs=True,
            per_core_batch_size=CPU_BATCH_SIZE,
            use_continuous_quantile_head=False,
            force_flip_invariance=True,
            infer_is_positive=True,
            fix_quantile_crossing=True
        )
    )

    print("TimesFM model loaded successfully.")

    return model


# ============================================================
# 4. FORECAST HELPER
# ============================================================

def generate_forecast(model, historical_values, horizon):

    context = np.asarray(
        historical_values,
        dtype=np.float32
    )

    # TimesFM receives a list of univariate time series.
    point_forecast, quantile_forecast = model.forecast(
        inputs=[context],
        horizon=horizon
    )

    predictions = point_forecast[0]

    # Quantile structure:
    # Index 0 = mean
    # Index 1 = 10th percentile
    # Index 5 = 50th percentile
    # Index 9 = 90th percentile

    quantiles = quantile_forecast[0]

    lower_bound = quantiles[:, 1]
    upper_bound = quantiles[:, 9]

    return predictions, lower_bound, upper_bound


# ============================================================
# 5. MODEL EVALUATION
# ============================================================

def evaluate_model(model, series, test_horizon):

    print("\nRunning chronological holdout evaluation...")

    values = series.values.astype(np.float32)

    # Reserve the latest observations for testing.
    train_values = values[:-test_horizon]
    test_values = values[-test_horizon:]

    # Train on historical observations only.
    predictions, lower, upper = generate_forecast(
        model,
        train_values,
        test_horizon
    )

    # Evaluation metrics
    mae = mean_absolute_error(
        test_values, predictions
    )

    rmse = math.sqrt(
        mean_squared_error(test_values, predictions)
    )

    smape = np.mean(
        200 * np.abs(test_values - predictions) /
        (
            np.abs(test_values) +
            np.abs(predictions) + 1e-8
        )
    )

    print("\nEvaluation Results")
    print("==================")
    print(f"MAE:   {mae:.4f}")
    print(f"RMSE:  {rmse:.4f}")
    print(f"sMAPE: {smape:.2f}%")

    results = pd.DataFrame({
        "Date": series.index[-test_horizon:],
        "Actual": test_values,
        "Predicted": predictions,
        "Lower_10": lower,
        "Upper_90": upper
    })

    results["Error"] = (
        results["Actual"] - results["Predicted"]
    )

    results.to_csv(
        OUTPUT_DIR / "backtest_results.csv",
        index=False
    )

    return results


# ============================================================
# 6. FORECAST FUTURE VALUES
# ============================================================

def forecast_future(model, series, horizon, frequency):

    print("\nGenerating future forecast...")

    predictions, lower, upper = generate_forecast(
        model,
        series.values,
        horizon
    )

    # Generate future timestamps.
    # B = business days, D = calendar days, h = hourly.
    future_dates = pd.date_range(
        start=series.index[-1],
        periods=horizon + 1,
        freq=frequency
    )[1:]

    forecast_df = pd.DataFrame({

        "Date": future_dates,

        "Forecast": predictions,

        "Lower_10": lower,

        "Upper_90": upper

    })

    forecast_df.to_csv(
        OUTPUT_DIR / "future_forecast.csv",
        index=False
    )

    print("\nFuture Forecast")
    print("===============")

    print(forecast_df.to_string(index=False))

    return forecast_df


# ============================================================
# 7. VISUALIZATION
# ============================================================

def plot_forecast(series, forecast_df, backtest_df):

    plt.figure(figsize=(14, 7))

    # Historical observations
    history = series.tail(180)

    plt.plot(
        history.index,
        history.values,
        label="Historical",
        linewidth=1.8
    )

    # Backtest predictions
    plt.plot(
        backtest_df["Date"],
        backtest_df["Predicted"],
        label="Holdout Prediction",
        linestyle="--"
    )

    # Actual holdout observations
    plt.plot(
        backtest_df["Date"],
        backtest_df["Actual"],
        label="Holdout Actual",
        alpha=0.7
    )

    # Future forecast
    plt.plot(
        forecast_df["Date"],
        forecast_df["Forecast"],
        label="Future Forecast",
        linestyle="--",
        linewidth=2
    )

    # Prediction interval
    plt.fill_between(
        forecast_df["Date"],
        forecast_df["Lower_10"],
        forecast_df["Upper_90"],
        alpha=0.2,
        label="10th–90th Percentile"
    )

    plt.title("TimesFM Time Series Forecast")

    plt.xlabel("Date")
    plt.ylabel("Value")

    plt.legend()
    plt.grid(alpha=0.3)
    plt.tight_layout()

    plt.savefig(
        OUTPUT_DIR / "forecast_chart.png",
        dpi=150
    )

    plt.show()


# ============================================================
# 8. MAIN PIPELINE
# ============================================================

def main(args):

    # Step 1: Load dataset
    series = load_data(args)

    test_horizon = min(
        args.test_horizon,
        args.horizon
    )

    if len(series) <= test_horizon + 30:
        raise ValueError(
            "Not enough observations for the selected holdout."
        )

    # Step 2: Load model
    model = load_model(args.horizon)

    # Step 3: Evaluate on unseen historical observations
    backtest_results = evaluate_model(
        model,
        series,
        test_horizon
    )

    # Step 4: Forecast using the complete historical dataset
    forecast_results = forecast_future(
        model,
        series,
        args.horizon,
        args.freq
    )

    # Step 5: Visualize results
    plot_forecast(
        series,
        forecast_results,
        backtest_results
    )

    print("\nPipeline completed successfully.")

    print("Output directory:", OUTPUT_DIR.resolve())


# ============================================================
# 9. COMMAND-LINE ARGUMENTS
# ============================================================

if __name__ == "__main__":

    parser = argparse.ArgumentParser(
        description="TimesFM real-world forecasting"
    )

    parser.add_argument(
        "--ticker",
        default="AAPL",
        help="Yahoo Finance ticker"
    )

    parser.add_argument(
        "--period",
        default="10y",
        help="Yahoo Finance historical period"
    )

    parser.add_argument(
        "--csv",
        default=None,
        help="Optional input CSV file"
    )

    parser.add_argument(
        "--date-col",
        default="Date",
        help="CSV timestamp column"
    )

    parser.add_argument(
        "--target-col",
        default="Close",
        help="CSV target variable"
    )

    parser.add_argument(
        "--horizon",
        type=int,
        default=20,
        help="Number of future observations"
    )

    parser.add_argument(
        "--test-horizon",
        type=int,
        default=20,
        help="Number of historical observations for evaluation"
    )

    parser.add_argument(
        "--freq",
        default="B",
        help="Future timestamp frequency: B, D, h, 15min, etc."
    )

    args = parser.parse_args()

    if args.horizon <= 0 or args.test_horizon <= 0:
        parser.error("Forecast horizons must be positive.")

    if args.horizon > 1000:
        parser.error("This example limits forecasts to 1000 steps.")

    main(args)


# timesfm_forecast.py --ticker AAPL --period 10y --horizon 20