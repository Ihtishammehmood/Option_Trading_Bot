"""Risk cards: one block per strategy - win rate, mean, worst, risk grade, status.

The numbers are NOT computed here. They are read from a JSON file that Session B produces, so this module is
a renderer and nothing else: if the file is missing, stale or malformed, it renders nothing and says why in
the log rather than inventing a card.

Expected shape (anything extra is ignored):

    {
      "_meta": {"built": "2026-11-08T12:00:00Z", "source": "..."},
      "strategies": [
        {"id": 17, "name": "Hourly trendline break", "trades": 84, "win_rate": 0.31,
         "mean_pct": -4.2, "worst_pct": -61.0, "grade": "C", "status": "live"}
      ]
    }

The file lives INSIDE `bot/`, at `bot/config/risk_cards.json`. That is the whole point: the server deploys
`bot/` and nothing else, so a path into `review/` - which is where Session B's research file sits - can never
resolve there. `review/phase2/export_risk_cards.py` copies the cards across, keeping only the strategies
marked `live` or `forward_test`, and the copy is committed like any other config.

A relative path is therefore resolved against `bot/`, not the repository root.

`max_age_hours` makes a stale file visible: a risk card from three weeks ago is worse than no card, because
it reads as current.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone

logger = logging.getLogger("risk_cards")

GRADE_ORDER = ("A", "B", "C", "D", "F")


class RiskCards:
    def __init__(self, cfg, base_dir=None):
        self.enabled = cfg.bool("risk_cards", "enabled")
        self.max_age_h = cfg.float("risk_cards", "max_age_hours")
        rel = cfg.str("risk_cards", "path")
        # resolved against bot/, because that is all the server has - this file is bot/alerts/risk_cards.py,
        # so two dirnames reach bot/ (three would reach the repository root, which does not exist on the box)
        base = base_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.path = rel if os.path.isabs(rel) else os.path.join(base, rel)

    # ------------------------------------------------------------------------------------------ loading
    def load(self):
        """(strategies, meta, problem). `problem` is None when the file is usable."""
        if not self.enabled:
            return [], {}, "risk cards are switched off"
        if not os.path.exists(self.path):
            return [], {}, ("no file at %s - run review/phase2/export_risk_cards.py and commit the result"
                            % self.path)
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return [], {}, "unreadable: %s" % exc
        if not isinstance(data, dict):
            return [], {}, "the file is not a JSON object"
        rows = data.get("strategies")
        if not isinstance(rows, list):
            return [], {}, "no `strategies` list"
        meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
        age = self.age_hours(meta)
        if age is not None and self.max_age_h and age > self.max_age_h:
            return [], meta, ("stale: built %.1f h ago, limit %.1f h - a risk card that reads as current and "
                              "is not is worse than none" % (age, self.max_age_h))
        clean = [r for r in rows if isinstance(r, dict) and r.get("id") is not None]
        if not clean:
            return [], meta, "the `strategies` list has no usable rows"
        return clean, meta, None

    @staticmethod
    def age_hours(meta):
        stamp = (meta or {}).get("built")
        if not stamp:
            return None
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                when = datetime.strptime(stamp, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            return max(0.0, (time.time() - when.timestamp()) / 3600.0)
        return None

    # ---------------------------------------------------------------------------------------- rendering
    @staticmethod
    def _pct(value, nd=1):
        try:
            return "%.*f%%" % (nd, float(value))
        except (TypeError, ValueError):
            return "n/a"

    def card(self, row, labels=None, lang="en"):
        """One strategy's block, as plain lines."""
        lab = (labels or {}).get("risk_card", {})

        def word(key, default):
            return lab.get(key, {}).get(lang, default) if isinstance(lab.get(key), dict) else default

        win = row.get("win_rate")
        try:
            win_s = "%.0f%%" % (float(win) * 100.0) if win is not None and float(win) <= 1.0 else self._pct(win, 0)
        except (TypeError, ValueError):
            win_s = "n/a"
        grade = str(row.get("grade") or "?").upper()
        name = row.get("name") or ("strategy %s" % row.get("id"))
        return "\n".join([
            "%s %s  [%s %s]" % (word("prefix", "\u2022"), name, word("grade", "grade"), grade),
            "   %s %s | %s %s | %s %s | %s %s" % (
                word("trades", "trades"), row.get("trades", "n/a"),
                word("win", "win rate"), win_s,
                word("mean", "mean"), self._pct(row.get("mean_pct")),
                word("worst", "worst"), self._pct(row.get("worst_pct"))),
            "   %s %s" % (word("status", "status"), row.get("status") or "n/a"),
        ])

    def render(self, labels=None, lang="en"):
        """The whole block, or an empty string with the reason logged."""
        rows, meta, problem = self.load()
        if problem:
            logger.info("Risk cards not rendered - %s", problem)
            return ""
        rows = sorted(rows, key=lambda r: (GRADE_ORDER.index(str(r.get("grade", "?")).upper())
                                           if str(r.get("grade", "?")).upper() in GRADE_ORDER else len(GRADE_ORDER),
                                           str(r.get("name") or r.get("id"))))
        lab = (labels or {}).get("risk_card", {})
        head = lab.get("head", {}).get(lang) if isinstance(lab.get("head"), dict) else None
        out = [head] if head else []
        out.extend(self.card(r, labels, lang) for r in rows)
        built = (meta or {}).get("built")
        if built:
            asof = lab.get("asof", {}).get(lang) if isinstance(lab.get("asof"), dict) else None
            out.append("%s %s" % (asof or "as of", built))
        return "\n".join(out)
