"""Contract menu (Phase 2, 2.7): one alert, several ways to take it.

Nine cells per alert - three expiry buckets (same-day, weekly, monthly) by three deltas (ITM 0.70, ATM 0.50,
OTM 0.30). For each cell the closest contract by delta inside that bucket is chosen, the liquidity gates are
run on it, and the cell is DROPPED if they fail. What survives is rendered with a risk tag, so the reader
picks the leverage instead of having it picked for them.

The gates are the same `HardGates.contract` the selector uses, so a cell that appears in the menu is a
contract the bot itself would have been willing to send. Nothing here changes which contract the bot tracks:
the alert's own entry, stop and targets still come from the selected contract, and the menu is informational.

Risk tags come from `[contract_menu] risk_tags` so the wording and the emoji stay in config, not in code.
"""

import logging

from options.chain import mid, spread_pct

logger = logging.getLogger("menu")

# bucket name -> (min_dte, max_dte). Weekly starts at 1 so a same-day contract cannot appear twice.
BUCKETS = (("zero_dte", 0, 0), ("weekly", 1, 7), ("monthly", 8, 45))
DELTAS = (("itm", 0.70), ("atm", 0.50), ("otm", 0.30))


class ContractMenu:
    def __init__(self, cfg, gates):
        self.gates = gates
        self.enabled = cfg.bool("contract_menu", "enabled")
        self.max_delta_gap = cfg.float("contract_menu", "max_delta_gap")
        self.buckets = [b for b in BUCKETS if b[0] in set(cfg.list("contract_menu", "buckets"))]
        self.deltas = [d for d in DELTAS if d[0] in set(cfg.list("contract_menu", "deltas"))]
        self.tags = {}
        for item in cfg.list("contract_menu", "risk_tags"):
            key, _, tag = item.partition(":")
            self.tags[key.strip()] = tag.strip()

    def tag_for(self, bucket, delta_name):
        """The risk tag of a cell: an exact bucket:delta rule first, then the bucket's default."""
        return self.tags.get("%s_%s" % (bucket, delta_name)) or self.tags.get(bucket) or ""

    def build(self, chain, direction, trade_type, ib_price, now=None):
        """[{bucket, delta_name, target, row, tag}] for the cells that pass the gates, in menu order.

        `chain` is the fetched chain (key -> row), as the selector receives it. A cell is skipped when the
        bucket holds no contract of this side, when the closest delta is further than `max_delta_gap` from
        the target, or when the contract gates reject it.
        """
        if not self.enabled or not chain:
            return []
        right = "C" if direction == "CALL" else "P"
        rows = [r for r in chain.values() if r.get("right") == right and r.get("delta") is not None]
        out = []
        for bucket, lo_dte, hi_dte in self.buckets:
            in_bucket = [r for r in rows if r.get("dte") is not None and lo_dte <= r["dte"] <= hi_dte]
            if not in_bucket:
                continue
            for delta_name, target in self.deltas:
                pick = min(in_bucket, key=lambda r: abs(abs(r["delta"]) - target))
                gap = abs(abs(pick["delta"]) - target)
                if gap > self.max_delta_gap:
                    continue
                # the band for the gates is this cell's own delta window, not the trade type's: the menu is
                # deliberately offering deltas the chosen trade type would not have considered
                band = (lo_dte, hi_dte, max(0.01, target - self.max_delta_gap), min(0.99, target + self.max_delta_gap))
                ok, soft, results = self.gates.contract(pick, direction, trade_type, band, ib_price)
                if not ok:
                    logger.debug("menu cell %s/%s dropped: %s", bucket, delta_name,
                                 "; ".join("%s %s" % (g.name, g.note) for g in results if not g.ok))
                    continue
                out.append({"bucket": bucket, "delta_name": delta_name, "target": target,
                            "row": dict(pick), "soft": soft, "delta_gap": gap,
                            "tag": self.tag_for(bucket, delta_name)})
        return out

    @staticmethod
    def cell_price(cell):
        """What a reader would pay: the ask, falling back to the mid."""
        row = cell["row"]
        return row.get("ask") or mid(row)

    def render(self, cells, labels, lang):
        """One text block, one line per cell, in the given language. Empty string when there is nothing.

        Kept deliberately plain: symbol-free of any claim about which cell is better. The tag is the only
        judgement, and it comes from config.
        """
        if not cells:
            return ""
        head = labels.get("menu_head", {}).get(lang, "")
        bucket_names = labels.get("menu_bucket", {})
        delta_names = labels.get("menu_delta", {})
        lines = [head] if head else []
        for c in cells:
            row = c["row"]
            price = self.cell_price(c)
            sp = spread_pct(row)
            bname = bucket_names.get(c["bucket"], {}).get(lang, c["bucket"])
            dname = delta_names.get(c["delta_name"], {}).get(lang, c["delta_name"])
            lines.append("%s %s %s | %s %.0f | $%s | %s %.0f%% | %s %.1f%%" % (
                c["tag"], bname, dname,
                labels.get("menu_strike", {}).get(lang, "strike"), row.get("strike") or 0,
                ("%.2f" % price) if price else "n/a",
                labels.get("menu_delta_short", {}).get(lang, "delta"), abs(row.get("delta") or 0) * 100,
                labels.get("menu_spread", {}).get(lang, "spread"), (sp or 0) * 100))
        return "\n".join(lines)
