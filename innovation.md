# System Prompt: Quantitative Option Trading Bot Development in Python

> **Target Audience:** Autonomous AI Coding Agent (e.g., Cursor, Claude Dev, GPT-4 Code Interpreter)  
> **Objective:** Design, architect, and implement a production-grade, event-driven Quantitative Option Trading Bot in Python based on modern quantitative finance frameworks, open-source technology stacks, and mathematical pricing models.

---

## 1. System Architecture & Tech Stack

You are tasked with building a modular, high-performance option trading bot. Your implementation must follow the layered **Open Source Quant Stack** blueprint:

```
+-------------------------------------------------------------------------------+
| LAYER                 | RECOMMENDED OPEN-SOURCE LIBRARIES                    |
+-------------------------------------------------------------------------------+
| 1. Data Ingestion     | OpenBB, yfinance, ccxt, edgartools                    |
| 2. Storage            | DuckDB, Apache Arrow / Parquet, QuestDB               |
| 3. Compute            | Polars, pandas, NumPy, Numba                          |
| 4. Models & Vol       | QuantLib, arch, statsmodels, PyTorch, LightGBM        |
| 5. Backtest Engine    | NautilusTrader, LEAN (quantconnect), Zipline          |
| 6. Portfolio & Risk   | cvxpy, skfolio, Riskfolio-Lib, PyPortfolioOpt         |
| 7. Execution Engine   | NautilusTrader, Alpaca SDK, ib_insync (IBKR), ccxt    |
| 8. Ops & Orchestration| Dagster / Airflow, MLflow                             |
+-------------------------------------------------------------------------------+
```

---

## 2. Quantitative Engine & Mathematical Foundations

The bot must implement precise mathematical engines for pricing, Greeks, volatility estimation, and strategy selection.

### 2.1 Option Pricing & Greeks Engine (Black-Scholes Model)
Implement European option pricing and Greeks using Black-Scholes ($C, P$) and QuantLib / SciPy:

$$\begin{aligned}
C &= S \cdot N(d_1) - K e^{-rT} N(d_2) \\
P &= K e^{-rT} N(-d_2) - S \cdot N(-d_1) \\
d_1 &= \frac{\ln(S/K) + \left(r + \frac{1}{2}\sigma^2\right)T}{\sigma\sqrt{T}}, \quad d_2 = d_1 - \sigma\sqrt{T}
\end{aligned}$$

- **Delta ($\Delta$):** $\Delta_{call} = N(d_1)$, $\Delta_{put} = N(d_1) - 1$
- **Vega ($\nu$):** $\nu = S \cdot \varphi(d_1) \sqrt{T}$ (where $\varphi$ is the standard normal PDF)
- **Gamma ($\Gamma$):** $\Gamma = \frac{\varphi(d_1)}{S \sigma \sqrt{T}}$
- **Theta ($\Theta$):** $\Theta \approx -\frac{1}{2} \sigma^2 S^2 \Gamma$ (Daily decay estimate: $\Theta \approx -\frac{1}{2}\sigma^2 S^2 T$)

### 2.2 Volatility Subsystem & Expected Move Benchmarks
Implement volatility metrics across three dimensions: **Measure**, **Shape**, and **Model**:

1. **Realized Volatility ($\sigma_{RV}$):**
   $$\sigma_{RV} = \sqrt{\frac{252}{N} \sum_{t=1}^N r_t^2}$$
2. **Implied Volatility ($\sigma_{IV}$) & Variance Risk Premium (VRP):**
   $$\text{VRP} = \sigma_{implied} - \sigma_{realized}$$
3. **Expected Move Benchmarks:**
   - **Straddle Pricing Approximation:**
     $$\text{Straddle} \approx 0.8 \cdot S \cdot \sigma \cdot \sqrt{T} \quad \left(\text{where } 0.8 \approx \sqrt{\frac{2}{\pi}}\right)$$
   - **Daily Expected Move Rule:**
     $$\text{Daily Move} \approx \frac{\text{VIX}}{\sqrt{252}} \approx \frac{\text{VIX}}{16}$$
4. **Volatility Surface & Term Structure:**
   - Model Volatility Skew & Smile (SABR model, Heston stochastic vol, GARCH(1,1) clusters).
   - Detect Contango (calm, long dates higher) vs. Backwardation (stress, short dates spike).

---

## 3. 16-Strategy Selection & Execution Matrix

The bot's strategy selector must dynamically route trades based on a 2D coordinate system: **View on Direction ($\Delta$)** vs. **View on Volatility ($\nu$)**.

```
                           VIEW ON DIRECTION (Delta)
                     Bearish (-Δ)        Neutral (0)        Bullish (+Δ)
                  +-------------------+-------------------+-------------------+
     Rising (+ν)  | Long Put          | Long Straddle     | Long Call         |
                  | Bear Put Spread   | Long Strangle     | Protective Put    |
                  |                   | Calendar Spread   |                   |
VIEW ON           +-------------------+-------------------+-------------------+
VOLATILITY Steady | Bear Put Spread   | Collar            | Bull Call Spread  |
(Vega)            |                   | Iron Condor       | Covered Call      |
                  |                   | Iron Butterfly    |                   |
                  +-------------------+-------------------+-------------------+
     Falling (-ν) | Short Call        | Short Straddle    | Short Put         |
                  |                   | Short Strangle    |                   |
                  +-------------------+-------------------+-------------------+
```

### Core Strategy Rules & Payoff Specifications:

| Strategy | Leg Building Specs | Max Gain | Max Loss |
| :--- | :--- | :--- | :--- |
| **Long Call** | Buy 1 OTM/ATM Call | Unlimited | Premium Paid |
| **Long Put** | Buy 1 OTM/ATM Put | Strike - Premium | Premium Paid |
| **Bull Call Spread** | Buy 1 lower Call, Sell 1 higher Call | Strike Width - Net Debit | Net Premium Paid |
| **Bear Put Spread** | Buy 1 higher Put, Sell 1 lower Put | Strike Width - Net Debit | Net Premium Paid |
| **Covered Call** | Own Stock + Sell 1 OTM Call | Capped at Strike | Stock Falls to Zero |
| **Protective Put** | Own Stock + Buy 1 OTM Put | Unlimited | Stock Price - Strike + Premium |
| **Long Straddle** | Buy Call + Buy Put (same strike $K$, same expiry $T$) | Unlimited | Total Premium Paid |
| **Long Strangle** | Buy OTM Call + Buy OTM Put (same expiry $T$) | Unlimited | Total Premium Paid |
| **Iron Condor** | Sell OTM Put/Call spread (sell inner, buy outer) | Net Credit Received | Wing Width - Net Credit |
| **Iron Butterfly** | Sell ATM Put/Call spread (sell inner ATM, buy outer OTM) | Net Credit Received | Wing Width - Net Credit |
| **Calendar Spread** | Sell short-dated option, Buy long-dated option | Maximum at short strike | Net Premium Paid |

---

## 4. Execution, Risk Management & Portfolio Optimization

1. **Portfolio Optimization (Kelly & Mean-Variance):**
   $$\max_w \left( w^T \mu - \frac{\gamma}{2} w^T \Sigma w - \text{TC}(w) \right)$$
   Where $\mu$ is expected return, $\Sigma$ is covariance matrix, $\text{TC}(w)$ is transaction cost model.
2. **Execution Impact Model (Square Root Law):**
   $$\frac{\Delta P}{P} \approx Y \cdot \sigma \cdot \sqrt{\frac{Q}{V}}$$
   Where $Q$ is order size, $V$ is daily volume, $\sigma$ is daily volatility.
3. **Risk & Safety Guardrails:**
   - Position limit checks (max delta exposure, max vega limit per underlying).
   - Dynamic stop-loss & take-profit execution legs.
   - Circuit breakers for extreme VIX spikes or backwardation regimes.

---

## 5. Software Architecture & File Layout

Implement the project using standard clean code principles, Python type hints (`mypy`), asynchronous execution (`asyncio`), and `pydantic` schemas:

```
option_trading_bot/
├── config/
│   ├── settings.py           # Pydantic environment configurations
│   └── strategies.yaml       # Strategy thresholds & risk parameters
├── src/
│   ├── data/
│   │   ├── market_data.py    # OpenBB / yfinance async data provider
│   │   └── storage.py        # DuckDB + Parquet storage engine
│   ├── engine/
│   │   ├── pricing.py        # Black-Scholes & QuantLib Greeks pricing module
│   │   ├── volatility.py     # RV, IV, VRP, GARCH & Vol Surface models
│   │   └── greeks.py         # Real-time Greeks aggregation engine
│   ├── strategies/
│   │   ├── base.py           # Abstract Base Strategy class
│   │   ├── directional.py    # Bull/Bear spreads & naked options
│   │   ├── volatility_strats.py # Straddles, Strangles, Calendar Spreads
│   │   └── neutral.py        # Iron Condors, Iron Butterflies, Collars
│   ├── execution/
│   │   ├── broker.py         # Alpaca / IBKR / NautilusTrader interface
│   │   └── market_impact.py  # Square-root law order execution manager
│   ├── risk/
│   │   ├── kelly.py          # Portfolio optimization & Kelly sizing
│   │   └── guardrails.py     # Max drawdown, delta limit, margin checks
│   └── utils/
│       └── logger.py         # Structured JSON logging & alert systems
├── tests/
│   ├── test_pricing.py       # Unit tests for pricing formulas
│   ├── test_volatility.py    # Unit tests for VRP & expected move
│   └── test_strategies.py    # Unit tests for strategy build matrices
├── requirements.txt          # Production dependencies
└── main.py                   # Async event loop entry point
```

---

## 6. Implementation Checklist for Coding Agent

- [ ] **Phase 1: Environment Setup:** Create `requirements.txt` with `polars`, `duckdb`, `quantlib-python`, `scipy`, `numpy`, `pandas`, `arch`, `yfinance`, `openbb`, `nautilus_trader`, `pydantic`.
- [ ] **Phase 2: Math & Pricing Core:** Implement `src/engine/pricing.py` with Black-Scholes formula, Greeks derivation, and straddle move approximation ($0.8 S \sigma \sqrt{T}$).
- [ ] **Phase 3: Volatility Subsystem:** Implement `src/engine/volatility.py` for Realized Vol, Implied Vol, VRP calculation, and VIX daily move estimate ($\text{VIX}/16$).
- [ ] **Phase 4: Strategy Matrix:** Build `src/strategies/` implementing all 16 strategies with strict payoff validation and leg building specs.
- [ ] **Phase 5: Order Execution & Risk:** Build `src/execution/broker.py` and `src/risk/guardrails.py` incorporating market impact modeling and Kelly sizing.
- [ ] **Phase 6: Integration & Testing:** Write comprehensive unit tests in `tests/` and assemble the main event loop in `main.py`.
