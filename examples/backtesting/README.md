# Synthetic options-replay example

These JSONL files contain fabricated values to demonstrate the replay input format. They are not historical
market data, do not represent real option contracts or trading results, and must not be used for strategy
evaluation or the WSO v2.7 acceptance gate.

- `candidates.example.jsonl`: one candidate per expiry bucket with baseline/v2.7 eligibility flags.
- `option_quotes.example.jsonl`: two timestamped quote observations per candidate, including the underlying close.

Run the sample from the repository root:

```python
from backtesting import ReplayConfig, load_replay_dataset, replay_candidates

candidates, quotes = load_replay_dataset(
    "examples/backtesting/candidates.example.jsonl",
    "examples/backtesting/option_quotes.example.jsonl",
)
result = replay_candidates(
    candidates,
    quotes,
    ReplayConfig(
        premium_stop_pct={"ITM": 0.30, "ATM": 0.40, "OTM": 0.50},
        round_trip_commission_per_contract=1.30,
        contract_multiplier=100,
    ),
)
print(result.acceptance_passed)  # False: this is only a format/demo fixture.
```
