import os
import hmac
import time
import socket
import secrets
import threading
import ipaddress
from urllib.parse import urlparse
from flask import request, session
from core.config import PANEL_PASS

PROTECTED_TOP_LEVEL_NAMES = frozenset(
    {
        "world",
        "mods",
        "backups",
        "config",
        "crash-reports",
    }
)


def get_client_ip(req=None) -> str:
    """Extract real client IP respecting Werkzeug ProxyFix and X-Forwarded-For."""
    active_req = req or request
    remote_addr = (getattr(active_req, "remote_addr", None) or "").strip()
    xff = (active_req.headers.get("X-Forwarded-For") or "").strip()

    # When ProxyFix(x_for=1) is active, remote_addr already reflects the trusted client hop.
    # If remote_addr is missing or local loopback while X-Forwarded-For is set, parse the hop safely.
    if xff and (not remote_addr or remote_addr in ("127.0.0.1", "::1", "localhost")):
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]

    if remote_addr:
        return remote_addr

    real_ip = (active_req.headers.get("X-Real-IP") or "").strip()
    return real_ip or "127.0.0.1"


def verify_password(candidate: str | None, expected: str | None = None) -> bool:
    """Constant-time UTF-8 safe password comparison via hmac.compare_digest."""
    if candidate is None:
        return False
    target = PANEL_PASS if expected is None else expected
    if not isinstance(target, str) or not isinstance(candidate, str):
        return False
    return hmac.compare_digest(
        candidate.encode("utf-8"),
        target.encode("utf-8"),
    )


def get_csrf_token() -> str:
    """Retrieve or generate a 32-byte hex CSRF token bound to the user's session."""
    token = session.get("_csrf_token")
    if not isinstance(token, str) or len(token) < 64:
        token = secrets.token_hex(32)
        session["_csrf_token"] = token
    return token


def verify_csrf_token(provided_token: str | None = None) -> bool:
    """Verify CSRF token against session['_csrf_token'] using constant-time digest check."""
    expected = session.get("_csrf_token")
    if not isinstance(expected, str) or len(expected) < 32:
        return False

    candidate = provided_token
    if candidate is None:
        candidate = (
            request.headers.get("X-CSRF-Token")
            or request.headers.get("X-CSRFToken")
            or request.form.get("_csrf_token")
        )
        if candidate is None and request.is_json:
            payload = request.get_json(silent=True)
            if isinstance(payload, dict):
                raw_json_token = payload.get("_csrf_token")
                if isinstance(raw_json_token, str):
                    candidate = raw_json_token

    if not isinstance(candidate, str) or not candidate.strip():
        return False

    return hmac.compare_digest(
        expected.encode("utf-8"),
        candidate.strip().encode("utf-8"),
    )


def sanitize_path(base_dir: str, user_path: str, allow_root: bool = False) -> str:
    """
    Resolve and validate user_path inside base_dir.
    Rejects null bytes, absolute paths, Windows drive prefixes, symlink escapes,
    and base_dir itself unless allow_root=True.
    """
    if not isinstance(base_dir, str) or not base_dir:
        raise PermissionError("Invalid base directory")
    if not isinstance(user_path, str):
        raise PermissionError("Invalid user path")

    if "\x00" in base_dir or "\x00" in user_path:
        raise PermissionError("Null byte injection rejected")

    cleaned = user_path.strip()
    if not cleaned or cleaned == ".":
        if allow_root:
            return os.path.realpath(base_dir)
        raise PermissionError("Root path access is not allowed")

    # Reject POSIX/Windows absolute paths and drive-letter paths
    if (
        os.path.isabs(cleaned)
        or cleaned.startswith(("/", "\\"))
        or (len(cleaned) >= 2 and cleaned[1] == ":")
    ):
        raise PermissionError("Absolute paths are not permitted")

    real_base = os.path.realpath(base_dir)
    real_target = os.path.realpath(os.path.join(real_base, cleaned))

    try:
        common = os.path.commonpath([real_base, real_target])
    except ValueError as exc:
        raise PermissionError("Cross-mount path escape rejected") from exc

    if common != real_base:
        raise PermissionError("Path traversal or symlink escape rejected")

    if not allow_root and real_target == real_base:
        raise PermissionError("Root directory access is not permitted")

    return real_target


def is_protected_path(base_dir: str, target_path: str) -> bool:
    """
    Return True if target_path refers to base_dir itself or any top-level
    protected directory (world, mods, backups, config, crash-reports).
    """
    if not base_dir or not target_path:
        return True

    abs_base = os.path.normpath(os.path.abspath(base_dir))
    abs_target = os.path.normpath(os.path.abspath(target_path))
    real_base = os.path.realpath(base_dir)
    real_target = os.path.realpath(target_path)

    if abs_target == abs_base or real_target == real_base:
        return True

    for name in PROTECTED_TOP_LEVEL_NAMES:
        prot_abs = os.path.normpath(os.path.join(abs_base, name))
        prot_real = os.path.realpath(os.path.join(real_base, name))
        if abs_target == prot_abs or real_target == prot_real:
            return True

    return False


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Check whether an IPv4/IPv6 address is non-public or unsafe for outbound downloads."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True

    return (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_download_url(url: str) -> str:
    """
    Validate an external download URL against SSRF attacks.
    Enforces http/https schemes, valid hostname/port, and verifies all DNS-resolved
    IP addresses are globally routable public IPs.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Download URL cannot be empty")

    cleaned_url = url.strip()
    if len(cleaned_url) > 2048 or any(ch in cleaned_url for ch in ("\r", "\n", "\x00")):
        raise ValueError("Malformed download URL")

    parsed = urlparse(cleaned_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http and https URLs are permitted")

    if parsed.username or parsed.password:
        raise ValueError("Embedded credentials in URLs are not permitted")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("URL must contain a valid hostname")

    if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise ValueError("Local or internal hostnames are blocked")

    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("Invalid port in URL") from exc

    if not (1 <= port <= 65535):
        raise ValueError("Port out of valid range")

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"DNS resolution failed for host '{hostname}'") from exc

    if not addr_infos:
        raise ValueError(f"No DNS records found for host '{hostname}'")

    for info in addr_infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(f"Invalid resolved IP address: {raw_ip}") from exc

        if _is_disallowed_ip(ip_obj):
            raise ValueError(
                f"SSRF protection blocked non-public destination IP ({raw_ip})"
            )

    return cleaned_url


class SecurityManager:
    """Thread-safe login rate limiter and security utility facade."""

    def __init__(
        self,
        max_attempts: int = 5,
        lockout_time: int = 900,
        window_time: int = 900,
        max_tracked_ips: int = 4096,
    ):
        self.MAX_ATTEMPTS = max_attempts
        self.LOCKOUT_TIME = lockout_time
        self.WINDOW_TIME = window_time
        self.MAX_TRACKED_IPS = max_tracked_ips
        self._records: dict[str, dict[str, float | int]] = {}
        self._lock = threading.Lock()

    def _prune_stale_locked(self, now: float) -> None:
        stale_ips = [
            ip
            for ip, rec in self._records.items()
            if rec["lockout_until"] <= now
            and (now - rec["updated_at"]) > self.WINDOW_TIME
        ]
        for ip in stale_ips:
            self._records.pop(ip, None)

        if len(self._records) > self.MAX_TRACKED_IPS:
            sorted_ips = sorted(
                self._records.items(), key=lambda kv: float(kv[1]["updated_at"])
            )
            excess = len(self._records) - self.MAX_TRACKED_IPS
            for ip, _ in sorted_ips[:excess]:
                self._records.pop(ip, None)

    def get_lockout_remaining(self, ip: str | None = None) -> int:
        """Return remaining lockout seconds for IP (0 if allowed)."""
        client_ip = (ip or get_client_ip()).strip() or "127.0.0.1"
        now = time.time()
        with self._lock:
            self._prune_stale_locked(now)
            rec = self._records.get(client_ip)
            if not rec:
                return 0
            lockout_until = float(rec["lockout_until"])
            if lockout_until > now:
                return max(1, int(lockout_until - now))
            if int(rec["attempts"]) >= self.MAX_ATTEMPTS:
                self._records.pop(client_ip, None)
            return 0

    def check_ip(self, ip: str | None = None) -> tuple[bool, str]:
        """Check if client IP is permitted to attempt login."""
        remaining_sec = self.get_lockout_remaining(ip)
        if remaining_sec > 0:
            minutes = max(1, (remaining_sec + 59) // 60)
            msg = (
                f"Too many failed attempts. Try again in {minutes} min. / "
                f"تم حظر المحاولات مؤقتاً لدواعي أمنية. حاول بعد {minutes} دقيقة."
            )
            return False, msg
        return True, ""

    def register_failure(self, ip: str | None = None) -> int:
        """Record a failed login attempt and return lockout seconds if triggered."""
        client_ip = (ip or get_client_ip()).strip() or "127.0.0.1"
        now = time.time()
        with self._lock:
            self._prune_stale_locked(now)
            rec = self._records.get(client_ip)
            if rec and (now - float(rec["updated_at"])) <= self.WINDOW_TIME:
                attempts = int(rec["attempts"]) + 1
            else:
                attempts = 1

            lockout_until = (
                now + self.LOCKOUT_TIME if attempts >= self.MAX_ATTEMPTS else 0.0
            )
            self._records[client_ip] = {
                "attempts": attempts,
                "updated_at": now,
                "lockout_until": lockout_until,
            }
            return max(0, int(lockout_until - now)) if lockout_until > now else 0

    def register_success(self, ip: str | None = None) -> None:
        """Clear failed login attempts for an IP upon successful login."""
        client_ip = (ip or get_client_ip()).strip() or "127.0.0.1"
        with self._lock:
            self._records.pop(client_ip, None)

    @staticmethod
    def get_client_ip(req=None) -> str:
        return get_client_ip(req)

    @staticmethod
    def verify_password(candidate: str | None, expected: str | None = None) -> bool:
        return verify_password(candidate, expected)

    @staticmethod
    def sanitize_path(base_dir: str, user_path: str, allow_root: bool = False) -> str:
        return sanitize_path(base_dir, user_path, allow_root=allow_root)

    @staticmethod
    def is_protected_path(base_dir: str, target_path: str) -> bool:
        return is_protected_path(base_dir, target_path)

    @staticmethod
    def validate_download_url(url: str) -> str:
        return validate_download_url(url)

    @staticmethod
    def get_csrf_token() -> str:
        return get_csrf_token()

    @staticmethod
    def verify_csrf_token(provided_token: str | None = None) -> bool:
        return verify_csrf_token(provided_token)