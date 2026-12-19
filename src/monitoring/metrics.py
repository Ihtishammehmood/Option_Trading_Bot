from collections import Counter

class Metrics:
    """Process-local counters (persisted to SQLite kv by the runner each cycle)."""
    def __init__(self): self.c = Counter()
    def inc(self, k, n=1): self.c[k] += n
    def snapshot(self) -> dict: return dict(self.c)
