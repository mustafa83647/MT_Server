"""
Hardened & Ultra-Light Minecraft Panel v15
Main WSGI / Waitress application router, security middleware, metrics sampler,
atomic backup engine, and authenticated Dynmap proxy.
"""
import os
import re
import time
import shutil
import atexit
import zipfile
import tempfile
import threading
from datetime import datetime
from urllib.parse import urlparse, urljoin, unquote

import psutil
import requests
from requests.adapters import HTTPAdapter
from flask import (
    Flask,
    Response,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

from core.config import (
    APP_DIR,
    BACKUPS_DIR,
    CRASH_DIR,
    DATA_DIR,
    FABRIC_MC_VERSION,
    FLASK_SECRET,
    MODS_DIR,
    PORT,
    SERVER_PROPERTIES_SCHEMA,
    USING_DEFAULT_PASS,
    WORLD_DIR,
    get_container_memory_bytes,
    get_container_memory_used_bytes,
)
from core.logger import LoggerManager
from core.minecraft import MinecraftDaemon, WatchdogDaemon
from core.network import PlayitDaemon
from core.security import (
    SecurityManager,
    get_client_ip,
    get_csrf_token,
    is_protected_path,
    sanitize_path,
    validate_download_url,
    verify_csrf_token,
    verify_password,
)
from core.storage import EnterpriseStorageManager

# ==============================================================================
# CONSTANTS
# ==============================================================================
MAX_MOD_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB streaming cap for mods
MAX_TEXT_EDIT_BYTES = 512 * 1024          # 512 KB inline editor cap
MAX_BACKUP_ARCHIVES = 3

EXCLUDED_FILE_BROWSER_ROOTS = frozenset({"world", "backups", "crash-reports"})
EDITABLE_TEXT_EXTENSIONS = frozenset(
    {
        ".json",
        ".properties",
        ".txt",
        ".log",
        ".yml",
        ".yaml",
        ".toml",
        ".cfg",
        ".conf",
        ".ini",
        ".mcmeta",
        ".csv",
        ".md",
        ".list",
    }
)
DYNMAP_ROOT_PREFIXES = (
    "/up/",
    "/tiles/",
    "/js/",
    "/css/",
    "/images/",
    "/standalone/",
)
MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})
VALID_PROP_KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")
SAFE_MOD_NAME_RE = re.compile(r"[^A-Za-z0-9._+-]")


# ==============================================================================
# ADAPTIVE SESSION INTERFACE (HF SPACES HTTPS IFRAME + LOCAL HTTP QA)
# ==============================================================================
class AdaptiveCookieSessionInterface(SecureCookieSessionInterface):
    """
    Sets SameSite='None' and Secure=True when accessed over HTTPS (including
    behind Hugging Face Spaces reverse proxy via X-Forwarded-Proto: https),
    and SameSite='Lax' and Secure=False over plain local HTTP.
    """

    @staticmethod
    def _is_https_request() -> bool:
        if not has_request_context():
            return False
        if request.is_secure:
            return True
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "")
        if forwarded_proto:
            first_hop = forwarded_proto.split(",", 1)[0].strip().lower()
            if first_hop == "https":
                return True
        return False

    def get_cookie_httponly(self, app) -> bool:
        return True

    def get_cookie_secure(self, app) -> bool:
        return self._is_https_request()

    def get_cookie_samesite(self, app) -> str:
        return "None" if self._is_https_request() else "Lax"


# ==============================================================================
# NON-BLOCKING BACKGROUND METRICS SAMPLER
# ==============================================================================
class MetricsSampler:
    """Samples CPU and container cgroup RAM every 2s in a lightweight daemon thread."""

    def __init__(self, interval: float = 2.0):
        self.interval = max(1.0, float(interval))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_sample_ts: float = 0.0
        self._snapshot: dict[str, float | int] = {
            "cpu": 0.0,
            "ram": 0.0,
            "ram_used_mb": 0,
            "ram_total_mb": 0,
        }
        # Prime psutil CPU counter without blocking
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass
        self._collect_once()

    def _collect_once(self) -> None:
        try:
            cpu_pct = round(float(psutil.cpu_percent(interval=None)), 1)
        except Exception:
            cpu_pct = 0.0

        try:
            total_bytes = max(1, get_container_memory_bytes())
            used_bytes = max(0, get_container_memory_used_bytes())
            ram_pct = round(min(100.0, (used_bytes / total_bytes) * 100.0), 1)
            used_mb = int(used_bytes // (1024 * 1024))
            total_mb = int(total_bytes // (1024 * 1024))
        except Exception:
            ram_pct = round(float(psutil.virtual_memory().percent), 1)
            vm = psutil.virtual_memory()
            used_mb = int((vm.total - vm.available) // (1024 * 1024))
            total_mb = int(vm.total // (1024 * 1024))

        with self._lock:
            self._snapshot = {
                "cpu": cpu_pct,
                "ram": ram_pct,
                "ram_used_mb": used_mb,
                "ram_total_mb": total_mb,
            }
            self._last_sample_ts = time.monotonic()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="MetricsSampler",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run(self) -> None:
        while not self._stop_event.wait(self.interval):
            self._collect_once()

    def get_snapshot(self) -> dict[str, float | int]:
        with self._lock:
            stale = (time.monotonic() - self._last_sample_ts) > (self.interval * 1.5)
            thread_alive = self._thread is not None and self._thread.is_alive()

        # If background services were not started (e.g. unit test import), refresh non-blockingly
        if stale and not thread_alive:
            self._collect_once()

        with self._lock:
            return dict(self._snapshot)


# ==============================================================================
# HARDENED BACKUP MANAGER
# ==============================================================================
class BackupManager:
    """
    Coordinated live world backup manager:
    - Verifies world/ exists and is non-empty
    - Coordinates save-off / save-all flush / save-on with MinecraftDaemon
    - Zips into system temp dir while skipping session.lock
    - Atomically places archive into BACKUPS_DIR and prunes keeping latest 3
    """

    def __init__(self, logger: LoggerManager):
        self.logger = logger
        self.backup_dir = BACKUPS_DIR
        self.world_dir = WORLD_DIR
        self.mc_server: MinecraftDaemon | None = None
        self._lock = threading.Lock()
        self.is_backing_up: bool = False

    def bind_minecraft(self, mc_server: MinecraftDaemon) -> None:
        self.mc_server = mc_server

    def create_backup_async(self) -> bool:
        with self._lock:
            if self.is_backing_up:
                return False
            self.is_backing_up = True

        threading.Thread(
            target=self._create_backup,
            name="WorldBackupWorker",
            daemon=True,
        ).start()
        return True

    def _world_has_data(self) -> bool:
        if not os.path.isdir(self.world_dir):
            return False
        try:
            with os.scandir(self.world_dir) as it:
                for entry in it:
                    if entry.name != "session.lock" and not entry.name.endswith(".tmp"):
                        return True
        except OSError:
            return False
        return False

    def _create_backup(self) -> None:
        tmp_zip_path = ""
        staging_path = ""
        live_prepared = False

        try:
            if not self._world_has_data():
                self.logger.log(
                    "Backup",
                    "Skipped backup: world/ directory does not exist or has no world data yet.",
                )
                return

            os.makedirs(self.backup_dir, exist_ok=True)
            self.logger.log("Backup", "Starting world backup snapshot...")

            if self.mc_server is not None and self.mc_server.is_running():
                live_prepared = self.mc_server.prepare_live_backup()

            now = datetime.now()
            timestamp = now.strftime("%Y%m%d-%H%M%S")
            archive_name = f"world_backup_{timestamp}.zip"
            final_path = os.path.join(self.backup_dir, archive_name)
            if os.path.exists(final_path):
                archive_name = f"world_backup_{timestamp}-{now.microsecond // 1000:03d}.zip"
                final_path = os.path.join(self.backup_dir, archive_name)

            fd, tmp_zip_path = tempfile.mkstemp(
                prefix="mc_world_backup_",
                suffix=".zip",
                dir=tempfile.gettempdir(),
            )
            os.close(fd)

            files_added = 0
            with zipfile.ZipFile(
                tmp_zip_path,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            ) as zf:
                for root, dirs, files in os.walk(self.world_dir, followlinks=False):
                    dirs[:] = [
                        d for d in dirs if not os.path.islink(os.path.join(root, d))
                    ]
                    for fname in files:
                        if fname == "session.lock" or fname.endswith(".tmp"):
                            continue
                        full_path = os.path.join(root, fname)
                        if os.path.islink(full_path):
                            continue
                        rel_arcname = os.path.relpath(full_path, self.world_dir).replace(
                            "\\", "/"
                        )
                        try:
                            zf.write(full_path, arcname=rel_arcname)
                            files_added += 1
                        except (FileNotFoundError, PermissionError, OSError):
                            # Tolerate transient files rotated by Minecraft during scan
                            continue

            if files_added == 0:
                self.logger.log("Backup", "World directory contained no archivable files.")
                return

            # Stage inside BACKUPS_DIR before os.replace so placement is atomic across mounts
            staging_fd, staging_path = tempfile.mkstemp(
                prefix=f".{archive_name}.",
                suffix=".tmp",
                dir=self.backup_dir,
            )
            try:
                with os.fdopen(staging_fd, "wb") as dst_fh, open(
                    tmp_zip_path, "rb"
                ) as src_fh:
                    shutil.copyfileobj(src_fh, dst_fh, length=512 * 1024)
                    dst_fh.flush()
                    try:
                        os.fsync(dst_fh.fileno())
                    except OSError:
                        pass
                os.replace(staging_path, final_path)
                staging_path = ""
            finally:
                if staging_path and os.path.exists(staging_path):
                    try:
                        os.remove(staging_path)
                    except OSError:
                        pass

            self.logger.log("Backup", f"Backup completed successfully: {archive_name}")
            self._prune_old_backups()
        except Exception as exc:
            self.logger.log("Backup", f"Backup failed: {exc}")
        finally:
            if self.mc_server is not None and live_prepared:
                self.mc_server.finish_live_backup()
            elif self.mc_server is not None:
                self.mc_server.finish_live_backup()

            if tmp_zip_path and os.path.exists(tmp_zip_path):
                try:
                    os.remove(tmp_zip_path)
                except OSError:
                    pass

            with self._lock:
                self.is_backing_up = False

    def _prune_old_backups(self) -> None:
        if not os.path.isdir(self.backup_dir):
            return
        entries = []
        for fname in os.listdir(self.backup_dir):
            if not fname.endswith(".zip") or fname.startswith("."):
                continue
            fpath = os.path.join(self.backup_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                st = os.stat(fpath)
                entries.append((st.st_mtime, fname, fpath))
            except OSError:
                continue

        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if len(entries) > MAX_BACKUP_ARCHIVES:
            removed = 0
            for _, _, old_path in entries[MAX_BACKUP_ARCHIVES:]:
                try:
                    os.remove(old_path)
                    removed += 1
                except OSError:
                    pass
            if removed > 0:
                self.logger.log(
                    "Backup",
                    f"Auto-pruned {removed} older backup(s) (keeping latest {MAX_BACKUP_ARCHIVES}).",
                )

    def get_backups_metadata(self) -> list[dict]:
        if not os.path.isdir(self.backup_dir):
            return []
        items = []
        for fname in os.listdir(self.backup_dir):
            if not fname.endswith(".zip") or fname.startswith("."):
                continue
            fpath = os.path.join(self.backup_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                st = os.stat(fpath)
                size_mb = round(st.st_size / (1024.0 * 1024.0), 2)
                items.append(
                    {
                        "name": fname,
                        "size": size_mb,
                        "size_mb": size_mb,
                        "size_bytes": st.st_size,
                        "mtime": int(st.st_mtime),
                    }
                )
            except OSError:
                continue
        items.sort(key=lambda x: (x["mtime"], x["name"]), reverse=True)
        return items


# ==============================================================================
# FLASK APP & SERVICE WIRING (NO HEAVY SUBPROCESS LAUNCH ON IMPORT)
# ==============================================================================
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = FLASK_SECRET
app.session_interface = AdaptiveCookieSessionInterface()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = 86400
app.config["MAX_CONTENT_LENGTH"] = 128 * 1024 * 1024  # 128 MB hard request cap

logger_mgr = LoggerManager()
security_mgr = SecurityManager()
storage_mgr = EnterpriseStorageManager(logger_mgr)
backup_mgr = BackupManager(logger_mgr)
mc_server = MinecraftDaemon(logger_mgr, backup_mgr, storage_mgr)
backup_mgr.bind_minecraft(mc_server)
playit_net = PlayitDaemon(logger_mgr)
watchdog = WatchdogDaemon(mc_server, backup_mgr, storage_mgr, logger_mgr)
metrics_sampler = MetricsSampler(interval=2.0)

# Pooled HTTP client for Dynmap local proxy
_map_http_session = requests.Session()
_map_adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
_map_http_session.mount("http://", _map_adapter)
_map_http_session.mount("https://", _map_adapter)

_services_lock = threading.Lock()
_services_started = False


def start_background_services() -> None:
    """Start background daemons only when running the server entrypoint."""
    global _services_started
    with _services_lock:
        if _services_started:
            return
        _services_started = True

    metrics_sampler.start()
    playit_net.start_async()

    auto_start_mc = os.environ.get("AUTO_START_MC", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    if auto_start_mc:
        mc_server.start_async()

    watchdog.start()


def _shutdown_services() -> None:
    """Flush RAM configs and stop child processes cleanly on exit."""
    try:
        metrics_sampler.stop()
        watchdog.stop()
        if mc_server.is_running():
            mc_server.stop()
        playit_net.stop()
        storage_mgr.dehydrate_to_disk()
    except Exception:
        pass


atexit.register(_shutdown_services)


# ==============================================================================
# HELPER FUNCTIONS (ATOMIC WRITES, MOD INSTALLER, SERVER.PROPERTIES)
# ==============================================================================
def _atomic_write_utf8(target_path: str, content: str) -> None:
    parent_dir = os.path.dirname(target_path)
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(target_path)}.",
        suffix=".tmp",
        dir=parent_dir,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _clean_mod_filename(raw_name: str, fallback_prefix: str = "mod") -> str:
    base = os.path.basename((raw_name or "").strip().replace("\\", "/"))
    cleaned = SAFE_MOD_NAME_RE.sub("_", base).lstrip(".")
    if not cleaned:
        cleaned = secure_filename(base)
    if not cleaned.lower().endswith(".jar"):
        cleaned = f"{cleaned}.jar" if cleaned else ""
    if not cleaned or cleaned.lower() == ".jar" or len(cleaned) <= 4:
        cleaned = f"{fallback_prefix}_{int(time.time())}.jar"
    return cleaned[:180]


def _install_mod_from_url(initial_url: str) -> str:
    """
    SSRF-guarded streaming mod installer:
    - Validates initial URL and every redirect hop via validate_download_url()
    - Enforces 100 MB streaming cap
    - Verifies PK zip magic header
    - Atomically installs .jar into MODS_DIR
    """
    current_url = validate_download_url(initial_url)
    os.makedirs(MODS_DIR, exist_ok=True)

    resp = None
    max_redirects = 5
    try:
        for _ in range(max_redirects + 1):
            resp = requests.get(
                current_url,
                stream=True,
                timeout=(10, 30),
                allow_redirects=False,
                headers={"User-Agent": "MinecraftPanel/15.0"},
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "").strip()
                resp.close()
                resp = None
                if not loc:
                    raise ValueError("Redirect response missing Location header")
                next_url = urljoin(current_url, loc)
                current_url = validate_download_url(next_url)
                continue

            resp.raise_for_status()
            break
        else:
            raise ValueError("Too many HTTP redirects while downloading mod")

        if resp is None:
            raise ValueError("Failed to establish download connection")

        content_len = resp.headers.get("Content-Length", "").strip()
        if content_len.isdigit() and int(content_len) > MAX_MOD_UPLOAD_BYTES:
            raise ValueError("Remote mod exceeds 100 MB download limit")

        raw_filename = ""
        cd_header = resp.headers.get("Content-Disposition", "")
        if "filename=" in cd_header:
            raw_filename = (
                cd_header.split("filename=", 1)[1]
                .split(";", 1)[0]
                .strip()
                .strip("\"'")
            )
        if not raw_filename:
            raw_filename = unquote(urlparse(current_url).path.rsplit("/", 1)[-1])

        safe_name = _clean_mod_filename(raw_filename, fallback_prefix="downloaded_mod")
        dest_path = sanitize_path(MODS_DIR, safe_name)

        fd, tmp_path = tempfile.mkstemp(
            prefix=".mod_dl_",
            suffix=".jar.tmp",
            dir=MODS_DIR,
        )
        total_bytes = 0
        header_bytes = bytearray()
        try:
            with os.fdopen(fd, "wb") as out_fh:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > MAX_MOD_UPLOAD_BYTES:
                        raise ValueError("Mod download exceeded 100 MB limit")

                    if len(header_bytes) < 4:
                        needed = 4 - len(header_bytes)
                        header_bytes.extend(chunk[:needed])
                        if len(header_bytes) >= 2 and bytes(header_bytes[:2]) != b"PK":
                            raise ValueError(
                                "Downloaded file is not a valid JAR/ZIP archive (PK header mismatch)"
                            )

                    out_fh.write(chunk)

                if total_bytes < 4 or bytes(header_bytes[:2]) != b"PK":
                    raise ValueError(
                        "Downloaded file is empty or missing valid JAR/ZIP PK header"
                    )

                out_fh.flush()
                try:
                    os.fsync(out_fh.fileno())
                except OSError:
                    pass

            os.replace(tmp_path, dest_path)
            return safe_name
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
    finally:
        if resp is not None:
            resp.close()


def _ensure_server_properties() -> str:
    """Auto-create server.properties in DATA_DIR with defaults if missing."""
    os.makedirs(DATA_DIR, exist_ok=True)
    config_path = os.path.join(DATA_DIR, "server.properties")
    if not os.path.isfile(config_path):
        lines = ["# Minecraft server properties\n"]
        for field in SERVER_PROPERTIES_SCHEMA:
            lines.append(f"{field['key']}={field['default']}\n")
        _atomic_write_utf8(config_path, "".join(lines))
        storage_mgr.sync_path_to_ram(config_path)
    return config_path


def _extract_request_data() -> dict:
    """Read payload uniformly from JSON body or form-encoded fields."""
    if request.is_json:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            return payload
    return request.form.to_dict()


# ==============================================================================
# SECURITY MIDDLEWARE & ERROR HANDLERS
# ==============================================================================
def _is_map_request(path: str) -> bool:
    if path == "/map" or path.startswith("/map/"):
        return True
    return any(path.startswith(prefix) for prefix in DYNMAP_ROOT_PREFIXES)


@app.before_request
def enforce_authentication_and_csrf():
    path = request.path or "/"
    is_api = path == "/api" or path.startswith("/api/")
    is_map = _is_map_request(path)

    if is_api or is_map:
        if not session.get("logged_in"):
            if is_api:
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            return (
                Response(
                    "<!DOCTYPE html><html><body style='background:#09090b;color:#f8fafc;"
                    "font-family:sans-serif;text-align:center;padding:48px;'>"
                    "<h3>401 - Authentication Required</h3>"
                    "<p><a href='/login' style='color:#3b82f6;'>Sign in to view Live Map</a></p>"
                    "</body></html>",
                    status=401,
                    mimetype="text/html",
                )
            )

        if is_api and request.method in MUTATING_HTTP_METHODS:
            if not verify_csrf_token():
                return (
                    jsonify({"ok": False, "error": "Invalid or missing CSRF token"}),
                    403,
                )


@app.after_request
def apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.context_processor
def inject_template_globals() -> dict:
    token = get_csrf_token() if session.get("logged_in") else ""
    return {
        "csrf_token": token,
        "using_default_pass": USING_DEFAULT_PASS,
        "fabric_mc_version": FABRIC_MC_VERSION,
    }


@app.errorhandler(RequestEntityTooLarge)
def handle_payload_too_large(_exc):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Upload exceeds maximum size limit"}), 413
    return "Payload Too Large", 413


@app.errorhandler(HTTPException)
def handle_http_exception(exc: HTTPException):
    if request.path.startswith("/api/"):
        return (
            jsonify({"ok": False, "error": exc.description or exc.name}),
            exc.code or 500,
        )
    return exc


@app.errorhandler(Exception)
def handle_unexpected_exception(exc: Exception):
    logger_mgr.log("System", f"Internal route error on {request.path}: {exc}")
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Internal server error"}), 500
    return "Internal Server Error", 500


# ==============================================================================
# AUTHENTICATION & UI ROUTES
# ==============================================================================
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if session.get("logged_in"):
            return redirect("/")
        return render_template("login.html", error=None)

    client_ip = get_client_ip(request)
    allowed, lockout_msg = security_mgr.check_ip(client_ip)
    if not allowed:
        if request.is_json:
            return jsonify({"ok": False, "error": lockout_msg}), 429
        return render_template("login.html", error=lockout_msg), 429

    data = _extract_request_data()
    candidate_pass = data.get("password")

    if verify_password(candidate_pass):
        session.clear()
        session.permanent = True
        session["logged_in"] = True
        csrf_tok = get_csrf_token()
        security_mgr.register_success(client_ip)
        logger_mgr.log("Security", f"Authenticated dashboard login from {client_ip}")
        if request.is_json:
            return jsonify({"ok": True, "csrf_token": csrf_tok})
        return redirect("/")

    lockout_sec = security_mgr.register_failure(client_ip)
    logger_mgr.log("Security", f"Failed login attempt from {client_ip}")
    if lockout_sec > 0:
        _, err_text = security_mgr.check_ip(client_ip)
        status_code = 429
    else:
        err_text = "Invalid password / كلمة المرور غير صحيحة"
        status_code = 401

    if request.is_json:
        return jsonify({"ok": False, "error": err_text}), status_code
    return render_template("login.html", error=err_text), status_code


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    if request.is_json:
        return jsonify({"ok": True})
    return redirect("/login")


@app.route("/", methods=["GET"])
def index():
    if not session.get("logged_in"):
        return redirect("/login")
    return render_template("dashboard.html")


# ==============================================================================
# CORE STATUS, POWER ACTIONS & CONSOLE COMMANDS API
# ==============================================================================
@app.route("/api/status", methods=["GET"])
def api_status():
    raw_since = request.args.get("since", "0")
    try:
        since_id = max(0, int(raw_since))
    except (TypeError, ValueError):
        since_id = 0

    logs, latest_id = logger_mgr.get_logs(since=since_id)
    reset_logs = False
    if since_id > latest_id:
        logs, latest_id = logger_mgr.get_logs(since=0)
        reset_logs = True

    metrics = metrics_sampler.get_snapshot()
    running = mc_server.is_running()
    starting = mc_server.is_starting
    server_state = "starting" if starting else ("online" if running else "offline")
    players = mc_server.get_online_players()
    max_players = mc_server.get_max_players()
    java_ok = mc_server.is_java_available()
    playit_ok = playit_net.is_binary_available()
    backups = backup_mgr.get_backups_metadata()

    return jsonify(
        {
            "ok": True,
            "running": running,
            "starting": starting,
            "status": server_state,
            "cpu": metrics["cpu"],
            "ram": metrics["ram"],
            "ram_used_mb": metrics["ram_used_mb"],
            "ram_total_mb": metrics["ram_total_mb"],
            "metrics": metrics,
            "logs": logs,
            "latest_id": latest_id,
            "reset_logs": reset_logs,
            "players": players,
            "max_players": max_players,
            "playit_ip": playit_net.ip,
            "playit_status": playit_net.status,
            "network": {
                "status": playit_net.status,
                "ip": playit_net.ip,
            },
            "backups": backups,
            "backing_up": backup_mgr.is_backing_up,
            "csrf_token": get_csrf_token(),
            "binaries": {
                "java": java_ok,
                "playit": playit_ok,
            },
            "java_available": java_ok,
            "playit_available": playit_ok,
            "using_default_pass": USING_DEFAULT_PASS,
        }
    )


@app.route("/api/action", methods=["POST"])
def api_action():
    data = _extract_request_data()
    act = (data.get("action") or "").strip().lower()

    if act == "start":
        started = mc_server.start_async()
        return jsonify(
            {
                "ok": True,
                "started": started,
                "action": "start",
                "java_available": mc_server.is_java_available(),
            }
        )
    if act == "stop":
        mc_server.stop()
        return jsonify({"ok": True, "action": "stop"})
    if act == "restart":
        mc_server.restart_async()
        return jsonify({"ok": True, "action": "restart"})
    if act == "kill":
        mc_server.kill()
        return jsonify({"ok": True, "action": "kill"})
    if act == "backup":
        started = backup_mgr.create_backup_async()
        return jsonify({"ok": True, "started": started, "action": "backup"})
    if act == "clear_logs":
        latest_id = logger_mgr.clear()
        return jsonify({"ok": True, "action": "clear_logs", "latest_id": latest_id})

    return jsonify({"ok": False, "error": f"Unsupported action: {act}"}), 400


@app.route("/api/command", methods=["POST"])
def api_command():
    data = _extract_request_data()
    raw_cmd = data.get("cmd") if "cmd" in data else data.get("command", "")
    if not isinstance(raw_cmd, str):
        return jsonify({"ok": False, "error": "Invalid command payload"}), 400

    clean_cmd = raw_cmd.replace("\r", "").replace("\n", "").replace("\x00", "").strip()
    if not clean_cmd:
        return jsonify({"ok": False, "error": "Command cannot be empty"}), 400

    # Magic Command 1: !sync
    if clean_cmd == "!sync":
        if mc_server.is_running() and storage_mgr.is_hydrated:
            logger_mgr.log("System", "Syncing runtime configuration changes to persistent storage...")
            ok = storage_mgr.dehydrate_to_disk()
        else:
            logger_mgr.log("System", "Hydrating configuration files from persistent storage to RAM...")
            ok = storage_mgr.hydrate_to_ram()
        return jsonify({"ok": ok, "command": "!sync"})

    # Magic Command 2: !resetworld
    if clean_cmd == "!resetworld":
        if mc_server.is_running():
            msg = "Cannot reset world while server is running! Stop the server first."
            logger_mgr.log("System", msg)
            return jsonify({"ok": False, "error": msg}), 409

        shutil.rmtree(WORLD_DIR, ignore_errors=True)
        os.makedirs(WORLD_DIR, exist_ok=True)
        logger_mgr.log("System", "World reset completed. Start the server to generate a fresh world.")
        return jsonify({"ok": True, "command": "!resetworld"})

    # Magic Command 3: !clearbackups (legacy convenience helper)
    if clean_cmd == "!clearbackups":
        deleted_count = 0
        freed_bytes = 0
        if os.path.isdir(BACKUPS_DIR):
            for fname in os.listdir(BACKUPS_DIR):
                if not fname.endswith(".zip"):
                    continue
                fpath = os.path.join(BACKUPS_DIR, fname)
                try:
                    if os.path.isfile(fpath):
                        freed_bytes += os.path.getsize(fpath)
                        os.remove(fpath)
                        deleted_count += 1
                except OSError:
                    pass
        freed_mb = round(freed_bytes / (1024.0 * 1024.0), 2)
        logger_mgr.log("Backup", f"Cleared {deleted_count} backup archive(s), freeing {freed_mb} MB.")
        return jsonify({"ok": True, "deleted": deleted_count, "freed_mb": freed_mb})

    # Magic Command 4: !installmod <url>
    if clean_cmd.lower().startswith("!installmod"):
        parts = clean_cmd.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            return jsonify({"ok": False, "error": "Usage: !installmod <https://.../mod.jar>"}), 400

        target_url = parts[1].strip()
        try:
            validated_url = validate_download_url(target_url)
        except ValueError as exc:
            logger_mgr.log("Security", f"Blocked mod download URL: {exc}")
            return jsonify({"ok": False, "error": str(exc)}), 400

        def _async_mod_worker(url_to_fetch: str) -> None:
            try:
                logger_mgr.log("System", f"Downloading mod JAR from {url_to_fetch} ...")
                installed_name = _install_mod_from_url(url_to_fetch)
                logger_mgr.log(
                    "System",
                    f"Installed mod '{installed_name}' successfully (restart server to apply).",
                )
            except Exception as exc:
                logger_mgr.log("System", f"Mod installation failed: {exc}")

        threading.Thread(
            target=_async_mod_worker,
            args=(validated_url,),
            name="ModDownloadWorker",
            daemon=True,
        ).start()
        return jsonify({"ok": True, "command": "!installmod", "queued": True})

    # Forward standard console command to Minecraft stdin
    sent = mc_server.send_command(clean_cmd)
    return jsonify({"ok": True, "sent": sent})


# ==============================================================================
# SERVER.PROPERTIES CONFIG API
# ==============================================================================
@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    config_path = _ensure_server_properties()

    if request.method == "GET":
        props: dict[str, str] = {}
        try:
            with open(config_path, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    props[key.strip()] = val.strip()
        except OSError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

        return jsonify({"ok": True, "schema": SERVER_PROPERTIES_SCHEMA, "values": props})

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = request.form.to_dict()
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Expected JSON object of properties"}), 400

    updates: dict[str, str] = {}
    for raw_k, raw_v in payload.items():
        if raw_k == "_csrf_token" or raw_v is None:
            continue
        clean_k = str(raw_k).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        if not clean_k or not VALID_PROP_KEY_RE.match(clean_k):
            continue
        if isinstance(raw_v, bool):
            clean_v = "true" if raw_v else "false"
        else:
            clean_v = str(raw_v).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        updates[clean_k] = clean_v

    try:
        existing_lines: list[str] = []
        if os.path.isfile(config_path):
            with open(config_path, "r", encoding="utf-8", errors="replace") as fh:
                existing_lines = fh.readlines()

        remaining = dict(updates)
        output_lines: list[str] = []
        for raw_line in existing_lines:
            stripped = raw_line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in remaining:
                    output_lines.append(f"{key}={remaining.pop(key)}\n")
                else:
                    output_lines.append(
                        raw_line if raw_line.endswith("\n") else f"{raw_line}\n"
                    )
            else:
                output_lines.append(
                    raw_line if raw_line.endswith("\n") else f"{raw_line}\n"
                )

        for key, val in remaining.items():
            output_lines.append(f"{key}={val}\n")

        _atomic_write_utf8(config_path, "".join(output_lines))
        storage_mgr.sync_path_to_ram(config_path)
        logger_mgr.log("System", "Updated server.properties configuration.")
        return jsonify({"ok": True})
    except OSError as exc:
        return jsonify({"ok": False, "error": f"Failed to save server.properties: {exc}"}), 500


# ==============================================================================
# MODS MANAGER API
# ==============================================================================
@app.route("/api/mods", methods=["GET", "POST"])
def api_mods():
    os.makedirs(MODS_DIR, exist_ok=True)

    if request.method == "GET":
        mods_list = []
        for fname in sorted(os.listdir(MODS_DIR), key=str.lower):
            if not fname.lower().endswith(".jar") or fname.startswith("."):
                continue
            fpath = os.path.join(MODS_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                st = os.stat(fpath)
                size_mb = round(st.st_size / (1024.0 * 1024.0), 2)
                mods_list.append(
                    {
                        "name": fname,
                        "size": size_mb,
                        "size_mb": size_mb,
                        "size_bytes": st.st_size,
                    }
                )
            except OSError:
                continue
        return jsonify(mods_list)

    # Support direct URL installation via POST /api/mods {"url": "..."}
    if "file" not in request.files:
        data = _extract_request_data()
        mod_url = (data.get("url") or "").strip()
        if mod_url:
            try:
                installed_name = _install_mod_from_url(mod_url)
                logger_mgr.log("System", f"Installed mod from URL: {installed_name}")
                return jsonify({"ok": True, "name": installed_name})
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            except requests.RequestException as exc:
                return jsonify({"ok": False, "error": f"Download failed: {exc}"}), 502

        return jsonify({"ok": False, "error": "No .jar file or mod URL provided"}), 400

    uploaded = request.files["file"]
    raw_name = (uploaded.filename or "").strip()
    if not raw_name or not raw_name.lower().endswith(".jar"):
        return jsonify({"ok": False, "error": "Only .jar mod files are allowed"}), 400

    safe_name = _clean_mod_filename(raw_name)
    try:
        dest_path = sanitize_path(MODS_DIR, safe_name)
    except PermissionError:
        return jsonify({"ok": False, "error": "Invalid mod filename"}), 400

    fd, tmp_path = tempfile.mkstemp(
        prefix=".mod_up_",
        suffix=".jar.tmp",
        dir=MODS_DIR,
    )
    total_bytes = 0
    header_bytes = bytearray()
    try:
        with os.fdopen(fd, "wb") as out_fh:
            while True:
                chunk = uploaded.stream.read(64 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_MOD_UPLOAD_BYTES:
                    raise ValueError("Uploaded mod exceeds 100 MB limit")
                if len(header_bytes) < 4:
                    header_bytes.extend(chunk[: 4 - len(header_bytes)])
                out_fh.write(chunk)

            if total_bytes < 4 or bytes(header_bytes[:2]) != b"PK":
                raise ValueError("Invalid JAR file (missing PK zip archive header)")

            out_fh.flush()
            try:
                os.fsync(out_fh.fileno())
            except OSError:
                pass

        os.replace(tmp_path, dest_path)
        logger_mgr.log("System", f"Uploaded mod: {safe_name}")
        return jsonify({"ok": True, "name": safe_name})
    except ValueError as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return jsonify({"ok": False, "error": f"Failed to save mod: {exc}"}), 500


@app.route("/api/mods/<filename>", methods=["DELETE"])
def api_delete_mod(filename: str):
    os.makedirs(MODS_DIR, exist_ok=True)
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        return jsonify({"ok": False, "error": "Invalid mod filename"}), 400

    try:
        target_path = sanitize_path(MODS_DIR, filename)
    except PermissionError:
        return jsonify({"ok": False, "error": "Access denied"}), 403

    real_mods = os.path.realpath(MODS_DIR)
    if (
        os.path.dirname(target_path) != real_mods
        or not target_path.lower().endswith(".jar")
    ):
        return jsonify({"ok": False, "error": "Invalid mod target"}), 400

    if not os.path.isfile(target_path):
        return jsonify({"ok": False, "error": "Mod file not found"}), 404

    try:
        os.remove(target_path)
        logger_mgr.log("System", f"Deleted mod: {os.path.basename(target_path)}")
        return jsonify({"ok": True, "deleted": os.path.basename(target_path)})
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ==============================================================================
# FILE MANAGER & INLINE TEXT EDITOR API
# ==============================================================================
@app.route("/api/files", methods=["GET"])
def api_files_list():
    os.makedirs(DATA_DIR, exist_ok=True)
    if storage_mgr.is_hydrated and mc_server.is_running():
        storage_mgr.dehydrate_to_disk()

    file_items = []
    for root, dirs, files in os.walk(DATA_DIR, followlinks=False):
        rel_root = os.path.relpath(root, DATA_DIR)
        if rel_root == ".":
            rel_root = ""

        # Exact top-level directory filter excluding ONLY world, backups, crash-reports
        if rel_root == "":
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in EXCLUDED_FILE_BROWSER_ROOTS
                and d != ".cache"
                and not d.startswith(".write_probe_")
                and not os.path.islink(os.path.join(root, d))
            )
        else:
            dirs[:] = sorted(
                d for d in dirs if not os.path.islink(os.path.join(root, d))
            )

        for fname in sorted(files, key=str.lower):
            if (
                fname == ".panel_secret"
                or fname.startswith(".write_probe_")
                or fname.endswith(".tmp")
                or ".tmp." in fname
            ):
                continue
            full_path = os.path.join(root, fname)
            if os.path.islink(full_path):
                continue
            try:
                st = os.stat(full_path)
            except OSError:
                continue

            rel_posix = os.path.relpath(full_path, DATA_DIR).replace("\\", "/")
            _, ext = os.path.splitext(fname.lower())
            editable = (
                ext in EDITABLE_TEXT_EXTENSIONS and st.st_size <= MAX_TEXT_EDIT_BYTES
            )
            file_items.append(
                {
                    "path": rel_posix,
                    "name": rel_posix,
                    "size": st.st_size,
                    "size_kb": round(st.st_size / 1024.0, 2),
                    "editable": editable,
                    "mtime": int(st.st_mtime),
                }
            )

    return jsonify(file_items)


@app.route("/api/files/read", methods=["GET"])
def api_files_read():
    rel_path = request.args.get("path", "")
    try:
        target_path = sanitize_path(DATA_DIR, rel_path)
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403

    norm_rel = os.path.relpath(target_path, os.path.realpath(DATA_DIR)).replace(
        "\\", "/"
    )
    top_seg = norm_rel.split("/", 1)[0]
    if top_seg in EXCLUDED_FILE_BROWSER_ROOTS or os.path.basename(norm_rel) == ".panel_secret":
        return jsonify({"ok": False, "error": "Access to this path is restricted"}), 403

    if not os.path.isfile(target_path):
        return jsonify({"ok": False, "error": "File not found"}), 404

    try:
        size = os.path.getsize(target_path)
        if size > MAX_TEXT_EDIT_BYTES:
            return (
                jsonify({"ok": False, "error": "File exceeds 512 KB editor limit"}),
                413,
            )
        with open(target_path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except UnicodeDecodeError:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Binary or non-UTF-8 file cannot be edited as text",
                }
            ),
            400,
        )
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500

    return jsonify(
        {
            "ok": True,
            "path": norm_rel,
            "content": content,
            "size": size,
        }
    )


@app.route("/api/files/save", methods=["POST"])
def api_files_save():
    data = _extract_request_data()
    rel_path = data.get("path", "")
    content = data.get("content")

    if not isinstance(rel_path, str) or not isinstance(content, str):
        return jsonify({"ok": False, "error": "Both 'path' and 'content' are required"}), 400

    encoded_len = len(content.encode("utf-8"))
    if encoded_len > MAX_TEXT_EDIT_BYTES:
        return jsonify({"ok": False, "error": "Content exceeds 512 KB limit"}), 413

    try:
        target_path = sanitize_path(DATA_DIR, rel_path)
        parent_rel = os.path.dirname(rel_path.strip())
        sanitize_path(DATA_DIR, parent_rel or ".", allow_root=True)
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403

    if is_protected_path(DATA_DIR, target_path) or os.path.isdir(target_path):
        return jsonify({"ok": False, "error": "Cannot overwrite a directory"}), 403

    norm_rel = os.path.relpath(target_path, os.path.realpath(DATA_DIR)).replace(
        "\\", "/"
    )
    top_seg = norm_rel.split("/", 1)[0]
    if top_seg in EXCLUDED_FILE_BROWSER_ROOTS or os.path.basename(norm_rel) == ".panel_secret":
        return jsonify({"ok": False, "error": "Writing to this directory is restricted"}), 403

    try:
        _atomic_write_utf8(target_path, content)
        storage_mgr.sync_path_to_ram(target_path)
        logger_mgr.log("System", f"Saved file: {norm_rel}")
        return jsonify({"ok": True, "path": norm_rel, "size": encoded_len})
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/files/delete", methods=["POST"])
def api_files_delete():
    data = _extract_request_data()
    rel_path = data.get("path") if "path" in data else data.get("target", "")
    if not isinstance(rel_path, str):
        return jsonify({"ok": False, "error": "Invalid path"}), 400

    try:
        target_path = sanitize_path(DATA_DIR, rel_path)
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403

    if is_protected_path(DATA_DIR, target_path):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Protected system directory cannot be deleted",
                }
            ),
            403,
        )

    norm_rel = os.path.relpath(target_path, os.path.realpath(DATA_DIR)).replace(
        "\\", "/"
    )
    top_seg = norm_rel.split("/", 1)[0]
    if top_seg in {"world", "backups"} or os.path.basename(norm_rel) == ".panel_secret":
        return jsonify({"ok": False, "error": "Deletion in this path is restricted"}), 403

    if not os.path.exists(target_path):
        return jsonify({"ok": False, "error": "Target file or folder does not exist"}), 404

    try:
        if os.path.isfile(target_path) or os.path.islink(target_path):
            os.remove(target_path)
        elif os.path.isdir(target_path):
            shutil.rmtree(target_path)
        storage_mgr.remove_path_from_ram(target_path)
        logger_mgr.log("System", f"Deleted path: {norm_rel}")
        return jsonify({"ok": True, "deleted": norm_rel})
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ==============================================================================
# CRASH REPORTS API
# ==============================================================================
@app.route("/api/crash", methods=["GET"])
def api_crash_list():
    os.makedirs(CRASH_DIR, exist_ok=True)
    reports = []
    for fname in os.listdir(CRASH_DIR):
        if fname.startswith(".") or not fname.lower().endswith((".txt", ".log")):
            continue
        fpath = os.path.join(CRASH_DIR, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            st = os.stat(fpath)
            reports.append(
                {
                    "name": fname,
                    "size_kb": round(st.st_size / 1024.0, 2),
                    "mtime": int(st.st_mtime),
                }
            )
        except OSError:
            continue

    reports.sort(key=lambda r: (r["mtime"], r["name"]), reverse=True)
    return jsonify({"ok": True, "reports": reports})


@app.route("/api/crash/<filename>", methods=["GET"])
def api_crash_read(filename: str):
    os.makedirs(CRASH_DIR, exist_ok=True)
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        return jsonify({"ok": False, "error": "Invalid crash report filename"}), 400

    try:
        target_path = sanitize_path(CRASH_DIR, filename)
    except PermissionError:
        return jsonify({"ok": False, "error": "Access denied"}), 403

    if os.path.dirname(target_path) != os.path.realpath(CRASH_DIR) or not os.path.isfile(
        target_path
    ):
        return jsonify({"ok": False, "error": "Crash report not found"}), 404

    try:
        with open(target_path, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read(MAX_TEXT_EDIT_BYTES)
        return jsonify(
            {
                "ok": True,
                "name": os.path.basename(target_path),
                "content": content,
            }
        )
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ==============================================================================
# BACKUPS API
# ==============================================================================
@app.route("/api/backups", methods=["GET", "POST"])
def api_backups():
    if request.method == "POST":
        started = backup_mgr.create_backup_async()
        return jsonify({"ok": True, "started": started})
    return jsonify(backup_mgr.get_backups_metadata())


@app.route("/api/backups/download/<filename>", methods=["GET"])
def api_backups_download(filename: str):
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    if (
        "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or not filename.lower().endswith(".zip")
    ):
        return jsonify({"ok": False, "error": "Invalid backup filename"}), 400

    try:
        target_path = sanitize_path(BACKUPS_DIR, filename)
    except PermissionError:
        return jsonify({"ok": False, "error": "Access denied"}), 403

    real_backups = os.path.realpath(BACKUPS_DIR)
    if os.path.dirname(target_path) != real_backups or not os.path.isfile(target_path):
        return jsonify({"ok": False, "error": "Backup archive not found"}), 404

    return send_from_directory(
        real_backups,
        os.path.basename(target_path),
        as_attachment=True,
    )


@app.route("/api/backups/delete", methods=["POST"])
def api_backups_delete():
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    data = _extract_request_data()
    filename = (data.get("filename") or data.get("name") or "").strip()
    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or "\x00" in filename
        or not filename.lower().endswith(".zip")
    ):
        return jsonify({"ok": False, "error": "Invalid backup filename"}), 400

    try:
        target_path = sanitize_path(BACKUPS_DIR, filename)
    except PermissionError:
        return jsonify({"ok": False, "error": "Access denied"}), 403

    real_backups = os.path.realpath(BACKUPS_DIR)
    if os.path.dirname(target_path) != real_backups or not os.path.isfile(target_path):
        return jsonify({"ok": False, "error": "Backup archive not found"}), 404

    try:
        os.remove(target_path)
        deleted_name = os.path.basename(target_path)
        logger_mgr.log("Backup", f"Deleted backup archive: {deleted_name}")
        return jsonify({"ok": True, "deleted": deleted_name})
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ==============================================================================
# AUTHENTICATED LEAK-FREE DYNMAP REVERSE PROXY
# ==============================================================================
@app.route("/map")
@app.route("/map/")
@app.route("/map/<path:subpath>")
@app.route("/up/<path:subpath>")
@app.route("/tiles/<path:subpath>")
@app.route("/js/<path:subpath>")
@app.route("/css/<path:subpath>")
@app.route("/images/<path:subpath>")
@app.route("/standalone/<path:subpath>")
def map_proxy(subpath: str = ""):
    req_path = request.path or "/"
    if req_path == "/map":
        upstream_path = "/"
    elif req_path.startswith("/map/"):
        upstream_path = req_path[4:]  # keeps leading '/'
    else:
        upstream_path = req_path

    target_url = f"http://127.0.0.1:8123{upstream_path}"
    if request.query_string:
        target_url = f"{target_url}?{request.query_string.decode('utf-8', errors='replace')}"

    resp = None
    try:
        resp = _map_http_session.get(target_url, stream=True, timeout=(3, 15))
        excluded_hop_headers = frozenset(
            {
                "content-encoding",
                "content-length",
                "transfer-encoding",
                "connection",
                "keep-alive",
            }
        )
        headers = [
            (name, value)
            for name, value in resp.headers.items()
            if name.lower() not in excluded_hop_headers
        ]
        status_code = resp.status_code

        def _stream_upstream():
            try:
                for chunk in resp.iter_content(chunk_size=16 * 1024):
                    if chunk:
                        yield chunk
            finally:
                resp.close()

        return Response(_stream_upstream(), status=status_code, headers=headers)
    except requests.RequestException:
        if resp is not None:
            resp.close()
        if req_path == "/map" or req_path.startswith("/map/"):
            return (
                Response(
                    "<!DOCTYPE html><html><body style='background:#09090b;color:#94a3b8;"
                    "text-align:center;padding:56px;font-family:system-ui,sans-serif;'>"
                    "<h3 style='color:#f8fafc;'>Dynmap Offline / الخريطة غير متصلة</h3>"
                    "<p>Ensure the Minecraft server is running with Dynmap installed on port 8123.<br>"
                    "تأكد من تشغيل السيرفر وتثبيت مود Dynmap ثم كتابة <code>dynmap fullrender world</code>.</p>"
                    "</body></html>",
                    status=502,
                    mimetype="text/html",
                )
            )
        return Response("Dynmap upstream unavailable", status=502, mimetype="text/plain")


# ==============================================================================
# PRODUCTION SERVER ENTRYPOINT
# ==============================================================================
if __name__ == "__main__":
    start_background_services()
    try:
        from waitress import serve

        logger_mgr.log(
            "System",
            f"Minecraft Panel v15 listening on 0.0.0.0:{PORT} (Waitress multi-threaded)",
        )
        serve(app, host="0.0.0.0", port=PORT, threads=8)
    except ImportError:
        logger_mgr.log(
            "System",
            f"Minecraft Panel v15 listening on 0.0.0.0:{PORT} (Flask threaded fallback)",
        )
        app.run(host="0.0.0.0", port=PORT, threaded=True)