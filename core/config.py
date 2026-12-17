import os
import re
import sys
import stat
import secrets
import tempfile
import psutil


def _ensure_writable_dir(preferred_path: str, fallback_path: str) -> str:
    """Verify or create a writable directory, falling back cleanly if restricted."""
    for candidate in (preferred_path, fallback_path):
        if not candidate:
            continue
        try:
            abs_candidate = os.path.abspath(candidate)
            os.makedirs(abs_candidate, exist_ok=True)
            probe_file = os.path.join(abs_candidate, f".write_probe_{os.getpid()}")
            with open(probe_file, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.remove(probe_file)
            return abs_candidate
        except OSError:
            continue
    last_resort = os.path.join(tempfile.gettempdir(), "mc_panel_data")
    os.makedirs(last_resort, exist_ok=True)
    return last_resort


def _resolve_app_ram_dir() -> str:
    """Use /app/mc_ram when /app is writable, else fallback to system temp dir."""
    env_override = os.environ.get("APP_DIR", "").strip()
    if env_override:
        return _ensure_writable_dir(
            env_override, os.path.join(tempfile.gettempdir(), "mc_ram")
        )
    if os.path.isdir("/app") and os.access("/app", os.W_OK | os.X_OK):
        return _ensure_writable_dir(
            "/app/mc_ram", os.path.join(tempfile.gettempdir(), "mc_ram")
        )
    return _ensure_writable_dir(
        os.path.join(tempfile.gettempdir(), "mc_ram"),
        os.path.join(os.path.abspath("./data"), "mc_ram"),
    )


# ==========================================
# PERSISTENT STORAGE & RUNTIME PATHS
# ==========================================
_RAW_DATA_ENV = os.environ.get("DATA_DIR", "/data").strip() or "/data"
BASE_DATA_DIR = _ensure_writable_dir(_RAW_DATA_ENV, os.path.abspath("./data"))

if os.path.basename(os.path.normpath(BASE_DATA_DIR)) == "minecraft_data":
    DATA_DIR = BASE_DATA_DIR
else:
    DATA_DIR = os.path.join(BASE_DATA_DIR, "minecraft_data")

WORLD_DIR = os.path.join(DATA_DIR, "world")
MODS_DIR = os.path.join(DATA_DIR, "mods")
BACKUPS_DIR = os.path.join(DATA_DIR, "backups")
CRASH_DIR = os.path.join(DATA_DIR, "crash-reports")
CONFIG_DIR = os.path.join(DATA_DIR, "config")
LOGS_DIR = os.path.join(DATA_DIR, "logs")

for _d in (DATA_DIR, WORLD_DIR, MODS_DIR, BACKUPS_DIR, CRASH_DIR, CONFIG_DIR, LOGS_DIR):
    os.makedirs(_d, exist_ok=True)

APP_DIR = _resolve_app_ram_dir()

# ==========================================
# ENVIRONMENT & SECURITY SECRETS
# ==========================================
try:
    PORT = int(os.environ.get("PORT", "7860"))
except ValueError:
    PORT = 7860

_env_pass = os.environ.get("PANEL_PASS")
if _env_pass is None or not _env_pass.strip():
    _env_pass = os.environ.get("PANEL_PASSWORD")

if _env_pass and _env_pass.strip():
    PANEL_PASS = _env_pass.strip()
    USING_DEFAULT_PASS = False
else:
    PANEL_PASS = "2938"
    USING_DEFAULT_PASS = True
    print(
        "[SECURITY WARNING] PANEL_PASS is not set in environment; falling back to legacy default password. "
        "Please configure PANEL_PASS in your Hugging Face Space Secrets!",
        file=sys.stderr,
    )

# Backward-compatible alias
PASSWORD = PANEL_PASS

PLAYIT_SECRET = os.environ.get("PLAYIT_SECRET", "").strip()
PLAYIT_IP = os.environ.get("PLAYIT_IP", "").strip()

FABRIC_MC_VERSION = os.environ.get("FABRIC_MC_VERSION", "1.21.1").strip() or "1.21.1"
FABRIC_LOADER_VERSION = os.environ.get("FABRIC_LOADER_VERSION", "0.16.9").strip() or "0.16.9"
FABRIC_INSTALLER_VERSION = os.environ.get("FABRIC_INSTALLER_VERSION", "1.0.1").strip() or "1.0.1"


def _load_or_create_flask_secret() -> str:
    """Load FLASK_SECRET from env or persist a strong 32-byte hex secret on disk."""
    raw_secret = os.environ.get("FLASK_SECRET", "").strip()
    insecure_prefixes = ("enterprise-secret-", "change-me", "default", "secret")
    if (
        raw_secret
        and len(raw_secret) >= 32
        and not raw_secret.lower().startswith(insecure_prefixes)
    ):
        return raw_secret

    secret_file = os.path.join(BASE_DATA_DIR, ".panel_secret")
    try:
        if os.path.isfile(secret_file):
            with open(secret_file, "r", encoding="utf-8") as fh:
                saved = fh.read().strip()
            if len(saved) >= 64:
                try:
                    os.chmod(secret_file, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
                return saved
    except OSError:
        pass

    generated = secrets.token_hex(32)
    tmp_secret = f"{secret_file}.tmp.{os.getpid()}"
    try:
        fd = os.open(tmp_secret, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(generated)
        os.replace(tmp_secret, secret_file)
        try:
            os.chmod(secret_file, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
    except OSError:
        try:
            if os.path.exists(tmp_secret):
                os.remove(tmp_secret)
        except OSError:
            pass
    return generated


FLASK_SECRET = _load_or_create_flask_secret()

# ==========================================
# CONTAINER MEMORY & JVM SIZING
# ==========================================
def get_container_memory_bytes() -> int:
    """Detect effective container RAM limit via cgroup v2/v1, clamped to host RAM."""
    host_total = int(psutil.virtual_memory().total)
    cgroup_limit_paths = (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    )
    for path in cgroup_limit_paths:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            if not raw or raw == "max":
                continue
            val = int(raw)
            if 0 < val < host_total:
                return val
        except (OSError, ValueError):
            continue
    return host_total


def get_container_memory_used_bytes() -> int:
    """Read current container memory usage via cgroup v2/v1 with psutil fallback."""
    total = get_container_memory_bytes()
    cgroup_usage_paths = (
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    )
    for path in cgroup_usage_paths:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                val = int(fh.read().strip())
            if 0 <= val <= total * 2:
                return min(val, total)
        except (OSError, ValueError):
            continue
    vm = psutil.virtual_memory()
    return min(int(vm.total - vm.available), total)


def get_jvm_memory_args() -> list[str]:
    """Compute safe -Xms / -Xmx flags (~65% of container RAM) with env overrides."""
    env_xms = os.environ.get("JAVA_XMS", "").strip()
    env_xmx = os.environ.get("JAVA_XMX", "").strip()

    total_mb = max(512, get_container_memory_bytes() // (1024 * 1024))
    target_xmx_mb = int(total_mb * 0.65)
    # Leave headroom for OS, Python panel, Playit, and JVM off-heap memory
    if total_mb > 2048:
        target_xmx_mb = min(target_xmx_mb, total_mb - 768)
    elif total_mb > 1024:
        target_xmx_mb = min(target_xmx_mb, total_mb - 384)
    target_xmx_mb = max(512, min(target_xmx_mb, 24576))
    target_xms_mb = max(512, min(2048, target_xmx_mb // 2))
    if target_xms_mb > target_xmx_mb:
        target_xms_mb = target_xmx_mb

    valid_mem_re = re.compile(r"^\d+[mMgG]$")
    xms_val = env_xms if valid_mem_re.match(env_xms) else f"{target_xms_mb}M"
    xmx_val = env_xmx if valid_mem_re.match(env_xmx) else f"{target_xmx_mb}M"
    return [f"-Xms{xms_val}", f"-Xmx{xmx_val}"]


# ==========================================
# DAEMON & PARSER CONSTANTS
# ==========================================
MAX_LOG_LINES = 2000
try:
    AUTO_BACKUP_INTERVAL_HOURS = max(
        1, int(os.environ.get("AUTO_BACKUP_INTERVAL_HOURS", "6"))
    )
except ValueError:
    AUTO_BACKUP_INTERVAL_HOURS = 6
WATCHDOG_CHECK_INTERVAL = 10

ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
PLAYER_JOIN_REGEX = re.compile(r": ([a-zA-Z0-9_]{3,16}) joined the game")
PLAYER_LEAVE_REGEX = re.compile(r": ([a-zA-Z0-9_]{3,16}) left the game")

# ==========================================
# BILINGUAL SERVER.PROPERTIES SCHEMA
# ==========================================
SERVER_PROPERTIES_SCHEMA = [
    {
        "key": "motd",
        "type": "text",
        "default": "A Minecraft Server",
        "en": "Server Welcome Message (MOTD)",
        "ar": "رسالة الترحيب (MOTD)",
    },
    {
        "key": "max-players",
        "type": "number",
        "default": "20",
        "en": "Max Online Players",
        "ar": "أقصى عدد لاعبين",
    },
    {
        "key": "difficulty",
        "type": "select",
        "options": ["peaceful", "easy", "normal", "hard"],
        "default": "normal",
        "en": "Difficulty Level",
        "ar": "مستوى الصعوبة",
    },
    {
        "key": "gamemode",
        "type": "select",
        "options": ["survival", "creative", "adventure", "spectator"],
        "default": "survival",
        "en": "Default Gamemode",
        "ar": "نمط اللعب الافتراضي",
    },
    {
        "key": "pvp",
        "type": "boolean",
        "default": "true",
        "en": "Player vs Player (PvP)",
        "ar": "القتال بين اللاعبين (PVP)",
    },
    {
        "key": "online-mode",
        "type": "boolean",
        "default": "false",
        "en": "Online Mode (Premium Accounts Only)",
        "ar": "حسابات أصلية فقط (Online Mode)",
    },
    {
        "key": "white-list",
        "type": "boolean",
        "default": "false",
        "en": "Enable Whitelist",
        "ar": "تفعيل القائمة البيضاء",
    },
    {
        "key": "view-distance",
        "type": "number",
        "default": "7",
        "en": "View Distance (6-8 recommended)",
        "ar": "مسافة الرؤية (يفضل 6-8)",
    },
    {
        "key": "simulation-distance",
        "type": "number",
        "default": "5",
        "en": "Simulation Distance (5 recommended)",
        "ar": "مسافة المحاكاة (يفضل 5)",
    },
    {
        "key": "sync-chunk-writes",
        "type": "boolean",
        "default": "false",
        "en": "Sync Chunk Writes (Disable to reduce lag)",
        "ar": "مزامنة كتابة التشنكات (أغلقها لتقليل اللاق)",
    },
    {
        "key": "network-compression-threshold",
        "type": "number",
        "default": "256",
        "en": "Network Compression Threshold",
        "ar": "عتبة ضغط الشبكة (يفضل 256)",
    },
    {
        "key": "allow-nether",
        "type": "boolean",
        "default": "true",
        "en": "Allow Nether Dimension",
        "ar": "تفعيل عالم النذر",
    },
    {
        "key": "allow-flight",
        "type": "boolean",
        "default": "false",
        "en": "Allow Flight",
        "ar": "السماح بالطيران",
    },
    {
        "key": "enable-command-block",
        "type": "boolean",
        "default": "false",
        "en": "Enable Command Blocks",
        "ar": "تفعيل الكوماند بلوك",
    },
    {
        "key": "enforce-secure-profile",
        "type": "boolean",
        "default": "false",
        "en": "Enforce Secure Chat Profile",
        "ar": "فرض التوقيع الآمن للشات",
    },
    {
        "key": "spawn-protection",
        "type": "number",
        "default": "0",
        "en": "Spawn Protection Radius",
        "ar": "نطاق حماية منطقة الرسبون",
    },
]