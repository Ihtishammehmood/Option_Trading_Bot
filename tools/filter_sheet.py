"""Write the filter definition sheet: every filter rule with the numbers currently in bot.cfg, for Bader's approval.
Output: reports/filter_definition_sheet.csv and reports/filter_definition_sheet.md

Run from the bot folder:  python tools/filter_sheet.py
"""

import csv
import logging
import os
import sys

BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from analysis.filters import FILTER_META  # noqa: E402
from options.flow import FLOW_META  # noqa: E402
from settings import REPORTS_DIR, Config, setup_logging  # noqa: E402

logger = logging.getLogger("filter_sheet")


def main():
    setup_logging("filter_sheet")
    cfg = Config()
    rows = []
    for fid in sorted(FILTER_META):
        name, engine, role, lean, rule = FILTER_META[fid]
        section = "filter.%02d" % fid
        params = {k: v for k, v in cfg.section(section).items() if k not in ("enabled", "tf")}
        rows.append({"filter": fid, "name": name, "engine": engine, "role": role, "direction": lean,
                     "timeframe": cfg.str(section, "tf"), "enabled": cfg.str(section, "enabled"),
                     "rule": rule.format(**params), "parameters": "; ".join("%s=%s" % kv for kv in params.items())})
    flow = cfg.section("flow")
    for fid in sorted(FLOW_META):
        name, engine, role, lean, rule = FLOW_META[fid]
        rows.append({"filter": fid, "name": name, "engine": engine, "role": role, "direction": lean,
                     "timeframe": "intraday", "enabled": "true", "rule": rule.format(**flow),
                     "parameters": "[flow] section"})
    rows.sort(key=lambda r: r["filter"])
    csv_path = os.path.join(REPORTS_DIR, "filter_definition_sheet.csv")
    with open(csv_path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    md_path = os.path.join(REPORTS_DIR, "filter_definition_sheet.md")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write("# Filter definition sheet\n\n")
        handle.write("Every number is a starting value from config/bot.cfg and can be changed there. Levels use "
                     "completed bars only; a daily condition met only by today's live price is provisional.\n\n")
        handle.write("| # | Filter | Engine | Role | TF | Rule |\n|---|---|---|---|---|---|\n")
        for r in rows:
            handle.write("| %s | %s | %s | %s | %s | %s |\n" % (r["filter"], r["name"], r["engine"], r["role"],
                                                                r["timeframe"], r["rule"]))
    logger.info("Filter definition sheet written: %s and %s (%d filters)", csv_path, md_path, len(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
