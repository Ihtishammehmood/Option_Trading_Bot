"""Health: resource monitor (RAM and CPU of the bot, the Theta Terminal java process and TWS or IB Gateway, used to
size the server) and the kill switch (stops alerts on stale data, provider failure, broad spread expansion, IBKR
data errors, or the manual KILL file in the data folder)."""

import logging
import os
import statistics
import time

import psutil

from settings import KILL_FILE

logger = logging.getLogger("health")


class ResourceMonitor:
    def __init__(self, cfg):
        self.java_marker = cfg.str("health", "java_marker").lower()
        self.tws_markers = [m.lower() for m in cfg.list("health", "tws_markers")]
        self.me = psutil.Process()
        self.me.cpu_percent(None)
        self._procs = {}
        self.peaks = {"bot": 0.0, "java": 0.0, "tws": 0.0, "total": 0.0}
        self.cpu_peaks = {"bot": 0.0, "java": 0.0, "tws": 0.0}
        self.samples = 0

    def _find(self, kind):
        """All processes of a kind (the Theta Terminal runs as a launcher plus a child java process)."""
        procs = [p for p in self._procs.get(kind, []) if p.is_running()]
        if procs and self.samples % 10:
            return procs
        found = []
        for candidate in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (candidate.info.get("name") or "").lower()
                cmd = " ".join(candidate.info.get("cmdline") or []).lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if ((kind == "java" and self.java_marker in cmd) or
                    (kind == "tws" and any(m in name or m in cmd for m in self.tws_markers))):
                matches = [candidate]
                if kind == "java":
                    try:
                        matches += [c for c in candidate.children(recursive=True) if "java" in c.name().lower()]
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                for match in matches:
                    if any(p.pid == match.pid for p in found):
                        continue
                    known = next((p for p in procs if p.pid == match.pid), None)
                    if known is None:
                        match.cpu_percent(None)
                        known = match
                    found.append(known)
        self._procs[kind] = found
        return found

    @staticmethod
    def _usage(procs):
        if not procs:
            return None, None
        rss = 0.0
        cpu = 0.0
        for proc in procs:
            try:
                rss += proc.memory_info().rss / 1048576.0
                cpu += proc.cpu_percent(None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return rss, cpu

    def sample(self):
        bot = self._usage([self.me])
        java = self._usage(self._find("java"))
        tws = self._usage(self._find("tws"))
        self.samples += 1
        total = 0.0
        for kind, (rss, cpu) in (("bot", bot), ("java", java), ("tws", tws)):
            if rss is not None:
                self.peaks[kind] = max(self.peaks[kind], rss)
                total += rss
            if cpu is not None:
                self.cpu_peaks[kind] = max(self.cpu_peaks[kind], cpu)
        self.peaks["total"] = max(self.peaks["total"], total)
        return {"bot": bot, "java": java, "tws": tws, "total_rss_mb": total,
                "system_ram_used_pct": psutil.virtual_memory().percent, "cpu_count": psutil.cpu_count()}

    def summary(self):
        return ("Resource peaks over %d samples: RSS bot %.0f MB, Theta Terminal %.0f MB, TWS/Gateway %.0f MB, "
                "total %.0f MB; CPU peaks bot %.0f%%, Terminal %.0f%%, TWS %.0f%% (one core = 100%%)"
                % (self.samples, self.peaks["bot"], self.peaks["java"], self.peaks["tws"], self.peaks["total"],
                   self.cpu_peaks["bot"], self.cpu_peaks["java"], self.cpu_peaks["tws"]))


class KillSwitch:
    def __init__(self, cfg):
        self.max_stale_fraction = cfg.float("kill_switch", "max_stale_fraction")
        self.stale_cycles = cfg.int("kill_switch", "stale_cycles")
        self.provider_fail_cycles = cfg.int("kill_switch", "provider_fail_cycles")
        self.spread_mult = cfg.float("kill_switch", "spread_expansion_mult")
        self.spread_breadth = cfg.float("kill_switch", "spread_breadth")
        self.spread_history = cfg.int("kill_switch", "spread_min_history")
        self.spread_symbols = cfg.int("kill_switch", "min_spread_samples")
        self.reset_cycles = cfg.int("kill_switch", "reset_healthy_cycles")
        self.active = False
        self.reasons = []
        self._stale_streak = 0
        self._healthy_streak = 0
        self._spreads = {}

    def spread_state(self, spreads):
        """(symbols above spread_mult times their own median spread, symbols compared) for one cycle's spreads by
        symbol, measured before the cycle joins the history."""
        wide = known = 0
        for symbol, value in spreads.items():
            history = self._spreads.get(symbol, [])
            if len(history) >= self.spread_history:
                known += 1
                base = statistics.median(history)
                if base > 0 and value > base * self.spread_mult:
                    wide += 1
        return wide, known

    def record_spreads(self, spreads):
        for symbol, value in spreads.items():
            history = self._spreads.setdefault(symbol, [])
            history.append(value)
            del history[:-400]

    def evaluate(self, stale, total, theta_fail_streak, ib_connected, ib_kill_reasons, spread_state=None):
        reasons = []
        if os.path.exists(KILL_FILE):
            reasons.append("manual KILL file present")
        if not ib_connected:
            reasons.append("IBKR disconnected")
        for code, text in ib_kill_reasons.items():
            reasons.append("IBKR %s: %s" % (code, text))
        fraction = (stale / float(total)) if total else 0.0
        self._stale_streak = self._stale_streak + 1 if fraction > self.max_stale_fraction else 0
        if self._stale_streak >= self.stale_cycles:
            reasons.append("stale data on %d of %d symbols" % (stale, total))
        if theta_fail_streak >= self.provider_fail_cycles:
            reasons.append("ThetaData failing (%d in a row)" % theta_fail_streak)
        if spread_state is not None:
            wide, known = spread_state
            if known >= self.spread_symbols and wide >= self.spread_breadth * known:
                reasons.append("broad spread expansion (%d of %d symbols above %.1fx their usual spread)" % (
                    wide, known, self.spread_mult))
        if reasons:
            if not self.active or reasons != self.reasons:
                logger.error("KILL SWITCH ON: %s", "; ".join(reasons))
            self.active = True
            self.reasons = reasons
            self._healthy_streak = 0
        elif self.active:
            self._healthy_streak += 1
            if self._healthy_streak >= self.reset_cycles:
                logger.warning("Kill switch reset after %d healthy cycles", self._healthy_streak)
                self.active = False
                self.reasons = []
        return self.active, list(self.reasons)
