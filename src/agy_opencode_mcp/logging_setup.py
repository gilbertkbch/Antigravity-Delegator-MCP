"""Rotating, sanitized, disk-bounded file logging for the MCP server and daemons."""

from __future__ import annotations

import datetime as dt
import logging
import logging.handlers
import os
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_LEVEL,
    DEFAULT_LOG_MAX_BYTES,
    DEFAULT_LOG_MAX_TOTAL_BYTES,
    default_log_dir,
)
from .stream.sanitize import sanitize_text
from .util.locks import CrossProcessFileLock, FileLockTimeoutError

SERVER_LOG_FILENAME = "server.log"
DAEMON_LOG_FILENAME = "daemon.log"
_HANDLER_MARKER_ATTR = "_agy_opencode_log_path"
_HANDLER_FILE_ATTR = "_agy_opencode_file_handler"
_ROLLOVER_LOCK_TIMEOUT_S = 5.0
_PROTECTED_BASE_LOG_NAMES = frozenset({SERVER_LOG_FILENAME, DAEMON_LOG_FILENAME})


def _path_key(path: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(path).expanduser().resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


class SanitizingFormatter(logging.Formatter):
    """Formatter that redacts secrets from the fully rendered record (including tracebacks)."""

    def __init__(
        self,
        *args: Any,
        secrets_provider: Callable[[], Iterable[str]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._secrets_provider = secrets_provider

    def _provider_secrets(self) -> list[str]:
        provider = self._secrets_provider
        if provider is None:
            return []
        try:
            return list(provider())
        except Exception:
            return []

    def format(self, record: logging.LogRecord) -> str:
        try:
            record.message = record.getMessage()
            if self.usesTime():
                record.asctime = self.formatTime(record, self.datefmt)
            text = self.formatMessage(record)
            # Format exc_info locally so unsanitized traceback text is never cached on the
            # record where sibling handlers could observe it.
            exc_text = record.exc_text
            if record.exc_info:
                try:
                    exc_text = self.formatException(record.exc_info)
                except Exception:
                    exc_text = record.exc_text
            if exc_text:
                if not text.endswith("\n"):
                    text += "\n"
                text += exc_text
            if record.stack_info:
                if not text.endswith("\n"):
                    text += "\n"
                try:
                    text += self.formatStack(record.stack_info)
                except Exception:
                    pass
        except Exception:
            try:
                text = str(record.getMessage())
            except Exception:
                text = str(record.msg)
        try:
            return sanitize_text(text, self._provider_secrets())
        except Exception:
            return "[log record redacted: sanitization failed]"


def _iter_log_files(log_dir: Path) -> Iterable[tuple[Path, float, int]]:
    try:
        entries = list(log_dir.glob("*.log*"))
    except OSError:
        return []
    result: list[tuple[Path, float, int]] = []
    for candidate in entries:
        name = candidate.name
        if name.endswith(".lock"):
            continue
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            stat_result = candidate.stat()
        except OSError:
            continue
        result.append((candidate, stat_result.st_mtime, stat_result.st_size))
    return result


def enforce_log_dir_cap(
    log_dir: str | Path,
    max_total_bytes: int,
    protect: Iterable[str | Path] = (),
) -> list[Path]:
    """Delete oldest `.log*` files until total size <= `max_total_bytes`.

    Active base logs (`server.log`, `daemon.log`) and any `protect` paths are never deleted,
    although their sizes still count toward the total.
    """
    if max_total_bytes <= 0:
        return []
    directory = Path(log_dir)
    protected = {
        _path_key(directory / name) for name in _PROTECTED_BASE_LOG_NAMES
    }
    for item in protect:
        if item:
            protected.add(_path_key(item))

    files = list(_iter_log_files(directory))
    if not files:
        return []
    total = sum(size for _, _, size in files)
    if total <= max_total_bytes:
        return []
    candidates = sorted(
        (entry for entry in files if _path_key(entry[0]) not in protected),
        key=lambda entry: entry[1],
    )
    deleted: list[Path] = []
    for path, _mtime, size in candidates:
        if total <= max_total_bytes:
            break
        try:
            path.unlink()
        except OSError:
            continue
        total -= size
        deleted.append(path)
    return deleted


class LockedRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """UTF-8 rotating file handler with cross-process rollover locking and a dir-wide size cap."""

    def __init__(
        self,
        filename: str | Path,
        *,
        max_bytes: int,
        backup_count: int,
        max_total_bytes: int,
        formatter: logging.Formatter | None = None,
    ) -> None:
        path = Path(filename).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._configured_dir = path.parent
        self._configured_lock_path = path.parent / f".{path.name}.lock"
        self.max_total_bytes = max(0, int(max_total_bytes))
        super().__init__(
            str(path),
            mode="a",
            maxBytes=max(0, int(max_bytes)),
            backupCount=max(0, int(backup_count)),
            encoding="utf-8",
            delay=True,
        )
        self._log_dir = Path(self.baseFilename).parent
        self._lock_path = self._log_dir / self._configured_lock_path.name
        # Cached byte total of every other `*.log*` file in the directory (refreshed on
        # rollover/enforcement) so the per-record budget check is a cheap `tell()`.
        self._other_bytes: int | None = None
        self._cap_exhausted = False
        self._pending_record_bytes = 0
        if formatter is not None:
            self.setFormatter(formatter)

    def _ensure_stream_open(self) -> None:
        if self.stream is None:
            try:
                self.stream = self._open()
            except OSError:
                self.stream = None

    def _reset_stream(self) -> None:
        try:
            if self.stream is not None:
                self.stream.close()
        except Exception:
            pass
        self.stream = None
        self._ensure_stream_open()

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes > 0:
            try:
                msg = f"{self.format(record)}{self.terminator}"
                self._pending_record_bytes = len(
                    msg.encode(self.encoding or "utf-8", errors="replace")
                )
            except Exception:
                self._pending_record_bytes = 0
            try:
                self.stream.seek(0, 2)
                if self.stream.tell() + self._pending_record_bytes >= self.maxBytes:
                    return 1
            except OSError:
                pass
            return 0
        self._pending_record_bytes = 0
        return 0

    def doRollover(self) -> None:
        lock: CrossProcessFileLock | None = None
        acquired = False
        try:
            try:
                lock = CrossProcessFileLock(
                    self._lock_path, timeout_s=_ROLLOVER_LOCK_TIMEOUT_S
                )
                lock.acquire_sync(timeout_s=_ROLLOVER_LOCK_TIMEOUT_S)
                acquired = True
            except (FileLockTimeoutError, OSError):
                acquired = False

            if not acquired:
                # Another process holds the rollover lock; skip cleanly and retry on a later write.
                self._ensure_stream_open()
                return

            # Another process may already have rotated while we waited for the lock.
            try:
                on_disk_size = os.path.getsize(self.baseFilename)
            except OSError:
                on_disk_size = 0
            if self.maxBytes and (on_disk_size + self._pending_record_bytes) < self.maxBytes:
                self._reset_stream()
                return

            try:
                super().doRollover()
            except (PermissionError, OSError):
                self._ensure_stream_open()
                return

            self._cap_exhausted = False
            if acquired:
                try:
                    self._enforce_total_cap()
                except Exception:
                    pass
        except Exception:
            self._ensure_stream_open()
        finally:
            self._pending_record_bytes = 0
            if acquired and lock is not None:
                try:
                    lock.release_sync()
                except Exception:
                    pass

    def _refresh_other_bytes(self) -> int:
        own = _path_key(self.baseFilename)
        self._other_bytes = sum(
            size for path, _mtime, size in _iter_log_files(self._log_dir) if _path_key(path) != own
        )
        return self._other_bytes

    def _active_bytes(self) -> int:
        stream = self.stream
        if stream is None:
            return 0
        try:
            return int(stream.tell())
        except (OSError, ValueError):
            return 0

    def _over_budget(self) -> bool:
        if self.max_total_bytes <= 0 or self._cap_exhausted:
            return False
        other = self._other_bytes if self._other_bytes is not None else self._refresh_other_bytes()
        return other + self._active_bytes() > self.max_total_bytes

    def _enforce_total_cap(self) -> list[Path]:
        if self.max_total_bytes <= 0:
            return []
        deleted = enforce_log_dir_cap(
            self._log_dir,
            self.max_total_bytes,
            protect=(self.baseFilename,),
        )
        # If only protected active logs remain over the cap, stop rescanning until the next
        # rollover frees space (avoids a directory scan on every record).
        other = self._refresh_other_bytes()
        self._cap_exhausted = other + self._active_bytes() > self.max_total_bytes
        return deleted

    def emit(self, record: logging.LogRecord) -> None:
        # The directory-wide cap is enforced after each rollover (see `doRollover`) and, between
        # rollovers, only when the cached budget check trips, so steady-state logging never pays
        # for a directory scan.
        try:
            super().emit(record)
            if self._over_budget():
                try:
                    self._enforce_total_cap()
                except Exception:
                    pass
        except Exception:
            try:
                self.handleError(record)
            except Exception:
                pass

    def handleError(self, record: logging.LogRecord) -> None:
        # Logging must never crash the MCP server or write tracebacks to stdout.
        del record


def configure_server_logging(
    config: Any,
    *,
    secrets_provider: Callable[[], Iterable[str]] | None = None,
) -> Path:
    """Attach a single sanitized rotating file handler for `server.log` to the server logger."""
    raw_log_dir = getattr(config, "log_dir", None)
    log_dir = (
        Path(raw_log_dir).expanduser() if raw_log_dir is not None else default_log_dir()
    )
    log_path = log_dir / SERVER_LOG_FILENAME

    target_logger = logging.getLogger("agy_opencode_mcp")
    raw_level = getattr(config, "log_level", DEFAULT_LOG_LEVEL)
    level: int = logging.INFO
    if isinstance(raw_level, str):
        candidate = logging.getLevelName(raw_level.upper())
        if isinstance(candidate, int):
            level = candidate
    elif isinstance(raw_level, int) and not isinstance(raw_level, bool):
        level = raw_level
    target_logger.setLevel(level)
    # Never let package records bubble up to root handlers: they could write unsanitized
    # secrets or pollute stdout (the MCP stdio transport).
    target_logger.propagate = False

    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return log_path

    marker = _path_key(log_path)
    # Replace any server-log handler previously attached by us (same or different log_dir) so
    # re-configuration never stacks duplicate file handlers on the package logger.
    for existing in list(target_logger.handlers):
        if getattr(existing, _HANDLER_FILE_ATTR, False):
            target_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    try:
        handler = LockedRotatingFileHandler(
            log_path,
            max_bytes=max(0, int(getattr(config, "log_max_bytes", DEFAULT_LOG_MAX_BYTES))),
            backup_count=max(
                0, int(getattr(config, "log_backup_count", DEFAULT_LOG_BACKUP_COUNT))
            ),
            max_total_bytes=max(
                0, int(getattr(config, "log_max_total_bytes", DEFAULT_LOG_MAX_TOTAL_BYTES))
            ),
            formatter=SanitizingFormatter(
                "%(asctime)s %(levelname)s %(name)s %(message)s",
                secrets_provider=secrets_provider,
            ),
        )
    except OSError:
        return log_path
    setattr(handler, _HANDLER_MARKER_ATTR, marker)
    setattr(handler, _HANDLER_FILE_ATTR, True)
    target_logger.addHandler(handler)
    return log_path


class DaemonLogWriter:
    """Writes sanitized `opencode serve` stderr lines to a rotating `daemon.log`."""

    def __init__(
        self,
        log_dir: str | Path,
        *,
        max_bytes: int,
        backup_count: int,
        max_total_bytes: int,
    ) -> None:
        self._log_dir = Path(log_dir).expanduser()
        self._log_path = self._log_dir / DAEMON_LOG_FILENAME
        self._write_lock = threading.Lock()
        self._closed = False
        self._limits: tuple[int, int, int] = (
            max(0, int(max_bytes)),
            max(0, int(backup_count)),
            max(0, int(max_total_bytes)),
        )
        self._handler: LockedRotatingFileHandler | None = None
        try:
            self._handler = LockedRotatingFileHandler(
                self._log_path,
                max_bytes=self._limits[0],
                backup_count=self._limits[1],
                max_total_bytes=self._limits[2],
                formatter=logging.Formatter("%(message)s"),
            )
        except OSError:
            self._handler = None

    @staticmethod
    def limits_from_config(config: Any) -> tuple[int, int, int]:
        """Return the normalized `(max_bytes, backup_count, max_total_bytes)` for `config`."""
        return (
            max(0, int(getattr(config, "log_max_bytes", DEFAULT_LOG_MAX_BYTES))),
            max(0, int(getattr(config, "log_backup_count", DEFAULT_LOG_BACKUP_COUNT))),
            max(
                0, int(getattr(config, "log_max_total_bytes", DEFAULT_LOG_MAX_TOTAL_BYTES))
            ),
        )

    @classmethod
    def from_config(cls, config: Any) -> "DaemonLogWriter":
        max_bytes, backup_count, max_total_bytes = cls.limits_from_config(config)
        return cls(
            Path(getattr(config, "log_dir")).expanduser(),
            max_bytes=max_bytes,
            backup_count=backup_count,
            max_total_bytes=max_total_bytes,
        )

    @property
    def limits(self) -> tuple[int, int, int]:
        return self._limits

    @property
    def log_path(self) -> Path:
        return self._log_path

    @property
    def closed(self) -> bool:
        return self._closed

    def write_line(
        self,
        line: str,
        *,
        pid: int | None,
        canonical_root: str | Path | None,
        secrets: Iterable[str] = (),
    ) -> None:
        try:
            handler = self._handler
            if handler is None or self._closed:
                return
            raw_line = str(line).rstrip("\r\n")
            timestamp = dt.datetime.now(dt.timezone.utc).isoformat()
            pid_text = str(pid) if pid is not None else "-"
            root_text = str(canonical_root) if canonical_root is not None else "-"
            combined = f"{timestamp} pid={pid_text} root={root_text} {raw_line}"
            sanitized = sanitize_text(combined, secrets)
            record = logging.LogRecord(
                name="agy_opencode_mcp.daemon",
                level=logging.INFO,
                pathname=__file__,
                lineno=0,
                msg=sanitized,
                args=(),
                exc_info=None,
            )
            with self._write_lock:
                handler.emit(record)
        except Exception:
            return

    def close(self) -> None:
        self._closed = True
        handler = self._handler
        self._handler = None
        if handler is not None:
            try:
                handler.close()
            except Exception:
                pass


_daemon_writers: dict[str, DaemonLogWriter] = {}
_daemon_writers_lock = threading.Lock()


def get_daemon_log_writer(config: Any) -> DaemonLogWriter | None:
    """Return the process-wide cached `DaemonLogWriter` keyed by resolved `log_dir`.

    A cached writer whose rotation/cap limits differ from `config` is closed and replaced.
    """
    raw_log_dir = getattr(config, "log_dir", None)
    if raw_log_dir is None:
        return None
    try:
        key = _path_key(raw_log_dir)
        wanted_limits = DaemonLogWriter.limits_from_config(config)
    except Exception:
        return None
    with _daemon_writers_lock:
        existing = _daemon_writers.get(key)
        if existing is not None and not existing.closed:
            if existing.limits == wanted_limits:
                return existing
            existing.close()
        try:
            writer = DaemonLogWriter.from_config(config)
        except Exception:
            return None
        _daemon_writers[key] = writer
        return writer
