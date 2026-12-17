import os
import time
import shutil
import tempfile
import threading
import subprocess
import psutil
import requests
from core import config
from core.config import (
    DATA_DIR,
    APP_DIR,
    MODS_DIR,
    ANSI_ESCAPE,
    PLAYER_JOIN_REGEX,
    PLAYER_LEAVE_REGEX,
    WATCHDOG_CHECK_INTERVAL,
    AUTO_BACKUP_INTERVAL_HOURS,
    FABRIC_MC_VERSION,
    FABRIC_LOADER_VERSION,
    FABRIC_INSTALLER_VERSION,
)

DEFAULT_JSON_FILES = (
    "ops.json",
    "banned-players.json",
    "banned-ips.json",
    "whitelist.json",
    "usercache.json",
)


class MinecraftDaemon:
    """
    Hardened Minecraft Fabric Server daemon with scoped Java process management,
    atomic verified installer downloads, command-injection sanitization,
    thread-safe player tracking, and live backup coordination hooks.
    """

    def __init__(self, logger, backup_mgr, storage_mgr):
        self.logger = logger
        self.backup_mgr = backup_mgr
        self.storage_mgr = storage_mgr

        self.process: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None

        self.lock = threading.RLock()
        self.players_lock = threading.Lock()
        self.online_players: set[str] = set()

        # Prevent watchdog from crash-looping before the server is ever launched
        # or after an intentional stop / missing Java binary.
        self.intentional_stop: bool = True
        self.is_starting: bool = False
        self.last_start_time: float = 0.0
        self._save_disabled_for_backup: bool = False

    @staticmethod
    def is_java_available() -> bool:
        return shutil.which("java") is not None

    def get_online_players(self) -> list[str]:
        with self.players_lock:
            return sorted(self.online_players)

    def get_max_players(self) -> int:
        """Read max-players from server.properties with safe fallback to 20."""
        candidates = (
            os.path.join(DATA_DIR, "server.properties"),
            os.path.join(APP_DIR, "server.properties"),
        )
        for prop_path in candidates:
            if not os.path.isfile(prop_path):
                continue
            try:
                with open(prop_path, "r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        line = raw_line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, val = line.split("=", 1)
                        if key.strip() == "max-players":
                            parsed = int(val.strip())
                            if 1 <= parsed <= 10000:
                                return parsed
            except (OSError, ValueError):
                continue
        return 20

    def _terminate_scoped_java_processes(self) -> int:
        """
        Terminate only orphaned Java processes scoped to APP_DIR or fabric-server-launch.jar.
        Never performs blind system-wide pkill on unrelated Java services.
        """
        killed = 0
        real_app_dir = os.path.realpath(APP_DIR)
        abs_app_dir = os.path.abspath(APP_DIR)
        current_pid = os.getpid()

        for proc in psutil.process_iter(["pid", "name", "cmdline", "cwd"]):
            try:
                info = proc.info
                pid = info.get("pid")
                if not pid or pid == current_pid:
                    continue

                name = (info.get("name") or "").lower()
                cmdline = info.get("cmdline") or []
                cmd_joined = " ".join(str(part) for part in cmdline)

                is_java = "java" in name or any(
                    os.path.basename(str(arg)).lower().startswith("java")
                    for arg in cmdline[:2]
                )
                if not is_java:
                    continue

                cwd = info.get("cwd") or ""
                real_cwd = os.path.realpath(cwd) if cwd else ""

                scoped_match = False
                if real_cwd and (
                    real_cwd == real_app_dir
                    or real_cwd.startswith(real_app_dir + os.sep)
                ):
                    scoped_match = True
                elif "fabric-server-launch.jar" in cmd_joined or "fabric-installer.jar" in cmd_joined:
                    if (
                        not real_cwd
                        or abs_app_dir in cmd_joined
                        or real_app_dir in cmd_joined
                        or real_cwd == real_app_dir
                    ):
                        scoped_match = True
                elif abs_app_dir in cmd_joined or real_app_dir in cmd_joined:
                    scoped_match = True

                if not scoped_match:
                    continue

                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except psutil.TimeoutExpired:
                    proc.kill()
                killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue

        return killed

    def _ensure_default_data_files(self) -> None:
        """Initialize essential persistent config files in DATA_DIR prior to RAM hydration."""
        for folder in ("world", "mods", "config", "backups", "logs", "crash-reports"):
            os.makedirs(os.path.join(DATA_DIR, folder), exist_ok=True)
        os.makedirs(APP_DIR, exist_ok=True)

        props_path = os.path.join(DATA_DIR, "server.properties")
        if not os.path.isfile(props_path):
            default_lines = [
                "online-mode=false\n",
                "motd=A Minecraft Server\n",
                "max-players=20\n",
                "view-distance=7\n",
                "simulation-distance=5\n",
                "sync-chunk-writes=false\n",
                "enforce-secure-profile=false\n",
                "spawn-protection=0\n",
            ]
            self._atomic_write_text(props_path, "".join(default_lines))

        for json_name in DEFAULT_JSON_FILES:
            json_path = os.path.join(DATA_DIR, json_name)
            if not os.path.isfile(json_path):
                self._atomic_write_text(json_path, "[]\n")

        eula_path = os.path.join(APP_DIR, "eula.txt")
        self._atomic_write_text(eula_path, "eula=true\n")

    @staticmethod
    def _atomic_write_text(target_path: str, content: str) -> None:
        parent = os.path.dirname(target_path)
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(target_path)}.",
            suffix=".tmp",
            dir=parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, target_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _download_fabric_installer(self, dest_path: str) -> None:
        """Download Fabric installer via requests with timeout, status check, PK header check, and atomic write."""
        installer_ver = FABRIC_INSTALLER_VERSION
        url = (
            f"https://maven.fabricmc.net/net/fabricmc/fabric-installer/"
            f"{installer_ver}/fabric-installer-{installer_ver}.jar"
        )
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".fabric-installer.",
            suffix=".jar.tmp",
            dir=os.path.dirname(dest_path),
        )
        try:
            with requests.get(url, stream=True, timeout=30) as resp:
                resp.raise_for_status()
                first_chunk_checked = False
                header_buf = bytearray()
                with os.fdopen(fd, "wb") as out_fh:
                    for chunk in resp.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        if not first_chunk_checked:
                            header_buf.extend(chunk[:4])
                            if len(header_buf) >= 4:
                                if not bytes(header_buf[:2]) == b"PK":
                                    raise ValueError(
                                        "Downloaded Fabric installer failed PK zip magic verification"
                                    )
                                first_chunk_checked = True
                        out_fh.write(chunk)
                    out_fh.flush()
                    try:
                        os.fsync(out_fh.fileno())
                    except OSError:
                        pass

                if not first_chunk_checked and bytes(header_buf[:2]) != b"PK":
                    raise ValueError("Downloaded Fabric installer is empty or invalid")

            os.replace(tmp_path, dest_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _ensure_fabric_installed(self, java_bin: str) -> None:
        fabric_jar = os.path.join(APP_DIR, "fabric-server-launch.jar")
        if os.path.isfile(fabric_jar):
            return

        self.logger.log(
            "System",
            f"Downloading & installing Fabric Server (MC {FABRIC_MC_VERSION}, Loader {FABRIC_LOADER_VERSION})...",
        )
        installer_path = os.path.join(APP_DIR, "fabric-installer.jar")
        try:
            self._download_fabric_installer(installer_path)
            install_cmd = [
                java_bin,
                "-jar",
                installer_path,
                "server",
                "-mcversion",
                FABRIC_MC_VERSION,
                "-loader",
                FABRIC_LOADER_VERSION,
                "-downloadMinecraft",
            ]
            result = subprocess.run(
                install_cmd,
                cwd=APP_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False,
            )
            if result.returncode != 0 or not os.path.isfile(fabric_jar):
                tail = (result.stdout or "").strip()[-400:]
                raise RuntimeError(
                    f"Fabric installer exited with code {result.returncode}. {tail}"
                )
        finally:
            try:
                if os.path.exists(installer_path):
                    os.remove(installer_path)
            except OSError:
                pass

    def setup_environment(self, java_bin: str) -> None:
        self.logger.log("System", "Preparing hardened Minecraft runtime environment...")
        self._ensure_default_data_files()
        self.storage_mgr.hydrate_to_ram()
        self._atomic_write_text(os.path.join(APP_DIR, "eula.txt"), "eula=true\n")
        self._ensure_fabric_installed(java_bin)
        self.storage_mgr.wake_up_world()
        self.logger.log("System", "Runtime environment ready.")

    def start_async(self) -> bool:
        with self.lock:
            if self.is_running():
                return False

            java_bin = shutil.which("java")
            if not java_bin:
                self.intentional_stop = True
                self.is_starting = False
                self.logger.log(
                    "System",
                    "Cannot start Minecraft: 'java' binary was not found in PATH.",
                )
                return False

            self.is_starting = True
            self.intentional_stop = False

        self.thread = threading.Thread(
            target=self._run,
            name="MinecraftDaemon",
            daemon=True,
        )
        self.thread.start()
        return True

    def _run(self) -> None:
        try:
            java_bin = shutil.which("java")
            if not java_bin:
                self.intentional_stop = True
                self.logger.log(
                    "System",
                    "Cannot launch Minecraft: 'java' binary is missing from PATH.",
                )
                return

            killed = self._terminate_scoped_java_processes()
            if killed > 0:
                self.logger.log(
                    "System",
                    f"Cleaned up {killed} stale scoped Minecraft Java process(es).",
                )

            self.setup_environment(java_bin)

            with self.players_lock:
                self.online_players.clear()

            jvm_mem_args = config.get_jvm_memory_args()
            config_dir = os.path.join(APP_DIR, "config")
            os.makedirs(MODS_DIR, exist_ok=True)
            os.makedirs(config_dir, exist_ok=True)

            java_args = [
                java_bin,
                *jvm_mem_args,
                f"-Dfabric.modsDir={MODS_DIR}",
                f"-Dfabric.configDir={config_dir}",
                "-XX:+UseG1GC",
                "-XX:+ParallelRefProcEnabled",
                "-XX:MaxGCPauseMillis=200",
                "-XX:+UnlockExperimentalVMOptions",
                "-XX:+DisableExplicitGC",
                "-XX:+AlwaysPreTouch",
                "-XX:G1NewSizePercent=30",
                "-XX:G1MaxNewSizePercent=40",
                "-XX:G1HeapRegionSize=8M",
                "-XX:G1ReservePercent=20",
                "-XX:G1HeapWastePercent=5",
                "-XX:G1MixedGCCountTarget=4",
                "-XX:InitiatingHeapOccupancyPercent=15",
                "-XX:G1MixedGCLiveThresholdPercent=90",
                "-XX:G1RSetUpdatingPauseTimePercent=5",
                "-XX:SurvivorRatio=32",
                "-XX:+PerfDisableSharedMem",
                "-XX:MaxTenuringThreshold=1",
                "-jar",
                "fabric-server-launch.jar",
                "nogui",
            ]

            self.logger.log(
                "Minecraft",
                f"Launching Fabric Server ({' '.join(jvm_mem_args)})...",
            )

            proc = subprocess.Popen(
                java_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=APP_DIR,
            )
            with self.lock:
                self.process = proc
                self.last_start_time = time.monotonic()
                self.is_starting = False

            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    clean_line = ANSI_ESCAPE.sub("", raw_line).strip()
                    if not clean_line:
                        continue

                    self.logger.log("Minecraft", clean_line)

                    join_match = PLAYER_JOIN_REGEX.search(clean_line)
                    if join_match:
                        player_name = join_match.group(1)
                        with self.players_lock:
                            self.online_players.add(player_name)

                    leave_match = PLAYER_LEAVE_REGEX.search(clean_line)
                    if leave_match:
                        player_name = leave_match.group(1)
                        with self.players_lock:
                            self.online_players.discard(player_name)

            exit_code = proc.wait()
            if not self.intentional_stop:
                self.logger.log(
                    "Minecraft",
                    f"Server stopped unexpectedly (exit code {exit_code})!",
                )
            else:
                self.logger.log("Minecraft", "Server stopped cleanly.")
        except Exception as exc:
            self.logger.log("Minecraft", f"Failed to run Minecraft server: {exc}")
        finally:
            with self.lock:
                self.is_starting = False
                self.process = None
            with self.players_lock:
                self.online_players.clear()
            self.storage_mgr.dehydrate_to_disk()

    def _write_stdin(self, sanitized_cmd: str) -> bool:
        with self.lock:
            proc = self.process
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        proc.stdin.write(sanitized_cmd + "\n")
        proc.stdin.flush()
        return True

    def send_command(self, cmd: str, log_echo: bool = True) -> bool:
        """Sanitize CR/LF/NUL characters and dispatch a single command line to server stdin."""
        if not isinstance(cmd, str):
            return False

        sanitized = cmd.replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        if not sanitized:
            return False

        if not self.is_process_alive():
            if log_echo:
                self.logger.log("System", "Cannot send command: server is offline.")
            return False

        try:
            if self._write_stdin(sanitized):
                if log_echo:
                    self.logger.log("You", f"> {sanitized}")
                return True
        except OSError as exc:
            self.logger.log("System", f"Failed to send command to server: {exc}")
        return False

    def prepare_live_backup(self) -> bool:
        """Flush world chunks and suspend level saving during live world zip snapshot."""
        if not self.is_process_alive():
            self._save_disabled_for_backup = False
            return False
        try:
            self.send_command("save-off", log_echo=False)
            self._save_disabled_for_backup = True
            self.send_command("save-all flush", log_echo=False)
            time.sleep(1.5)
            return True
        except Exception:
            return False

    def finish_live_backup(self) -> None:
        """Re-enable level auto-saving after a live backup completes or errors."""
        if self._save_disabled_for_backup or self.is_process_alive():
            try:
                self.send_command("save-on", log_echo=False)
            except Exception:
                pass
        self._save_disabled_for_backup = False

    def stop(self) -> None:
        with self.lock:
            self.intentional_stop = True
            alive = self.is_process_alive()

        if alive:
            self.logger.log("System", "Saving world and stopping server gracefully...")
            self.send_command("stop", log_echo=False)

    def kill(self) -> None:
        with self.lock:
            self.intentional_stop = True
            proc = self.process

        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except (subprocess.TimeoutExpired, OSError):
                pass

        self._terminate_scoped_java_processes()
        with self.players_lock:
            self.online_players.clear()
        self.logger.log("System", "Force-killed scoped Minecraft Java process.")

    def restart_async(self) -> None:
        def _restart_worker():
            if self.is_running():
                self.stop()
                deadline = time.monotonic() + 25.0
                while self.is_running() and time.monotonic() < deadline:
                    time.sleep(0.5)
                if self.is_running():
                    self.kill()
                    time.sleep(1.0)
            self.start_async()

        threading.Thread(
            target=_restart_worker,
            name="MinecraftRestart",
            daemon=True,
        ).start()

    def is_process_alive(self) -> bool:
        with self.lock:
            return self.process is not None and self.process.poll() is None

    def is_running(self) -> bool:
        with self.lock:
            return self.is_starting or (
                self.process is not None and self.process.poll() is None
            )


class WatchdogDaemon:
    """
    Resilient supervisor performing 60s guarded RAM->Disk diff-syncs,
    scheduled world backups, and exponential crash-backoff restarts
    (5s -> 10s -> 20s -> 40s -> max 60s).
    """

    BACKOFF_STEPS = (5, 10, 20, 40, 60)

    def __init__(self, mc_server: MinecraftDaemon, backup_mgr, storage_mgr, logger):
        self.mc_server = mc_server
        self.backup_mgr = backup_mgr
        self.storage_mgr = storage_mgr
        self.logger = logger

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._crash_streak: int = 0
        self._last_sync_ts: float = time.monotonic()
        self._last_backup_ts: float = time.monotonic()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="WatchdogDaemon",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def _run(self) -> None:
        check_interval = max(2, int(WATCHDOG_CHECK_INTERVAL))
        backup_interval_sec = max(3600, int(AUTO_BACKUP_INTERVAL_HOURS) * 3600)

        while not self._stop_event.wait(check_interval):
            now = time.monotonic()

            # 1. Guarded 60-second config diff-sync from RAM to persistent disk
            if (now - self._last_sync_ts) >= 60.0:
                self.storage_mgr.dehydrate_to_disk()
                self._last_sync_ts = time.monotonic()

            # 2. Reset crash backoff streak once server stays healthy for >= 60 seconds
            if (
                self.mc_server.is_process_alive()
                and self.mc_server.last_start_time > 0
                and (now - self.mc_server.last_start_time) >= 60.0
            ):
                self._crash_streak = 0

            # 3. Crash recovery with exponential backoff (5s, 10s, 20s, 40s, max 60s)
            if (
                not self.mc_server.is_running()
                and not self.mc_server.intentional_stop
                and self.mc_server.is_java_available()
            ):
                delay = self.BACKOFF_STEPS[
                    min(self._crash_streak, len(self.BACKOFF_STEPS) - 1)
                ]
                self.logger.log(
                    "Watchdog",
                    f"Unexpected server crash detected! Auto-restarting in {delay}s (attempt #{self._crash_streak + 1})...",
                )
                if self._stop_event.wait(delay):
                    break

                if (
                    not self.mc_server.is_running()
                    and not self.mc_server.intentional_stop
                ):
                    self._crash_streak += 1
                    self.mc_server.start_async()

            # 4. Scheduled automatic world backup
            now = time.monotonic()
            if (now - self._last_backup_ts) >= backup_interval_sec:
                self._last_backup_ts = now
                if os.path.isdir(os.path.join(DATA_DIR, "world")):
                    self.logger.log(
                        "Watchdog",
                        "Triggering scheduled automatic world backup...",
                    )
                    self.backup_mgr.create_backup_async()