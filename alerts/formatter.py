"""Alert texts from the UTF-8 templates in config/templates (English first, then Arabic, as Bader asked).
All wording lives in the templates and labels.json so it can be edited without touching the code."""

import json
import logging
import os
from datetime import datetime

from settings import TEMPLATE_DIR

logger = logging.getLogger("formatter")


class _Safe(dict):
    def __missing__(self, key):
        return "n/a"


def fmt_price(value, decimals=2):
    if value is None:
        return "n/a"
    return ("%%.%df" % decimals) % value


def fmt_strike(value):
    if value is None:
        return "n/a"
    return ("%d" % value) if float(value).is_integer() else ("%g" % value)


def fmt_int(value):
    return "{:,.0f}".format(value or 0)


class Formatter:
    def __init__(self, cfg):
        self.bot_name = cfg.str("general", "bot_name")
        self.templates = {}
        for name in os.listdir(TEMPLATE_DIR):
            if name.endswith(".txt"):
                with open(os.path.join(TEMPLATE_DIR, name), "r", encoding="utf-8") as handle:
                    self.templates[name[:-4]] = handle.read().strip()
        with open(os.path.join(TEMPLATE_DIR, "labels.json"), "r", encoding="utf-8") as handle:
            self.labels = json.load(handle)
        logger.info("Templates loaded: %s", ", ".join(sorted(self.templates)))

    def render(self, name, values):
        return self.templates[name].format_map(_Safe(values))

    def contract_text(self, symbol, strike, right):
        return "%s %s%s" % (symbol, fmt_strike(strike), "C" if right == "C" else "P")

    def setup_names(self, setup):
        names_en = sorted({d.name for d in setup.entries})
        hourly_ar, m15_ar = self.labels["filter_ar_15m"]
        names_ar = set()
        for d in setup.entries:
            name = self.labels["filter_ar"].get(str(d.fid), d.name)
            if d.tf in ("1h", "15m"):
                # the level fallback's intraday breaks of the daily level filters (7, 16)
                name = self.labels["filter_ar_intraday"].get(str(d.fid), name)
            names_ar.add(name.replace(hourly_ar, m15_ar) if d.tf == "15m" else name)
        return " + ".join(names_en), " + ".join(sorted(names_ar))

    def engines(self, setup, with_flow):
        codes = sorted(setup.engines) + (["E5"] if with_flow else [])
        en = " + ".join(self.labels["engine"][c]["en"] for c in codes)
        ar = " + ".join(self.labels["engine"][c]["ar"] for c in codes)
        return en, ar

    def evidence(self, ctx, direction, flow, regime):
        ev = self.labels["evidence"]
        en, ar = [], []
        if ctx.rvol:
            en.append(ev["rvol"]["en"].format(x="%.1f" % ctx.rvol))
            ar.append(ev["rvol"]["ar"].format(x="%.1f" % ctx.rvol))
        if flow.side_share is not None:
            en.append(ev["ask_side"]["en"].format(x="%.0f" % (flow.side_share * 100)))
            ar.append(ev["ask_side"]["ar"].format(x="%.0f" % (flow.side_share * 100)))
        if flow.sweeps:
            en.append(ev["sweeps"]["en"].format(x=flow.sweeps))
            ar.append(ev["sweeps"]["ar"].format(x=flow.sweeps))
        if flow.voloi_contracts:
            en.append(ev["voloi"]["en"].format(x=flow.voloi_contracts))
            ar.append(ev["voloi"]["ar"].format(x=flow.voloi_contracts))
        if flow.vol_vs_avg:
            en.append(ev["vol_avg"]["en"].format(x="%.1f" % flow.vol_vs_avg))
            ar.append(ev["vol_avg"]["ar"].format(x="%.1f" % flow.vol_vs_avg))
        market = self.labels["market"].get(regime.label, {"en": regime.label, "ar": regime.label})
        en.append(ev["market"]["en"].format(x=market["en"]))
        ar.append(ev["market"]["ar"].format(x=market["ar"]))
        return ", ".join(en), self.labels["ar_join"].join(ar)

    def entry_values(self, sig, ctx, setup, contract, plan, score, flow, regime, iv_rank, trade_type, quote_time,
                     opt):
        direction = setup.direction
        right = self.labels["right"][direction]
        cross = self.labels["cross"][direction]
        expiry = datetime.strptime(contract["expiration"], "%Y%m%d").date()
        setup_en, setup_ar = self.setup_names(setup)
        eng_en, eng_ar = self.engines(setup, flow.side_share is not None)
        bias_vote = str(sig.get("bias", 0))
        bias = self.labels["bias"].get(bias_vote, self.labels["bias"]["0"])
        tt = self.labels["trade_type"][trade_type]
        spread = (contract["ask"] - contract["bid"]) / ((contract["ask"] + contract["bid"]) / 2.0) * 100.0
        why = self.labels["why"]
        why_values = {"tt": tt["en"], "dte": contract["dte"], "delta": "%.2f" % abs(contract["delta"]),
                      "spread": "%.1f" % spread}
        why_ar_values = dict(why_values, tt=tt["ar"])
        ev_en, ev_ar = self.evidence(ctx, direction, flow, regime)
        # the 0DTE risk warning (Bader, call 8) is merged into a shorter disclaimer when the contract expires today, so
        # the card and its text stay one Telegram message (1024-character caption) like the other contracts (Oct 19)
        notes = self.labels["notes"]
        zero_dte = contract.get("dte") == 0
        grade_label = self.labels["grade_label"].get(score.grade, self.labels["grade_label"]["other"])
        stop_label = self.labels["stop_tf"][sig["stop_tf"]]
        underlying = self.labels["underlying"].get(ctx.info.kind, self.labels["underlying"]["other"])
        decimals = 2
        return {
            "symbol": ctx.symbol, "right_en": right["en"], "right_ar": right["ar"], "emoji": right["emoji"],
            "date_iso": sig["date_iso"], "contract": self.contract_text(contract["root"], contract["strike"],
                                                                         contract["right"]),
            "strike": fmt_strike(contract["strike"]), "entry": fmt_price(contract["ask"]),
            "stop": fmt_price(plan["invalidation"], decimals), "target1": fmt_price(plan["target1"], decimals),
            "target2": fmt_price(plan["target2"], decimals), "trigger": fmt_price(plan["trigger"], decimals),
            "invalidation": fmt_price(plan["invalidation"], decimals), "expiry_iso": expiry.isoformat(),
            "expiry_ar": expiry.strftime("%d-%m-%Y"), "grade": score.grade, "score": "%.0f" % score.total,
            "trade_type_en": tt["en"], "trade_type_ar": tt["ar"], "engines_en": eng_en, "engines_ar": eng_ar,
            "setup_tf": setup.setup_tf, "setup_en": setup_en, "setup_ar": setup_ar, "bias_en": bias["en"],
            "bias_ar": bias["ar"], "delta": "%.2f" % contract["delta"],
            "iv_rank": ("%.0f" % iv_rank) if iv_rank is not None else "n/a", "spread": "%.1f" % spread,
            "oi": fmt_int(contract["open_interest"]), "volume": fmt_int(contract["volume"]),
            "trigger_tf": sig["trigger_tf"], "stop_tf_en": stop_label["en"], "stop_tf_ar": stop_label["ar"],
            "cross_en": cross["en"], "cross_ar": cross["ar"],
            "cross_back_en": cross["back_en"], "cross_back_ar": cross["back_ar"], "valid_min": "%.0f" % plan["valid_min"],
            "entry_max": fmt_price(plan["entry_max"]), "quote_time": quote_time,
            "why_en": why["en"].format(**why_values), "why_ar": why["ar"].format(**why_ar_values),
            "evidence_en": ev_en, "evidence_ar": ev_ar, "bot_name": self.bot_name,
            "disclaimer_en": notes["disclaimer_0dte_en"] if zero_dte else notes["disclaimer_en"],
            "disclaimer_ar": notes["disclaimer_0dte_ar"] if zero_dte else notes["disclaimer_ar"],
            "expiry_tag_en": notes["expiry_today_en"] if zero_dte else "",
            "expiry_tag_ar": notes["expiry_today_ar"] if zero_dte else "",
            # image 16 layout (call 9): contract prices for the stop and targets, the stock level as a text line
            "symbol_strike": "%s %s" % (ctx.symbol, fmt_strike(contract["strike"])),
            "underlying_en": underlying["en"], "underlying_ar": underlying["ar"],
            "expiry_short": "%s %d '%s" % (expiry.strftime("%b").upper(), expiry.day, expiry.strftime("%y")),
            "opt_stop": fmt_price(opt["opt_stop"]), "opt_target1": fmt_price(opt["opt_target1"]),
            "opt_target2": fmt_price(opt["opt_target2"]), "trend_emoji": right["trend"],
            "grade_emoji": grade_label["emoji"], "grade_label_en": grade_label["en"],
            "grade_label_ar": grade_label["ar"],
        }

    def missing_text(self, keys):
        miss = self.labels["missing"]
        en = ", ".join(miss[k]["en"] for k in keys if k in miss)
        ar = self.labels["ar_join"].join(miss[k]["ar"] for k in keys if k in miss)
        return en or "n/a", ar or "n/a"
