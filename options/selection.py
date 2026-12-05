"""Contract selection using configured DTE/delta gates, then liquidity and spread ranking."""

import logging

from analysis.routing import bucket_for_dte
from core.market_calendar import CLOCK
from options.chain import mid, spread_pct
from options.tiers import TierRules

logger = logging.getLogger("selection")

TYPE_NAMES = ("short_momentum", "swing", "position", "zero_dte", "speculative")


class Selector:
    def __init__(self, cfg, gates):
        self.gates = gates
        self.bands = {}
        for name in TYPE_NAMES:
            values = cfg.float_list("trade_types", name)
            if len(values) != 4:
                raise ValueError("[trade_types] %s needs min_dte, max_dte, min_delta, max_delta" % name)
            self.bands[name] = (int(values[0]), int(values[1]), values[2], values[3])
        self.enabled = [n for n in cfg.list("trade_types", "enabled") if n in self.bands]
        self.zero_roots = set(cfg.list("trade_types", "zero_dte_roots"))
        hh, mm = cfg.str("trade_types", "zero_dte_no_new_after").split(":")
        self.zero_last_new = (int(hh), int(mm))
        self.prefer = {tf: [n for n in cfg.list("trade_types", "prefer_%s" % tf)]
                       for tf in ("1d", "1h", "15m")}
        self.rank_top = cfg.int("selection", "rank_top_liquidity")
        self.keep = cfg.int("selection", "keep_best")
        self.tier_rules = TierRules.from_config(cfg)
        self.strict_symbols = set(cfg.list("v27_contracts", "strict_liquidity_symbols"))
        self.strict_min_oi = cfg.float("v27_contracts", "strict_min_open_interest")
        self.strict_min_volume = cfg.float("v27_contracts", "strict_min_volume")
        self.strict_spread_cap = cfg.float("v27_contracts", "strict_spread_cap")
        self.strict_otm_allowed = cfg.bool("v27_contracts", "strict_otm_allowed")
        logger.info("Trade types enabled: %s", ", ".join(self.enabled))

    def max_dte(self):
        return max(self.bands[n][1] for n in self.enabled)

    def order_for(self, setup_tf, root):
        order = [n for n in self.prefer.get(setup_tf, self.prefer["1h"]) if n in self.enabled]
        for name in self.enabled:
            if name not in order:
                order.append(name)
        # 0DTE in the normal order like any other expiry (Bader, call Oct 18), on the zero_dte_roots ("*" = every
        # root), and no new same-day contract from zero_dte_no_new_after (his v2.6.1 p.11): the next band takes over
        if "zero_dte" in order and not self.zero_dte_allowed(root):
            order.remove("zero_dte")
        return order

    def zero_dte_allowed(self, root, now=None):
        if "*" not in self.zero_roots and root not in self.zero_roots:
            return False
        now = now or CLOCK.now()
        return (now.hour, now.minute) <= self.zero_last_new

    def strict_contract_rejection(self, root, row):
        if root not in getattr(self, "strict_symbols", set()):
            return None
        tier = self.tier_rules.classify(row.get("delta"))
        if tier == "OTM" and not getattr(self, "strict_otm_allowed", False):
            return "strict_symbol_otm_disallowed"
        if (row.get("open_interest") or 0) < getattr(self, "strict_min_oi", 500):
            return "strict_symbol_open_interest"
        if (row.get("volume") or 0) < getattr(self, "strict_min_volume", 100):
            return "strict_symbol_volume"
        spread = spread_pct(row)
        if spread is None or spread > getattr(self, "strict_spread_cap", 0.08):
            return "strict_symbol_spread"
        return None

    def select(self, chain, direction, setup_tf, root, ib_price, only=None, keep_if=None, skip=(),
               v27_eligible_only=False, only_bucket=None):
        """Returns (trade_type, best contracts, funnel, rejections). only: try just this trade type. keep_if:
        (trade_type, row) -> bool, an extra condition for a contract that passed the gates (the event window).
        skip: trade types left out of the order."""
        right = "C" if direction == "CALL" else "P"
        rows = [r for r in chain.values() if r["right"] == right]
        funnel = {"chain": len(chain), "side": len(rows)}
        rejections = {}
        for trade_type in ([only] if only else [t for t in self.order_for(setup_tf, root) if t not in skip]):
            band = self.bands[trade_type]
            in_band = []
            for row in rows:
                delta = row.get("delta")
                if not band[0] <= row["dte"] <= band[1] or delta is None:
                    continue
                tier = None
                if v27_eligible_only:
                    tier = self.tier_rules.classify(delta)
                    if tier is None or bucket_for_dte(row["dte"]) is None:
                        continue
                    if only_bucket is not None and bucket_for_dte(row["dte"]) != only_bucket:
                        continue
                elif not band[2] <= abs(delta) <= band[3]:
                    continue
                in_band.append(row)
            funnel["%s_band" % trade_type] = len(in_band)
            passed = []
            for row in in_band:
                strict_reason = self.strict_contract_rejection(root, row) if v27_eligible_only else None
                if strict_reason:
                    rejections[strict_reason] = rejections.get(strict_reason, 0) + 1
                    continue
                gate_band = band
                if v27_eligible_only:
                    gate_band = (band[0], band[1], self.tier_rules.min_abs_delta, 1.0)
                ok, soft, results = self.gates.contract(row, direction, trade_type, gate_band, ib_price)
                filter_result = keep_if(trade_type, row) if ok and keep_if is not None else True
                if isinstance(filter_result, tuple):
                    keep, reason = filter_result
                else:
                    keep, reason = bool(filter_result), "external_filter"
                if ok and not keep:
                    rejections[reason] = rejections.get(reason, 0) + 1
                    continue
                if ok:
                    row = dict(row)
                    row["soft"] = soft
                    row["gate_notes"] = [(g.name, g.note) for g in results]
                    if v27_eligible_only:
                        row["tier"] = self.tier_rules.classify(row["delta"])
                    passed.append(row)
                else:
                    for g in results:
                        if not g.ok:
                            rejections[g.name] = rejections.get(g.name, 0) + 1
            funnel["%s_gated" % trade_type] = len(passed)
            if not passed:
                continue
            best = self._rank(passed)
            return trade_type, best, funnel, rejections
        return None, [], funnel, rejections

    def _rank(self, rows):
        """Rank eligible tiers equally by liquidity and then executable spread."""
        by_liquidity = sorted(rows, key=lambda r: -((r.get("open_interest") or 0) + (r.get("volume") or 0)))
        top = by_liquidity[:self.rank_top]
        top.sort(key=lambda r: (spread_pct(r) if spread_pct(r) is not None else 9.9,
                                -((r.get("open_interest") or 0) + (r.get("volume") or 0))))
        return top[:self.keep]

def describe(row):
    return "%s %s %.2f%s dte %d delta %.2f bid %.2f ask %.2f spread %.1f%% OI %d vol %d" % (
        row["root"], row["expiration"], row["strike"], row["right"], row["dte"], row.get("delta") or 0,
        row.get("bid") or 0, row.get("ask") or 0, (spread_pct(row) or 0) * 100, row.get("open_interest") or 0,
        row.get("volume") or 0)
