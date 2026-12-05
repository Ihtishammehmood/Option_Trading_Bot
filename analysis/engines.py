"""Engines E1 to E4: consolidate correlated detections into one setup per direction (no double counting).

One breakout candle that breaks a trendline, a horizontal level and a 252-bar high is one breakout: the setup takes
the strongest detection and adds only a small bonus per extra independent engine, capped at 1.0 (the file caps the
technical setup axis at 15 points)."""

import logging
from dataclasses import dataclass, field

logger = logging.getLogger("engines")

ENGINE_PRIORITY = {"E2": 4, "E3": 3, "E4": 2, "E1": 1}
TF_RANK = {"1d": 3, "1h": 2, "15m": 1}


@dataclass
class Setup:
    symbol: str
    direction: str
    primary: object
    entries: list
    context: list
    engines: set
    score: float
    provisional: bool
    reversal: bool
    setup_tf: str
    level: float
    stop_ref: float
    conflict: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def engine(self):
        return self.primary.engine

    def names(self):
        return ", ".join(sorted({d.name for d in self.entries}))


class EngineConsolidator:
    def __init__(self, cfg):
        self.bonus = cfg.float("engines", "confluence_bonus")
        self.reversal_engines = set(cfg.list("direction", "reversal_engines"))

    def consolidate(self, symbol, detections):
        """Returns {'CALL': Setup or None, 'PUT': Setup or None}."""
        result = {"CALL": None, "PUT": None}
        for direction in ("CALL", "PUT"):
            entries = [d for d in detections if d.direction == direction and d.role == "entry"]
            context = [d for d in detections if d.direction in (direction, "NEUTRAL") and d.role != "entry"]
            if not entries:
                continue
            primary = max(entries, key=lambda d: (not d.provisional, d.strength, ENGINE_PRIORITY.get(d.engine, 0),
                                                  TF_RANK.get(d.tf, 0)))
            engines = {d.engine for d in entries}
            score = min(1.0, primary.strength + self.bonus * (len(engines) - 1))
            provisional = all(d.provisional for d in entries if d.engine == primary.engine and d.tf == primary.tf)
            reversal = primary.engine in self.reversal_engines
            stop_ref = primary.stop_ref if primary.stop_ref is not None else primary.level
            result[direction] = Setup(symbol=symbol, direction=direction, primary=primary, entries=entries,
                                      context=context, engines=engines, score=score, provisional=provisional,
                                      reversal=reversal, setup_tf=primary.tf, level=primary.level, stop_ref=stop_ref)
        if result["CALL"] and result["PUT"]:
            call, put = result["CALL"], result["PUT"]
            if call.score >= put.score:
                call.conflict = True
                result["PUT"] = None
            else:
                put.conflict = True
                result["CALL"] = None
        return result
