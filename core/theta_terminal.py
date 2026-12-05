"""Start the Theta Terminal if it is not already running, and wait until it answers (logic from
data_research/start_theta_terminal.py). The API key is passed through the environment, never on the command line."""

import asyncio
import logging
import os
import re
import shutil
import subprocess
import time

import psutil

from settings import LOG_DIR, now_et, resolve_path

logger = logging.getLogger("theta_terminal")


class ThetaTerminal:
    def __init__(self, cfg, client):
        self.dir = resolve_path(cfg.str("theta", "terminal_dir"))
        self.jar = os.path.join(self.dir, "ThetaTerminalv3.jar")
        java_name = "java.exe" if os.name == "nt" else "java"
        self.portable_java = os.path.join(self.dir, "jre", "bin", java_name)
        self.start_enabled = cfg.bool("theta", "start_terminal")
        self.stop_on_exit = cfg.bool("theta", "stop_terminal_on_exit")
        self.ready_timeout = cfg.float("theta", "ready_timeout_s")
        self.client = client
        self.process = None
        self._log_handle = None

    def _java(self):
        if os.path.exists(self.portable_java):
            return self.portable_java
        return shutil.which("java")

    @staticmethod
    def _java_major(java_path):
        try:
            done = subprocess.run([java_path, "-version"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(r'version "(\d+)(?:\.(\d+))?', (done.stderr or "") + (done.stdout or ""))
        if not match:
            return None
        major = int(match.group(1))
        if major == 1 and match.group(2):
            major = int(match.group(2))
        return major

    @staticmethod
    def running_process():
        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmd = " ".join(proc.info.get("cmdline") or [])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if "ThetaTerminalv3.jar" in cmd:
                return proc
        return None

    async def _wait_ready(self, seconds):
        start = time.monotonic()
        while time.monotonic() - start < seconds:
            await asyncio.sleep(3)
            if await self.client.ready():
                logger.info("Theta Terminal ready after %.0f s", time.monotonic() - start)
                return True
        logger.error("Theta Terminal not ready after %.0f s", time.monotonic() - start)
        return False

    async def ensure_running(self):
        if await self.client.ready():
            logger.info("Theta Terminal already running and ready")
            return True
        existing = self.running_process()
        if existing is not None:
            logger.info("A Theta Terminal process is already running (pid %s) but not ready yet: waiting for it, "
                        "no second instance is started", existing.pid)
            return await self._wait_ready(self.ready_timeout)
        if not self.start_enabled:
            logger.error("Theta Terminal is not running and start_terminal is false")
            return False
        api_key = os.environ.get("THETADATA_API_KEY", "").strip()
        if not api_key:
            logger.error("THETADATA_API_KEY is missing from the .env file")
            return False
        java_path = self._java()
        if not java_path or not os.path.exists(self.jar):
            logger.error("Java 21 or the Terminal jar is missing in %s", self.dir)
            return False
        major = self._java_major(java_path)
        if major is None or major < 21:
            logger.error("Java %s at %s is too old; the Theta Terminal needs Java 21", major, java_path)
            return False
        env = dict(os.environ)
        env["THETADATA_API_KEY"] = api_key
        log_path = os.path.join(LOG_DIR, "theta_terminal_%s.log" % now_et().strftime("%Y%m%d_%H%M%S"))
        self._log_handle = open(log_path, "a", encoding="utf-8")
        logger.info("Starting Theta Terminal (%s, Java %s), output in %s", self.jar, major, log_path)
        self.process = subprocess.Popen([java_path, "-jar", self.jar], cwd=self.dir, env=env,
                                        stdout=self._log_handle, stderr=subprocess.STDOUT)
        start = time.monotonic()
        while time.monotonic() - start < self.ready_timeout:
            await asyncio.sleep(3)
            if self.process.poll() is not None:
                logger.error("Theta Terminal exited with code %s", self.process.returncode)
                return False
            if await self.client.ready():
                logger.info("Theta Terminal ready after %.0f s", time.monotonic() - start)
                return True
        logger.error("Theta Terminal not ready after %.0f s", time.monotonic() - start)
        return False

    def stop(self):
        if self.process is not None and self.stop_on_exit and self.process.poll() is None:
            logger.info("Stopping the Theta Terminal started by the bot")
            self.process.terminate()
