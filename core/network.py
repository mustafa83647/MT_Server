import os
import re
import time
import shutil
import threading
import subprocess
from core.config import DATA_DIR, PLAYIT_SECRET, PLAYIT_IP, ANSI_ESCAPE

VALID_STATUSES = frozenset(
    {
        "offline",
        "starting",
        "online",
        "missing_binary",
        "disabled",
    }
)

TUNNEL_ADDR_REGEX = re.compile(
    r"\b([a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.(?:joinmc\.link|ply\.gg)(?::\d{2,5})?)\b",
    re.IGNORECASE,
)

IGNORED_TUNNEL_HOSTS = frozenset(
    {
        "api.ply.gg",
        "ping.ply.gg",
        "control.ply.gg",
    }
)


class PlayitDaemon:
    """
    Hardened Playit.gg tunnel manager with binary preflight check,
    stdout tunnel address auto-detection, clean shutdown, and
    exponential backoff auto-restart (5s -> 60s).
    """

    def __init__(self, logger):
        self.logger = logger
        self.process: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._status: str = "offline"
        self.detected_ip: str = ""

    @property
    def status(self) -> str:
        with self._lock:
            if self._status == "online" and (
                self.process is None or self.process.poll() is not None
            ):
                return "starting" if not self._stop_event.is_set() else "offline"
            return self._status if self._status in VALID_STATUSES else "offline"

    @status.setter
    def status(self, value: str) -> None:
        with self._lock:
            self._status = value if value in VALID_STATUSES else "offline"

    @staticmethod
    def is_binary_available() -> bool:
        return shutil.which("playit") is not None

    @property
    def ip(self) -> str:
        configured_ip = (
            os.environ.get("PLAYIT_IP", "").strip() or PLAYIT_IP.strip()
        )
        if configured_ip:
            return configured_ip
        with self._lock:
            if self.detected_ip:
                return self.detected_ip
            current_status = self._status

        if current_status == "disabled":
            return "PLAYIT_SECRET not set"
        if current_status == "missing_binary":
            return "playit binary missing"
        if current_status == "starting":
            return "Connecting..."
        if current_status == "online":
            return "Tunnel Online (check Playit dashboard)"
        return "Offline"

    def start_async(self) -> None:
        with self._lock:
            if self.thread is not None and self.thread.is_alive():
                return
            self._stop_event.clear()
            self.thread = threading.Thread(
                target=self._run_loop,
                name="PlayitDaemon",
                daemon=True,
            )
            self.thread.start()

    def stop(self) -> None:
        """Cleanly signal daemon loop to exit and terminate active playit subprocess."""
        self._stop_event.set()
        with self._lock:
            proc = self.process
            self.process = None

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except OSError:
                    pass
            except OSError:
                pass

        with self._lock:
            if self._status not in ("disabled", "missing_binary"):
                self._status = "offline"

    def _mark_online_if_alive(self, target_proc: subprocess.Popen) -> None:
        """Promote status from 'starting' to 'online' once process runs stably."""
        if self._stop_event.wait(3.0):
            return
        with self._lock:
            if (
                self.process is target_proc
                and target_proc.poll() is None
                and self._status == "starting"
            ):
                self._status = "online"

    def _extract_tunnel_address(self, clean_line: str) -> None:
        """Extract .joinmc.link / .ply.gg address from playit stdout when PLAYIT_IP is unset."""
        for match in TUNNEL_ADDR_REGEX.finditer(clean_line):
            candidate = match.group(1).strip().lower()
            host_only = candidate.split(":", 1)[0]
            if host_only in IGNORED_TUNNEL_HOSTS:
                continue
            with self._lock:
                changed = self.detected_ip != match.group(1).strip()
                self.detected_ip = match.group(1).strip()
                self._status = "online"
            if changed:
                self.logger.log(
                    "Playit",
                    f"Detected tunnel address: {self.detected_ip}",
                )
            return

    def _clean_stale_playit_cache(self) -> None:
        old_config_path = os.path.join(DATA_DIR, ".config", "playit")
        if os.path.exists(old_config_path):
            try:
                shutil.rmtree(old_config_path)
            except OSError:
                pass

    def _run_loop(self) -> None:
        secret = (
            os.environ.get("PLAYIT_SECRET", "").strip() or PLAYIT_SECRET.strip()
        )
        if not secret:
            self.status = "disabled"
            self.logger.log(
                "Playit",
                "Playit tunnel disabled: PLAYIT_SECRET is not configured.",
            )
            return

        playit_bin = shutil.which("playit")
        if not playit_bin:
            self.status = "missing_binary"
            self.logger.log(
                "Playit",
                "Playit binary not found in PATH ('missing_binary'). Tunnel service will remain idle.",
            )
            return

        self._clean_stale_playit_cache()

        env = os.environ.copy()
        env["HOME"] = DATA_DIR
        env["TERM"] = "dumb"
        env["NO_COLOR"] = "1"

        backoff = 5
        max_backoff = 60

        while not self._stop_event.is_set():
            playit_bin = shutil.which("playit")
            if not playit_bin:
                self.status = "missing_binary"
                self.logger.log(
                    "Playit",
                    "Playit binary is no longer available in PATH; stopping tunnel loop.",
                )
                return

            self.status = "starting"
            self.logger.log("Playit", "Connecting to Playit.gg tunnel network...")
            started_at = time.monotonic()

            try:
                proc = subprocess.Popen(
                    [playit_bin, "--secret", secret],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )
                with self._lock:
                    self.process = proc

                threading.Thread(
                    target=self._mark_online_if_alive,
                    args=(proc,),
                    daemon=True,
                ).start()

                if proc.stdout is not None:
                    for raw_line in proc.stdout:
                        if self._stop_event.is_set():
                            break
                        clean_line = ANSI_ESCAPE.sub("", raw_line).strip()
                        if not clean_line:
                            continue

                        self._extract_tunnel_address(clean_line)
                        lower_line = clean_line.lower()

                        if any(
                            err_kw in lower_line
                            for err_kw in ("error", "invalid", "fail", "denied")
                        ):
                            self.logger.log("Playit", f"Error: {clean_line}")
                        elif any(
                            ok_kw in lower_line
                            for ok_kw in (
                                "tunnel",
                                "registered",
                                "connected",
                                "address",
                                "claim",
                            )
                        ):
                            self.status = "online"
                            self.logger.log("Playit", clean_line)

                exit_code = proc.wait()
            except Exception as exc:
                exit_code = -1
                if not self._stop_event.is_set():
                    self.logger.log("Playit", f"Tunnel process error: {exc}")
            finally:
                with self._lock:
                    self.process = None

            if self._stop_event.is_set():
                self.status = "offline"
                break

            self.status = "offline"
            uptime = time.monotonic() - started_at
            if uptime >= 60.0:
                backoff = 5

            self.logger.log(
                "Playit",
                f"Playit tunnel exited (code {exit_code}). Restarting in {backoff}s...",
            )
            if self._stop_event.wait(backoff):
                break
            backoff = min(max_backoff, backoff * 2)

        self.status = "offline"