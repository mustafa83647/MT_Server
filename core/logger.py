import threading
from datetime import datetime
from collections import deque
from core.config import MAX_LOG_LINES, ANSI_ESCAPE

SOURCE_COLORS = {
    "System": "#0ea5e9",
    "النظام": "#0ea5e9",
    "Storage": "#38bdf8",
    "Security": "#f43f5e",
    "Minecraft": "#10b981",
    "Playit": "#f59e0b",
    "You": "#ec4899",
    "Console": "#ec4899",
    "أنت": "#ec4899",
    "Watchdog": "#ef4444",
    "Backup": "#8b5cf6",
}

DEFAULT_LOG_COLOR = "#94a3b8"


class LoggerManager:
    """Thread-safe structured ring-buffer logger with incremental monotonic IDs."""

    def __init__(self, maxlen: int = MAX_LOG_LINES):
        self.logs: deque[dict] = deque(maxlen=maxlen or 2000)
        self.lock = threading.Lock()
        self._seq: int = 0

    def log(
        self,
        source: str,
        message: str,
        color: str = DEFAULT_LOG_COLOR,
        **kwargs,
    ) -> dict | None:
        """Append a plain-text structured log entry (safe for frontend textContent rendering)."""
        # Gracefully tolerate legacy positional boolean `is_safe` or keyword `is_safe=...`
        if isinstance(color, bool) or not color:
            color = kwargs.get("color", DEFAULT_LOG_COLOR)

        if message is None:
            return None

        raw_text = str(message).replace("\r", "")
        clean_msg = ANSI_ESCAPE.sub("", raw_text).strip()
        if not clean_msg:
            return None

        src_label = str(source or "System").strip() or "System"
        resolved_color = (
            SOURCE_COLORS.get(src_label, DEFAULT_LOG_COLOR)
            if color == DEFAULT_LOG_COLOR
            else str(color)
        )

        with self.lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "ts": datetime.now().strftime("%H:%M:%S"),
                "source": src_label,
                "color": resolved_color,
                "msg": clean_msg,
            }
            self.logs.append(entry)
            return entry

    def get_logs(self, since: int = 0) -> tuple[list[dict], int]:
        """Return (entries_with_id_gt_since, latest_id) in O(N) over bounded deque."""
        try:
            since_id = max(0, int(since))
        except (TypeError, ValueError):
            since_id = 0

        with self.lock:
            if since_id <= 0:
                return list(self.logs), self._seq
            if not self.logs or self._seq <= since_id:
                return [], self._seq
            entries = [entry for entry in self.logs if entry["id"] > since_id]
            return entries, self._seq

    def clear(self) -> int:
        """Clear buffered log entries while preserving monotonic sequence IDs."""
        with self.lock:
            self.logs.clear()
            return self._seq