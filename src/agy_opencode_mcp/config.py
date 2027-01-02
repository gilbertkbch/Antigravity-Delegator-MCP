"""Environment-backed runtime configuration for the delegation MCP server."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from .harness.runtime import default_managed_opencode_dir
from .patcher.interfaces import (
    DEFAULT_MCP_GITHUB_REPO,
    DEFAULT_OPENCODE_REGISTRY_URL,
    get_supported_opencode_version,
)
from .patcher.service import default_update_cache_file
from .settings import default_settings_file
from .state import default_runtime_dir, default_state_file


DEFAULT_PROVIDER = "opencode"
DEFAULT_MODEL = "deepseek-v4.1-flash-free"
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_MAX_BYTES = 5_242_880
DEFAULT_LOG_BACKUP_COUNT = 3
DEFAULT_LOG_MAX_TOTAL_BYTES = 41_943_040
DEFAULT_ARCHIVE_MAX_TOTAL_BYTES = 104_857_600
DEFAULT_ARCHIVE_MAX_AGE_DAYS = 30
DEFAULT_ARCHIVE_MAX_TOOL_OUTPUT_CHARS = 50_000
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def default_managed_runtime_dir() -> Path:
    """Return the managed runtime root for this MCP (venv, managed OpenCode, logs)."""
    return Path.home() / ".gemini" / "runtime" / "antigravity-delegation-mcp"


def default_runtime_venv_dir() -> Path:
    """Return the default managed runtime virtual environment directory."""
    raw = _env_value("DELEGATION_RUNTIME_VENV_DIR")
    if raw is not None:
        return Path(raw).expanduser()
    return default_managed_runtime_dir() / "venv"


def default_log_dir() -> Path:
    """Return the default directory for rotated, sanitized runtime log files."""
    raw = _env_value("DELEGATION_LOG_DIR")
    if raw is not None:
        return Path(raw).expanduser()
    return default_managed_runtime_dir() / "logs"

_NumberT = TypeVar("_NumberT", int, float)


def _env_value(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def _env_number(name: str, default: _NumberT, cast: Callable[[str], _NumberT]) -> _NumberT:
    raw = _env_value(name)
    if raw is None:
        return default
    try:
        return cast(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_value(name)
    if raw is None:
        return default
    return raw.lower() in _TRUTHY_VALUES


def _env_csv_tuple(name: str) -> tuple[str, ...]:
    raw = _env_value(name)
    if raw is None:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Immutable configuration resolved from environment variables."""

    opencode_bin: str | None
    opencode_port: int
    opencode_hostname: str
    auto_serve: bool
    default_provider: str
    default_model: str
    max_output_chars: int
    max_output_chars_ceiling: int
    wall_clock_s: int
    wall_clock_s_ceiling: int
    archive_dir: str
    default_directory: Path
    pid_file: Path
    state_file: Path
    worker_shell: str = "auto"
    governor_enabled: bool = True
    soft_deadline_fraction: float = 0.8
    wrapup_reserve_s: int = 90
    runtime_dir: Path = field(default_factory=default_runtime_dir)
    max_daemons: int = 8
    daemon_idle_ttl_s: int = 1800
    max_concurrent_workers: int = 8
    verify_allow_shell: bool = False
    verify_allowed_commands: tuple[str, ...] = ()
    verify_env_passthrough: tuple[str, ...] = ()
    auto_approve: bool = False
    mcp_github_repo: str = DEFAULT_MCP_GITHUB_REPO
    opencode_registry_url: str = DEFAULT_OPENCODE_REGISTRY_URL
    supported_opencode_version: str = field(
        default_factory=get_supported_opencode_version
    )
    auto_check_updates: bool = True
    update_check_interval_s: int = 86400
    update_cache_file: Path = field(default_factory=default_update_cache_file)
    settings_file: Path = field(default_factory=default_settings_file)
    managed_opencode_dir: Path = field(default_factory=default_managed_opencode_dir)
    runtime_venv_dir: Path = field(default_factory=default_runtime_venv_dir)
    log_dir: Path = field(default_factory=default_log_dir)
    log_level: str = DEFAULT_LOG_LEVEL
    log_max_bytes: int = DEFAULT_LOG_MAX_BYTES
    log_backup_count: int = DEFAULT_LOG_BACKUP_COUNT
    log_max_total_bytes: int = DEFAULT_LOG_MAX_TOTAL_BYTES
    archive_max_total_bytes: int = DEFAULT_ARCHIVE_MAX_TOTAL_BYTES
    archive_max_age_days: int = DEFAULT_ARCHIVE_MAX_AGE_DAYS
    archive_max_tool_output_chars: int = DEFAULT_ARCHIVE_MAX_TOOL_OUTPUT_CHARS

    @classmethod
    def from_env(cls, default_directory: Path | None = None) -> "ServerConfig":
        """Build configuration from process environment variables."""
        root = (default_directory or Path.cwd()).resolve()
        pid_dir = Path(os.environ.get("DELEGATION_PID_DIR", str(root)))
        state_raw = (
            os.environ.get("DELEGATION_STATE_FILE")
            or os.environ.get("DELEGATION_DELEGATOR_STATE_FILE")
            or os.environ.get("OPENCODE_DELEGATOR_STATE_FILE")
        )
        state_file = (
            Path(state_raw).expanduser()
            if state_raw
            else default_state_file()
        )
        runtime_raw = _env_value("DELEGATION_RUNTIME_DIR")
        runtime_dir = Path(runtime_raw).expanduser() if runtime_raw else default_runtime_dir()
        max_daemons = max(1, _env_number("DELEGATION_MAX_DAEMONS", 8, int))
        daemon_idle_ttl_s = _env_number("DELEGATION_DAEMON_IDLE_TTL_S", 1800, int)
        max_concurrent_workers = max(1, _env_number("DELEGATION_MAX_CONCURRENT_WORKERS", 8, int))
        update_cache_raw = _env_value("DELEGATION_UPDATE_CACHE_FILE")
        update_cache_file = (
            Path(update_cache_raw).expanduser()
            if update_cache_raw is not None
            else default_update_cache_file()
        )
        settings_raw = _env_value("DELEGATION_SETTINGS_FILE")
        settings_file = (
            Path(settings_raw).expanduser()
            if settings_raw is not None
            else default_settings_file()
        )
        managed_opencode_raw = _env_value("DELEGATION_MANAGED_OPENCODE_DIR")
        managed_opencode_dir = (
            Path(managed_opencode_raw).expanduser()
            if managed_opencode_raw is not None
            else default_managed_opencode_dir()
        )
        runtime_venv_dir = default_runtime_venv_dir()
        log_dir = default_log_dir()
        log_level = (_env_value("DELEGATION_LOG_LEVEL") or DEFAULT_LOG_LEVEL).upper()
        log_max_bytes = max(
            0, _env_number("DELEGATION_LOG_MAX_BYTES", DEFAULT_LOG_MAX_BYTES, int)
        )
        log_backup_count = max(
            0, _env_number("DELEGATION_LOG_BACKUP_COUNT", DEFAULT_LOG_BACKUP_COUNT, int)
        )
        log_max_total_bytes = max(
            0, _env_number("DELEGATION_LOG_MAX_TOTAL_BYTES", DEFAULT_LOG_MAX_TOTAL_BYTES, int)
        )
        archive_max_total_bytes = max(
            0,
            _env_number(
                "DELEGATION_ARCHIVE_MAX_TOTAL_BYTES",
                DEFAULT_ARCHIVE_MAX_TOTAL_BYTES,
                int,
            ),
        )
        archive_max_age_days = max(
            0,
            _env_number(
                "DELEGATION_ARCHIVE_MAX_AGE_DAYS", DEFAULT_ARCHIVE_MAX_AGE_DAYS, int
            ),
        )
        archive_max_tool_output_chars = max(
            0,
            _env_number(
                "DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS",
                DEFAULT_ARCHIVE_MAX_TOOL_OUTPUT_CHARS,
                int,
            ),
        )
        return cls(
            opencode_bin=_env_value("OPENCODE_BIN"),
            opencode_port=_env_number("OPENCODE_PORT", 0, int),
            opencode_hostname=_env_value("OPENCODE_HOSTNAME") or "127.0.0.1",
            auto_serve=_env_bool("OPENCODE_AUTO_SERVE", True),
            default_provider=_env_value("OPENCODE_DEFAULT_PROVIDER") or DEFAULT_PROVIDER,
            default_model=_env_value("OPENCODE_DEFAULT_MODEL") or DEFAULT_MODEL,
            max_output_chars=_env_number("DELEGATION_MAX_OUTPUT_CHARS", 10000, int),
            max_output_chars_ceiling=_env_number("DELEGATION_MAX_OUTPUT_CHARS_CEILING", 20000, int),
            wall_clock_s=_env_number("DELEGATION_WALL_CLOCK_S", 1200, int),
            wall_clock_s_ceiling=_env_number("DELEGATION_WALL_CLOCK_S_CEILING", 7200, int),
            archive_dir=_env_value("DELEGATION_ARCHIVE_DIR") or ".agents",
            default_directory=root,
            pid_file=pid_dir / ".opencode-serve.pid",
            state_file=state_file,
            worker_shell=(_env_value("DELEGATION_WORKER_SHELL") or "auto").lower(),
            governor_enabled=_env_bool("DELEGATION_GOVERNOR_ENABLED", True),
            soft_deadline_fraction=_env_number("DELEGATION_SOFT_DEADLINE_FRACTION", 0.8, float),
            wrapup_reserve_s=_env_number("DELEGATION_WRAPUP_RESERVE_S", 90, int),
            runtime_dir=runtime_dir,
            max_daemons=max_daemons,
            daemon_idle_ttl_s=daemon_idle_ttl_s,
            max_concurrent_workers=max_concurrent_workers,
            verify_allow_shell=_env_bool("DELEGATION_VERIFY_ALLOW_SHELL", False),
            verify_allowed_commands=_env_csv_tuple("DELEGATION_VERIFY_ALLOWED_COMMANDS"),
            verify_env_passthrough=_env_csv_tuple("DELEGATION_VERIFY_ENV_PASSTHROUGH"),
            auto_approve=_env_bool("DELEGATION_AUTO_APPROVE", False),
            mcp_github_repo=_env_value("DELEGATION_MCP_GITHUB_REPO") or DEFAULT_MCP_GITHUB_REPO,
            opencode_registry_url=(
                _env_value("DELEGATION_OPENCODE_REGISTRY_URL") or DEFAULT_OPENCODE_REGISTRY_URL
            ),
            supported_opencode_version=(
                _env_value("DELEGATION_SUPPORTED_OPENCODE_VERSION")
                or get_supported_opencode_version(root)
            ),
            auto_check_updates=_env_bool("DELEGATION_AUTO_CHECK_UPDATES", True),
            update_check_interval_s=_env_number("DELEGATION_UPDATE_CHECK_INTERVAL_S", 86400, int),
            update_cache_file=update_cache_file,
            settings_file=settings_file,
            managed_opencode_dir=managed_opencode_dir,
            runtime_venv_dir=runtime_venv_dir,
            log_dir=log_dir,
            log_level=log_level,
            log_max_bytes=log_max_bytes,
            log_backup_count=log_backup_count,
            log_max_total_bytes=log_max_total_bytes,
            archive_max_total_bytes=archive_max_total_bytes,
            archive_max_age_days=archive_max_age_days,
            archive_max_tool_output_chars=archive_max_tool_output_chars,
        )

    @property
    def delegator_state_file(self) -> Path:
        """Alias for the persisted delegator toggle state file."""
        return self.state_file
