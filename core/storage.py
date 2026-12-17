import os
import time
import shutil
import tempfile
import threading
from core.config import DATA_DIR, APP_DIR

EXCLUDED_DIRS = frozenset(
    {
        "world",
        "backups",
        "mods",
        "crash-reports",
        "logs",
        ".cache",
    }
)

SYMLINKED_DIRS = (
    "world",
    "mods",
    "crash-reports",
    "logs",
)

RUNTIME_ONLY_NAMES = frozenset(
    {
        "libraries",
        "versions",
        ".fabric",
        "fabric-installer.jar",
        "fabric-server-launch.jar",
        "fabric-server-launcher.properties",
        "server.jar",
        "eula.txt",
    }
)


def _is_temp_or_internal_name(name: str) -> bool:
    """Return True for transient atomic-write or secret probe files."""
    if not name:
        return True
    return (
        name == ".panel_secret"
        or name.startswith(".write_probe_")
        or name.endswith(".tmp")
        or ".tmp." in name
    )


def _norm_rel(rel_path: str) -> str:
    return rel_path.replace("\\", "/").strip("/")


def _atomic_copy_file(src_path: str, dst_path: str) -> os.stat_result:
    """Atomically copy src_path to dst_path via same-directory temp file + os.replace."""
    dst_dir = os.path.dirname(dst_path)
    os.makedirs(dst_dir, exist_ok=True)
    src_stat = os.stat(src_path)

    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(dst_path)}.",
        suffix=".tmp",
        dir=dst_dir,
    )
    try:
        with os.fdopen(fd, "wb") as out_fh, open(src_path, "rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh, length=256 * 1024)
            out_fh.flush()
            try:
                os.fsync(out_fh.fileno())
            except OSError:
                pass

        try:
            os.utime(tmp_path, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
        except OSError:
            try:
                shutil.copystat(src_path, tmp_path)
            except OSError:
                pass

        os.replace(tmp_path, dst_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise

    return src_stat


class EnterpriseStorageManager:
    """
    Thread-safe guarded RAM/Disk diff-sync storage manager.
    - Heavy directories (world, mods, crash-reports, logs) stay on persistent DATA_DIR
      and are symlinked into APP_DIR; backups and .cache are skipped cleanly.
    - Config directories (e.g. config/) and server config files run physically in fast
      APP_DIR (satisfying WorldEdit canonical-path checks) and diff-sync atomically.
    - dehydrate_to_disk() is strictly guarded by _hydrated and RLock so an unhydrated
      APP_DIR can never wipe persistent storage.
    """

    def __init__(self, logger, data_dir: str = DATA_DIR, app_dir: str = APP_DIR):
        self.logger = logger
        self.data_dir = os.path.abspath(data_dir)
        self.app_dir = os.path.abspath(app_dir)
        self.data_config = os.path.join(self.data_dir, "config")
        self.app_config = os.path.join(self.app_dir, "config")
        self._lock = threading.RLock()
        self._hydrated: bool = False
        self._last_synced_meta: dict[str, tuple[int, int]] = {}
        self._last_synced_dirs: set[str] = set()

    @property
    def is_hydrated(self) -> bool:
        with self._lock:
            return self._hydrated

    def ensure_symlinks(self) -> None:
        """Ensure heavy runtime folders in APP_DIR link directly to persistent DATA_DIR."""
        with self._lock:
            os.makedirs(self.data_dir, exist_ok=True)
            os.makedirs(self.app_dir, exist_ok=True)
            for name in ("world", "backups", "mods", "crash-reports", "logs"):
                os.makedirs(os.path.join(self.data_dir, name), exist_ok=True)

            for name in SYMLINKED_DIRS:
                src = os.path.join(self.data_dir, name)
                dst = os.path.join(self.app_dir, name)
                try:
                    if os.path.islink(dst):
                        if os.path.realpath(dst) == os.path.realpath(src):
                            continue
                        os.unlink(dst)
                    elif os.path.isdir(dst):
                        # Migrate any stray files before replacing directory with symlink
                        for entry in os.listdir(dst):
                            s_item = os.path.join(dst, entry)
                            d_item = os.path.join(src, entry)
                            if not os.path.exists(d_item):
                                shutil.move(s_item, d_item)
                        shutil.rmtree(dst)
                    elif os.path.exists(dst):
                        os.remove(dst)

                    os.symlink(src, dst)
                except OSError as exc:
                    self.logger.log(
                        "Storage",
                        f"Warning linking {name} to persistent storage: {exc}",
                    )

    def _should_skip_entry(self, rel_dir: str, name: str) -> bool:
        if _is_temp_or_internal_name(name):
            return True
        if rel_dir in ("", "."):
            if name in EXCLUDED_DIRS or name in RUNTIME_ONLY_NAMES:
                return True
        return False

    def hydrate_to_ram(self) -> bool:
        """
        Hydrate configs and server metadata from persistent DATA_DIR into fast APP_DIR,
        establishing symlinks for heavy directories and arming the _hydrated guard.
        """
        with self._lock:
            self.logger.log(
                "Storage",
                "Hydrating server configs from persistent storage to fast runtime directory...",
            )
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                os.makedirs(self.app_dir, exist_ok=True)
                os.makedirs(self.data_config, exist_ok=True)

                self.ensure_symlinks()

                # Ensure APP_DIR/config is always a physical directory (not a symlink)
                if os.path.islink(self.app_config):
                    os.unlink(self.app_config)
                elif os.path.isfile(self.app_config):
                    os.remove(self.app_config)
                os.makedirs(self.app_config, exist_ok=True)

                new_meta: dict[str, tuple[int, int]] = {}
                new_dirs: set[str] = {"config"}
                copied_count = 0
                skipped_count = 0

                for root, dirs, files in os.walk(self.data_dir, followlinks=False):
                    rel_root = os.path.relpath(root, self.data_dir)
                    if rel_root == ".":
                        rel_root = ""

                    # Filter directories in-place so os.walk never enters excluded heavy dirs
                    kept_dirs = []
                    for d in dirs:
                        if self._should_skip_entry(rel_root, d):
                            continue
                        src_d = os.path.join(root, d)
                        if os.path.islink(src_d):
                            continue
                        kept_dirs.append(d)
                    dirs[:] = kept_dirs

                    for d in dirs:
                        rel_d = _norm_rel(os.path.join(rel_root, d))
                        dst_d = os.path.join(self.app_dir, rel_d)
                        if os.path.islink(dst_d) or os.path.isfile(dst_d):
                            os.unlink(dst_d)
                        os.makedirs(dst_d, exist_ok=True)
                        new_dirs.add(rel_d)

                    for fname in files:
                        if self._should_skip_entry(rel_root, fname):
                            continue
                        src_f = os.path.join(root, fname)
                        if os.path.islink(src_f):
                            continue
                        rel_f = _norm_rel(os.path.join(rel_root, fname))
                        dst_f = os.path.join(self.app_dir, rel_f)

                        try:
                            src_stat = os.stat(src_f)
                        except FileNotFoundError:
                            continue

                        if os.path.islink(dst_f):
                            os.unlink(dst_f)
                        elif os.path.isdir(dst_f):
                            shutil.rmtree(dst_f)

                        unchanged = False
                        if os.path.isfile(dst_f):
                            try:
                                dst_stat = os.stat(dst_f)
                                if (
                                    dst_stat.st_size == src_stat.st_size
                                    and abs(src_stat.st_mtime - dst_stat.st_mtime) < 0.01
                                ):
                                    unchanged = True
                            except OSError:
                                unchanged = False

                        if unchanged:
                            skipped_count += 1
                        else:
                            _atomic_copy_file(src_f, dst_f)
                            copied_count += 1

                        try:
                            final_dst_stat = os.stat(dst_f)
                            new_meta[rel_f] = (
                                final_dst_stat.st_mtime_ns,
                                final_dst_stat.st_size,
                            )
                        except OSError:
                            new_meta[rel_f] = (src_stat.st_mtime_ns, src_stat.st_size)

                # Prune stale config files/dirs in APP_DIR that no longer exist in DATA_DIR
                for root, dirs, files in os.walk(self.app_dir, followlinks=False):
                    rel_root = os.path.relpath(root, self.app_dir)
                    if rel_root == ".":
                        rel_root = ""

                    kept_dirs = []
                    for d in dirs:
                        if self._should_skip_entry(rel_root, d):
                            continue
                        dst_d = os.path.join(root, d)
                        if os.path.islink(dst_d):
                            continue
                        rel_d = _norm_rel(os.path.join(rel_root, d))
                        if rel_d != "config" and rel_d not in new_dirs:
                            shutil.rmtree(dst_d, ignore_errors=True)
                        else:
                            kept_dirs.append(d)
                    dirs[:] = kept_dirs

                    for fname in files:
                        if self._should_skip_entry(rel_root, fname):
                            continue
                        dst_f = os.path.join(root, fname)
                        if os.path.islink(dst_f):
                            continue
                        rel_f = _norm_rel(os.path.join(rel_root, fname))
                        if rel_f not in new_meta:
                            try:
                                os.remove(dst_f)
                            except OSError:
                                pass

                self._last_synced_meta = new_meta
                self._last_synced_dirs = new_dirs
                self._hydrated = True
                self.logger.log(
                    "Storage",
                    f"Hydration complete ({copied_count} synced, {skipped_count} unchanged).",
                )
                return True
            except Exception as exc:
                self.logger.log("Storage", f"Hydration error: {exc}")
                return False

    def dehydrate_to_disk(self) -> bool:
        """
        Guarded mtime+size diff-sync from APP_DIR back to persistent DATA_DIR.
        Safe no-op until hydrate_to_ram() has succeeded at least once.
        """
        with self._lock:
            if not self._hydrated:
                return False
            if not os.path.isdir(self.app_dir):
                return False

            try:
                os.makedirs(self.data_dir, exist_ok=True)
                os.makedirs(self.data_config, exist_ok=True)

                seen_files: dict[str, tuple[int, int]] = {}
                seen_dirs: set[str] = {"config"}

                for root, dirs, files in os.walk(self.app_dir, followlinks=False):
                    rel_root = os.path.relpath(root, self.app_dir)
                    if rel_root == ".":
                        rel_root = ""

                    kept_dirs = []
                    for d in dirs:
                        if self._should_skip_entry(rel_root, d):
                            continue
                        src_d = os.path.join(root, d)
                        if os.path.islink(src_d):
                            continue
                        kept_dirs.append(d)
                    dirs[:] = kept_dirs

                    for d in dirs:
                        rel_d = _norm_rel(os.path.join(rel_root, d))
                        dst_d = os.path.join(self.data_dir, rel_d)
                        if os.path.islink(dst_d) or os.path.isfile(dst_d):
                            os.unlink(dst_d)
                        os.makedirs(dst_d, exist_ok=True)
                        seen_dirs.add(rel_d)

                    for fname in files:
                        if self._should_skip_entry(rel_root, fname):
                            continue
                        src_f = os.path.join(root, fname)
                        if os.path.islink(src_f):
                            continue
                        rel_f = _norm_rel(os.path.join(rel_root, fname))
                        dst_f = os.path.join(self.data_dir, rel_f)

                        try:
                            src_stat = os.stat(src_f)
                        except FileNotFoundError:
                            continue

                        unchanged = False
                        if os.path.isfile(dst_f) and not os.path.islink(dst_f):
                            try:
                                dst_stat = os.stat(dst_f)
                                if dst_stat.st_size == src_stat.st_size:
                                    cached = self._last_synced_meta.get(rel_f)
                                    if cached == (src_stat.st_mtime_ns, src_stat.st_size):
                                        unchanged = True
                                    elif (
                                        cached is None
                                        and abs(src_stat.st_mtime - dst_stat.st_mtime) < 0.01
                                    ):
                                        unchanged = True
                            except OSError:
                                unchanged = False

                        if not unchanged:
                            if os.path.islink(dst_f):
                                os.unlink(dst_f)
                            elif os.path.isdir(dst_f):
                                shutil.rmtree(dst_f)
                            _atomic_copy_file(src_f, dst_f)

                        seen_files[rel_f] = (src_stat.st_mtime_ns, src_stat.st_size)

                # Remove deleted config files/directories only when _hydrated is True
                if self._hydrated:
                    deleted_files = set(self._last_synced_meta.keys()) - set(
                        seen_files.keys()
                    )
                    for rel_f in deleted_files:
                        top_seg = rel_f.split("/", 1)[0]
                        if top_seg in EXCLUDED_DIRS or top_seg in RUNTIME_ONLY_NAMES:
                            continue
                        dst_f = os.path.join(self.data_dir, rel_f)
                        app_f = os.path.join(self.app_dir, rel_f)
                        if not os.path.exists(app_f) and os.path.isfile(dst_f) and not os.path.islink(dst_f):
                            try:
                                os.remove(dst_f)
                            except OSError:
                                pass

                    deleted_dirs = sorted(
                        self._last_synced_dirs - seen_dirs,
                        key=len,
                        reverse=True,
                    )
                    for rel_d in deleted_dirs:
                        if not rel_d or rel_d == "config":
                            continue
                        top_seg = rel_d.split("/", 1)[0]
                        if top_seg in EXCLUDED_DIRS or top_seg in RUNTIME_ONLY_NAMES:
                            continue
                        dst_d = os.path.join(self.data_dir, rel_d)
                        app_d = os.path.join(self.app_dir, rel_d)
                        if not os.path.exists(app_d) and os.path.isdir(dst_d) and not os.path.islink(dst_d):
                            shutil.rmtree(dst_d, ignore_errors=True)

                self._last_synced_meta = seen_files
                self._last_synced_dirs = seen_dirs
                return True
            except Exception as exc:
                self.logger.log("Storage", f"Diff-sync to disk warning: {exc}")
                return False

    def sync_path_to_ram(self, data_target_path: str) -> None:
        """Immediately mirror a single updated DATA_DIR config file into APP_DIR."""
        with self._lock:
            abs_target = os.path.abspath(data_target_path)
            try:
                rel = os.path.relpath(abs_target, self.data_dir)
            except ValueError:
                return
            if rel.startswith("..") or rel == ".":
                return

            norm_rel = _norm_rel(rel)
            top_seg = norm_rel.split("/", 1)[0]
            if (
                top_seg in EXCLUDED_DIRS
                or top_seg in RUNTIME_ONLY_NAMES
                or _is_temp_or_internal_name(os.path.basename(norm_rel))
            ):
                return

            if not os.path.isfile(abs_target) or os.path.islink(abs_target):
                return

            dst_path = os.path.join(self.app_dir, norm_rel)
            try:
                _atomic_copy_file(abs_target, dst_path)
                dst_stat = os.stat(dst_path)
                self._last_synced_meta[norm_rel] = (
                    dst_stat.st_mtime_ns,
                    dst_stat.st_size,
                )
                parent_rel = _norm_rel(os.path.dirname(norm_rel))
                while parent_rel and parent_rel != ".":
                    self._last_synced_dirs.add(parent_rel)
                    parent_rel = _norm_rel(os.path.dirname(parent_rel))
            except OSError:
                pass

    def remove_path_from_ram(self, data_target_path: str) -> None:
        """Mirror a file/directory deletion from DATA_DIR into APP_DIR."""
        with self._lock:
            abs_target = os.path.abspath(data_target_path)
            try:
                rel = os.path.relpath(abs_target, self.data_dir)
            except ValueError:
                return
            if rel.startswith("..") or rel == ".":
                return

            norm_rel = _norm_rel(rel)
            top_seg = norm_rel.split("/", 1)[0]
            if top_seg in EXCLUDED_DIRS or top_seg in RUNTIME_ONLY_NAMES:
                return

            app_target = os.path.join(self.app_dir, norm_rel)
            try:
                if os.path.islink(app_target) or os.path.isfile(app_target):
                    os.remove(app_target)
                elif os.path.isdir(app_target):
                    shutil.rmtree(app_target, ignore_errors=True)
            except OSError:
                pass

            self._last_synced_meta.pop(norm_rel, None)
            prefix = f"{norm_rel}/"
            for key in [k for k in self._last_synced_meta if k.startswith(prefix)]:
                self._last_synced_meta.pop(key, None)
            self._last_synced_dirs.discard(norm_rel)
            for d_key in [d for d in self._last_synced_dirs if d.startswith(prefix)]:
                self._last_synced_dirs.discard(d_key)

    def wake_up_world(self, max_files: int = 250, max_seconds: float = 3.0) -> int:
        """
        Fast bounded metadata stat pass over world files to warm FUSE/cloud directory caches
        without blocking boot on large multi-gigabyte worlds.
        """
        world_path = os.path.join(self.data_dir, "world")
        if not os.path.isdir(world_path):
            return 0

        self.logger.log("Storage", "Warming up world storage metadata cache...")
        deadline = time.monotonic() + max(0.2, float(max_seconds))
        touched = 0

        # Prioritize essential root world metadata files first
        for priority_name in ("level.dat", "level.dat_old", "uid.dat"):
            p_file = os.path.join(world_path, priority_name)
            try:
                if os.path.isfile(p_file):
                    os.stat(p_file)
                    touched += 1
            except OSError:
                pass

        stack = [world_path]
        while stack and touched < max_files and time.monotonic() < deadline:
            current_dir = stack.pop()
            try:
                with os.scandir(current_dir) as it:
                    for entry in it:
                        if touched >= max_files or time.monotonic() >= deadline:
                            break
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            else:
                                entry.stat(follow_symlinks=False)
                                touched += 1
                        except OSError:
                            continue
            except OSError:
                continue

        return touched