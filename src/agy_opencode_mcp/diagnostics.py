"""Self-service offline/live diagnostics, sanitized bundles, and log-tail helpers."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from . import __version__, state
from .config import ServerConfig
from .logging_setup import DAEMON_LOG_FILENAME, SERVER_LOG_FILENAME
from .patcher.versions import should_update_to_supported_version
from .settings import load_settings
from .stream.sanitize import sanitize_text
from .util.git import (
    LEASES_FILENAME,
    LEASES_LOCK_FILENAME,
    is_git_ignored_sync,
    list_worktrees_sync,
    resolve_canonical_repo_root_sync,
    resolve_git_common_dir_sync,
    resolve_git_root_sync,
)
from .util.locks import FileLeaseRegistry

MCP_SERVER_NAME = "antigravity-delegation-mcp"
LEGACY_MCP_SERVER_NAME = "agy-opencode-delegation"

_GIT_MIN_VERSION = (2, 31, 0)
_GIT_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_ERROR_TOKEN_RE = re.compile(r"\bERROR\b")
_SUSPICIOUS_PATH_SEGMENTS = frozenset({"downloads", "desktop", "temp", "tmp"})
_SECRET_ENV_TOKENS = ("KEY", "TOKEN", "SECRET", "PASS", "AUTH")

_PLUGIN_REQUIRED_FILES = (
    "plugin.json",
    "rules/AGENTS.md",
    "skills/opencode-delegator-off/SKILL.md",
    "skills/opencode-models/SKILL.md",
    "skills/opencode-delegation-rules/SKILL.md",
    "agents/opencode-worker.md",
)

_AUTH_PROSE_GUARD = (
    r"(?!(?:authentication|authorization|configuration|credentials)"
    r"(?![A-Za-z0-9+/=._-]))"
)
_BASIC_RE = re.compile(
    r"\bBasic\s+"
    + _AUTH_PROSE_GUARD
    + r"(?:"
    r"[A-Za-z0-9+/=]{12,}"
    r"|(?=[A-Za-z0-9+/=]*[0-9+/=])[A-Za-z0-9+/=]{8,}"
    r")",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(
    r"\bBearer\s+"
    + _AUTH_PROSE_GUARD
    + r"(?:"
    r"[A-Za-z0-9._-]{12,}"
    r"|(?=[A-Za-z0-9._-]*[A-Za-z0-9])(?=[A-Za-z0-9._-]*[._0-9-])[A-Za-z0-9._-]{2,}"
    r")",
    re.IGNORECASE,
)
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_SERVER_PASSWORD_RE = re.compile(
    r"(server\s+password\s*[:=]?\s*)(\S+)", re.IGNORECASE
)
_ENV_PASSWORD_RE = re.compile(
    r"(OPENCODE_SERVER_PASSWORD\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.IGNORECASE
)
_KV_PASSWORD_RE = re.compile(
    r"(\bpassword\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.IGNORECASE
)
_JSON_PASSWORD_RE = re.compile(
    r'("password"\s*:\s*)"[^"]*"', re.IGNORECASE
)


def _redact(text: str) -> str:
    """Apply local redaction patterns beyond `stream.sanitize.sanitize_text`."""
    if not text:
        return ""
    cleaned = _JSON_PASSWORD_RE.sub(r'\1"[REDACTED]"', text)
    cleaned = _SERVER_PASSWORD_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _ENV_PASSWORD_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _KV_PASSWORD_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BASIC_RE.sub("Basic [REDACTED]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _SK_RE.sub("[REDACTED]", cleaned)
    cleaned = cleaned.replace("[REDACTED_KEY]", "[REDACTED]")
    cleaned = cleaned.replace("[REDACTED_TOKEN]", "[REDACTED]")
    return cleaned


def _sanitize(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    return _redact(sanitize_text(text, extra_secrets))


def default_mcp_config_path() -> Path:
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def default_plugin_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / MCP_SERVER_NAME


def default_skill_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "skills" / MCP_SERVER_NAME


@dataclass(frozen=True)
class DiagnosticCheck:
    """One diagnostic check outcome."""

    name: str
    status: Literal["pass", "warn", "fail", "skip"]
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "detail": dict(self.detail),
            "remediation": self.remediation,
        }


@dataclass(frozen=True)
class DoctorReport:
    """Aggregated diagnostics report."""

    checked_at: str
    ok: bool
    checks: tuple[DiagnosticCheck, ...]
    platform_info: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "ok": self.ok,
            "platform_info": dict(self.platform_info),
            "checks": [check.to_dict() for check in self.checks],
        }


def _call_with_supported_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    accepted = {name: value for name, value in kwargs.items() if name in params}
    if accepted:
        return fn(**accepted)
    required = [
        p
        for p in params.values()
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and p.default is inspect.Parameter.empty
    ]
    if required:
        values = [kwargs.get("config"), kwargs.get("directory"), kwargs.get("repo_root")]
        return fn(*values[: len(required)])
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()):
        values = [kwargs.get("config"), kwargs.get("directory"), kwargs.get("repo_root")]
        return fn(*values)
    return fn()


def _run_coroutine(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    holder: dict[str, Any] = {}

    def _runner() -> None:
        try:
            holder["value"] = asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - forwarded to caller
            holder["error"] = exc

    thread = threading.Thread(target=_runner)
    thread.start()
    thread.join()
    if "error" in holder:
        raise holder["error"]
    return holder.get("value")


def _safe_repo_root(directory: Path) -> Path | None:
    try:
        resolved = Path(directory).expanduser()
        return resolve_git_root_sync(resolved)
    except Exception:
        return None


def _resolve_effective_default_model(config: ServerConfig) -> tuple[str, str]:
    """Resolve the effective default `(provider, model_id)` matching contract validation."""
    try:
        settings = load_settings(config.settings_file)
    except Exception:
        return (config.default_provider, config.default_model)
    if settings.has_explicit_default:
        return (settings.default_model.provider, settings.default_model.id)
    return (config.default_provider, config.default_model)


def _default_git_version_probe() -> str | None:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 5,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(["git", "--version"], **kwargs)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    output = (res.stdout or res.stderr or "").strip()
    return output or None


def _parse_git_version(raw: str | None) -> tuple[int, int, int] | None:
    if not raw:
        return None
    match = _GIT_VERSION_RE.search(raw)
    if match is None:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def _default_pid_alive(pid: int) -> bool:
    try:
        return bool(state.is_pid_alive(pid))
    except Exception:
        return True


def _safe_pid_alive(fn: Callable[[int], bool], pid: int) -> bool:
    try:
        return bool(fn(pid))
    except Exception:
        return True


def _collect_manifests(config: ServerConfig) -> list[tuple[Path, Path, Any]]:
    dirs = [Path(config.runtime_dir)]
    try:
        dirs.extend(Path(p) for p in state.legacy_runtime_dirs())
    except Exception:
        pass
    out: list[tuple[Path, Path, Any]] = []
    for runtime_dir in dirs:
        try:
            entries = state.list_owner_manifests(runtime_dir)
        except Exception:
            continue
        for path, manifest in entries:
            out.append((runtime_dir, path, manifest))
    return out


def _read_json_object(path: Path) -> tuple[Any | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    if not raw.strip():
        return None, f"{path} is empty"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, f"invalid JSON in {path}: {exc}"
    return data, None


def _command_exists(command: str, which: Callable[[str], str | None]) -> bool:
    cleaned = command.strip()
    if not cleaned:
        return False
    candidate = Path(cleaned)
    if candidate.is_absolute():
        try:
            return candidate.is_file()
        except OSError:
            return False
    try:
        return which(cleaned) is not None
    except Exception:
        return False


def _has_suspicious_segment(command: str) -> bool:
    segments = [seg for seg in re.split(r"[\\/]+", command) if seg]
    return any(seg.lower() in _SUSPICIOUS_PATH_SEGMENTS for seg in segments)


def _read_active_leases(path: Path, alive_fn: Callable[[int], bool]) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    leases = data.get("leases")
    if not isinstance(leases, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in leases:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("mcp_pid")
        if isinstance(pid, int) and not isinstance(pid, bool):
            if not _safe_pid_alive(alive_fn, pid):
                continue
        out.append(
            {
                "owner_id": entry.get("owner_id"),
                "mcp_pid": entry.get("mcp_pid"),
                "paths": list(entry.get("paths") or []),
                "worktree_path": entry.get("worktree_path"),
                "acquired_at": entry.get("acquired_at"),
                "heartbeat_at": entry.get("heartbeat_at"),
            }
        )
    return out


def _detect_install_mode() -> str:
    try:
        package_file = str(Path(__file__).resolve()).replace("\\", "/").lower()
    except Exception:
        package_file = ""
    if "site-packages" not in package_file and "dist-packages" not in package_file:
        return "editable"
    prefix = str(getattr(sys, "prefix", "")).replace("\\", "/").lower()
    if "antigravity-delegation-mcp" in prefix or ".gemini" in prefix:
        return "managed_venv"
    return "tool_env"


def _normalize_python_version(
    python_version: tuple[int, ...] | str | None,
) -> tuple[int, int, int]:
    raw: Any = python_version
    if raw is None:
        raw = sys.version_info[:3]
    elif isinstance(raw, str):
        parts = raw.strip().split(".")
        raw = tuple(parts)
    try:
        numbers = [int(part) for part in raw]
    except (TypeError, ValueError):
        numbers = [
            int(sys.version_info[0]),
            int(sys.version_info[1]),
            int(sys.version_info[2]),
        ]
    while len(numbers) < 3:
        numbers.append(0)
    return (numbers[0], numbers[1], numbers[2])


def _check_python_runtime(
    config: ServerConfig,
    python_version: tuple[int, ...] | str | None,
) -> DiagnosticCheck:
    del config
    version = _normalize_python_version(python_version)
    version_str = ".".join(str(part) for part in version)
    install_mode = _detect_install_mode()
    detail: dict[str, Any] = {
        "version": version_str,
        "package_version": __version__,
        "__version__": __version__,
        "executable": sys.executable,
        "install_mode": install_mode,
    }
    if version < (3, 11, 0):
        return DiagnosticCheck(
            name="python_runtime",
            status="fail",
            summary=f"Python {version_str} is older than the required 3.11",
            detail=detail,
            remediation="Install Python 3.11 or newer and rerun: python scripts/setup.py",
        )
    return DiagnosticCheck(
        name="python_runtime",
        status="pass",
        summary=f"Python {version_str} (agy_opencode_mcp {__version__}, {install_mode})",
        detail=detail,
    )


def _check_git_environment(
    config: ServerConfig,
    repo_root: Path | None,
    which: Callable[[str], str | None],
    git_version_probe: Callable[[], str | None] | None,
    *,
    target_directory: Path | None = None,
    explicit_directory: bool = False,
) -> DiagnosticCheck:
    detail: dict[str, Any] = {
        "git_path": None,
        "version": None,
        "minimum_version": ".".join(str(p) for p in _GIT_MIN_VERSION),
        "fallback_mode": False,
        "work_tree": str(repo_root) if repo_root is not None else None,
    }
    directory_warning: str | None = None
    if (
        explicit_directory
        and target_directory is not None
        and not target_directory.exists()
    ):
        detail["directory_exists"] = False
        detail["target_directory"] = str(target_directory)
        directory_warning = f"target directory does not exist: {target_directory}"
    try:
        git_path = which("git")
    except Exception:
        git_path = None
    if not git_path:
        return DiagnosticCheck(
            name="git_environment",
            status="fail",
            summary="git was not found on PATH",
            detail=detail,
            remediation="Install Git and ensure `git` is on PATH, then rerun diagnostics.",
        )
    detail["git_path"] = git_path
    probe = git_version_probe or _default_git_version_probe
    try:
        raw_version = probe()
    except Exception:
        raw_version = None
    parsed = _parse_git_version(raw_version)
    version_str = ".".join(str(p) for p in parsed) if parsed is not None else None
    detail["version"] = version_str
    if raw_version:
        detail["version_output"] = raw_version
    fallback_mode = parsed is not None and parsed < _GIT_MIN_VERSION
    detail["fallback_mode"] = fallback_mode
    warnings: list[str] = []
    remediations: list[str] = []
    if directory_warning is not None:
        warnings.append(directory_warning)
        remediations.append(
            "Verify the --directory path exists and rerun diagnostics."
        )
    if fallback_mode:
        warnings.append(
            f"git {version_str} is older than 2.31; operating in fallback mode"
        )
        remediations.append(
            "Upgrade Git to 2.31 or newer for full worktree support."
        )
    if repo_root is not None:
        raw_archive = (config.archive_dir or ".agents").strip() or ".agents"
        archive_path = Path(raw_archive)
        rel_paths: list[str] = []
        external = False
        if archive_path.is_absolute():
            try:
                resolved_archive = archive_path.resolve()
                resolved_repo = Path(repo_root).resolve()
            except OSError:
                resolved_archive = archive_path
                resolved_repo = Path(repo_root)
            try:
                rel = resolved_archive.relative_to(resolved_repo)
            except ValueError:
                external = True
            else:
                rel_posix = rel.as_posix()
                if rel_posix in {"", "."}:
                    rel_paths = ["opencode/", "discovery/"]
                else:
                    rel_paths = [
                        f"{rel_posix}/opencode/",
                        f"{rel_posix}/discovery/",
                    ]
        else:
            archive_dir = _resolve_archive_dir(config)
            rel_paths = [
                f"{archive_dir}/opencode/",
                f"{archive_dir}/discovery/",
            ]
        if external:
            detail["archive_dir_external"] = True
            detail["ignore_checks"] = {}
            detail["not_ignored"] = []
        else:
            ignore_checks: dict[str, bool] = {}
            not_ignored: list[str] = []
            for rel_path in rel_paths:
                try:
                    ignored = bool(is_git_ignored_sync(repo_root, rel_path))
                except Exception:
                    ignored = False
                ignore_checks[rel_path] = ignored
                if not ignored:
                    not_ignored.append(rel_path)
            detail["ignore_checks"] = ignore_checks
            detail["not_ignored"] = not_ignored
            if not_ignored:
                warnings.append(
                    "archive paths are not ignored by git: " + ", ".join(not_ignored)
                )
                remediations.append(
                    "Add these lines to .gitignore:\n"
                    + "\n".join(f"  {path}" for path in not_ignored)
                )
    if warnings:
        return DiagnosticCheck(
            name="git_environment",
            status="warn",
            summary="; ".join(warnings),
            detail=detail,
            remediation="\n".join(remediations) if remediations else None,
        )
    summary = f"git {version_str or 'unknown version'} at {git_path}"
    if repo_root is not None:
        summary += f"; archive paths ignored in {repo_root}"
    return DiagnosticCheck(
        name="git_environment",
        status="pass",
        summary=summary,
        detail=detail,
    )


def _check_mcp_config(
    config: ServerConfig,
    mcp_config_path: Path,
    which: Callable[[str], str | None],
) -> DiagnosticCheck:
    del config
    path = Path(mcp_config_path)
    detail: dict[str, Any] = {"path": str(path), "warnings": []}
    if not path.is_file():
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary=f"MCP config not found: {path}",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    data, error = _read_json_object(path)
    if error is not None:
        detail["error"] = error
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary=error,
            detail=detail,
            remediation="python scripts/setup.py",
        )
    if not isinstance(data, dict):
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary=f"MCP config must be a JSON object: {path}",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary="MCP config is missing an `mcpServers` object",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    entry = servers.get(MCP_SERVER_NAME)
    if not isinstance(entry, dict):
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary=f"MCP server '{MCP_SERVER_NAME}' is not registered in {path}",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    detail["legacy_present"] = LEGACY_MCP_SERVER_NAME in servers
    command = entry.get("command")
    detail["command"] = command
    if not isinstance(command, str) or not command.strip():
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary="MCP server entry is missing a command",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    if not _command_exists(command, which):
        return DiagnosticCheck(
            name="mcp_config",
            status="fail",
            summary=f"MCP server command does not exist: {command}",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    if "timeoutSeconds" in entry:
        timeout_value = entry.get("timeoutSeconds")
        valid_timeout = (
            isinstance(timeout_value, int)
            and not isinstance(timeout_value, bool)
            and (timeout_value == -1 or timeout_value >= 1)
        )
        detail["timeout_seconds"] = timeout_value
        if not valid_timeout:
            return DiagnosticCheck(
                name="mcp_config",
                status="fail",
                summary=f"Invalid timeoutSeconds value: {timeout_value!r}",
                detail=detail,
                remediation="Set timeoutSeconds to -1 or an integer >= 1, or run: python scripts/setup.py",
            )
    warnings: list[str] = []
    remediations: list[str] = []
    suspicious = _has_suspicious_segment(command)
    detail["suspicious_command_path"] = suspicious
    if suspicious:
        warnings.append("command points inside a Downloads/Desktop/Temp directory")
        remediations.append(
            "Move the MCP executable to a stable install location and rerun: "
            "python scripts/setup.py"
        )
    if detail["legacy_present"]:
        warnings.append(
            f"legacy '{LEGACY_MCP_SERVER_NAME}' entry is also present"
        )
        remediations.append(
            f"Remove the legacy '{LEGACY_MCP_SERVER_NAME}' entry from "
            "mcp_config.json and rerun: python scripts/setup.py"
        )
    detail["warnings"] = warnings
    if warnings:
        return DiagnosticCheck(
            name="mcp_config",
            status="warn",
            summary="; ".join(warnings),
            detail=detail,
            remediation="\n".join(remediations) if remediations else None,
        )
    return DiagnosticCheck(
        name="mcp_config",
        status="pass",
        summary=f"MCP server '{MCP_SERVER_NAME}' is registered and valid",
        detail=detail,
    )


def _check_plugin_and_skill(
    plugin_dir: Path,
    skill_dir: Path,
) -> DiagnosticCheck:
    plugin_root = Path(plugin_dir)
    skill_root = Path(skill_dir)
    missing: list[str] = []
    for rel in _PLUGIN_REQUIRED_FILES:
        if not (plugin_root / rel).is_file():
            missing.append(str(plugin_root / rel))
    skill_file = skill_root / "SKILL.md"
    if not skill_file.is_file():
        missing.append(str(skill_file))
    detail: dict[str, Any] = {
        "plugin_dir": str(plugin_root),
        "skill_dir": str(skill_root),
        "missing": missing,
        "plugin_version": None,
        "package_version": __version__,
    }
    if missing:
        return DiagnosticCheck(
            name="plugin_and_skill",
            status="fail",
            summary=f"Missing {len(missing)} required plugin/skill file(s)",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    plugin_json_path = plugin_root / "plugin.json"
    plugin_json, error = _read_json_object(plugin_json_path)
    if error is not None or not isinstance(plugin_json, dict):
        detail["plugin_json_error"] = error or "plugin.json must be a JSON object"
        return DiagnosticCheck(
            name="plugin_and_skill",
            status="warn",
            summary="plugin.json could not be parsed",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    plugin_version = plugin_json.get("version")
    detail["plugin_version"] = plugin_version
    if plugin_version != __version__:
        return DiagnosticCheck(
            name="plugin_and_skill",
            status="warn",
            summary=(
                f"Plugin version {plugin_version!r} does not match "
                f"package version {__version__}"
            ),
            detail=detail,
            remediation="python scripts/setup.py",
        )
    return DiagnosticCheck(
        name="plugin_and_skill",
        status="pass",
        summary=f"Plugin and skill files are installed (v{__version__})",
        detail=detail,
    )


def _json_file_error(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return f"{path}: {exc}"
    if not raw.strip():
        return None
    try:
        json.loads(raw)
    except (TypeError, ValueError) as exc:
        return f"{path}: {exc}"
    return None


def _check_state_and_settings(config: ServerConfig) -> DiagnosticCheck:
    state_file = Path(config.state_file)
    settings_file = Path(config.settings_file)
    corrupt: list[str] = []
    for candidate in (state_file, settings_file):
        error = _json_file_error(candidate)
        if error is not None:
            corrupt.append(error)
    try:
        enabled = bool(state.read_delegator_enabled(state_file))
    except Exception:
        enabled = True
    try:
        settings = load_settings(settings_file)
        fallback_models = [item.qualified for item in settings.fallback_models]
    except Exception:
        fallback_models = []
    provider, model_id = _resolve_effective_default_model(config)
    default_model = f"{provider}/{model_id}"
    detail: dict[str, Any] = {
        "state_file": str(state_file),
        "state_file_exists": state_file.is_file(),
        "settings_file": str(settings_file),
        "settings_file_exists": settings_file.is_file(),
        "delegator_enabled": enabled,
        "default_model": default_model,
        "fallback_models": fallback_models,
        "corrupt_files": corrupt,
    }
    if corrupt:
        return DiagnosticCheck(
            name="state_and_settings",
            status="warn",
            summary=f"Corrupt JSON detected in {len(corrupt)} file(s)",
            detail=detail,
            remediation=(
                "Repair or remove the corrupt JSON file(s), then rerun diagnostics."
            ),
        )
    return DiagnosticCheck(
        name="state_and_settings",
        status="pass",
        summary=(
            f"delegator_enabled={enabled}, default_model={default_model}, "
            f"fallbacks={len(fallback_models)}"
        ),
        detail=detail,
    )


def _check_opencode_binary(
    config: ServerConfig,
    detector: Callable[..., Any],
    version_probe: Callable[[str | Path], str | None],
) -> DiagnosticCheck:
    detail: dict[str, Any] = {
        "binary_path": None,
        "managed": None,
        "version": None,
        "supported_version": config.supported_opencode_version,
    }
    try:
        detected = _call_with_supported_kwargs(
            detector,
            {
                "configured": config.opencode_bin,
                "settings_file": config.settings_file,
                "managed_dir": config.managed_opencode_dir,
                "config": config,
            },
        )
    except Exception as exc:
        detail["error"] = str(exc)
        return DiagnosticCheck(
            name="opencode_binary",
            status="fail",
            summary=f"OpenCode detection failed: {exc}",
            detail=detail,
            remediation="python scripts/setup.py",
        )
    path: str | None = None
    managed: bool | None = None
    if isinstance(detected, tuple) and detected:
        path = str(detected[0]) if detected[0] is not None else None
        if len(detected) > 1:
            managed = bool(detected[1])
    elif isinstance(detected, str):
        path = detected
    elif detected is not None and not isinstance(detected, tuple):
        path = str(detected)
    detail["binary_path"] = path
    detail["managed"] = managed
    if not path:
        return DiagnosticCheck(
            name="opencode_binary",
            status="fail",
            summary="No OpenCode binary was detected",
            detail=detail,
            remediation="Install OpenCode or run: python scripts/setup.py",
        )
    if not Path(path).expanduser().exists():
        return DiagnosticCheck(
            name="opencode_binary",
            status="fail",
            summary=f"Detected OpenCode binary does not exist: {path}",
            detail=detail,
            remediation="Reinstall OpenCode or run: python scripts/setup.py",
        )
    try:
        version = version_probe(path)
    except Exception:
        version = None
    detail["version"] = version
    if not version:
        return DiagnosticCheck(
            name="opencode_binary",
            status="fail",
            summary=f"Could not determine OpenCode version for {path}",
            detail=detail,
            remediation="Reinstall OpenCode or run: agy-opencode update",
        )
    needs_update = should_update_to_supported_version(
        version, config.supported_opencode_version
    )
    detail["update_available"] = needs_update
    if needs_update:
        return DiagnosticCheck(
            name="opencode_binary",
            status="warn",
            summary=(
                f"OpenCode v{version} is older than supported "
                f"v{config.supported_opencode_version}"
            ),
            detail=detail,
            remediation="agy-opencode update",
        )
    return DiagnosticCheck(
        name="opencode_binary",
        status="pass",
        summary=f"OpenCode v{version} at {path}",
        detail=detail,
    )


def _check_runtime_hygiene(
    config: ServerConfig,
    repo_root: Path | None,
    pid_alive: Callable[[int], bool],
) -> DiagnosticCheck:
    runtime_dirs = [Path(config.runtime_dir)]
    try:
        runtime_dirs.extend(Path(p) for p in state.legacy_runtime_dirs())
    except Exception:
        pass
    detail: dict[str, Any] = {
        "runtime_dir": str(config.runtime_dir),
        "legacy_runtime_dirs": [str(p) for p in runtime_dirs[1:]],
        "manifest_count": 0,
        "dead_owners": [],
    }
    manifests = _collect_manifests(config)
    detail["manifest_count"] = len(manifests)
    dead_owners: list[dict[str, Any]] = []
    for runtime_dir, path, manifest in manifests:
        owner_pid = manifest.mcp_pid
        alive = _safe_pid_alive(pid_alive, owner_pid)
        if not alive:
            dead_owners.append(
                {
                    "runtime_dir": str(runtime_dir),
                    "path": str(path),
                    "mcp_pid": owner_pid,
                    "started_at": manifest.started_at,
                }
            )
    detail["dead_owners"] = dead_owners
    if repo_root is not None:
        detail["work_tree"] = str(repo_root)
        lease_state: Path | None = None
        lease_lock: Path | None = None
        try:
            registry = FileLeaseRegistry(repo_root)
            lease_state = registry.state_path
            lease_lock = registry.lock_path
        except Exception:
            try:
                common_dir = resolve_git_common_dir_sync(repo_root)
            except Exception:
                common_dir = None
            if common_dir is not None:
                lease_state = common_dir / LEASES_FILENAME
                lease_lock = common_dir / LEASES_LOCK_FILENAME
        if lease_state is not None:
            detail["lease_file"] = str(lease_state)
            detail["lease_file_exists"] = lease_state.is_file()
            detail["lease_lock_file_exists"] = (
                lease_lock.is_file() if lease_lock is not None else False
            )
            active_leases = _read_active_leases(lease_state, pid_alive)
            detail["active_leases"] = active_leases
            detail["active_lease_count"] = len(active_leases)
        try:
            worktrees = list_worktrees_sync(repo_root)
            detail["worktrees"] = [
                {
                    "lane_id": entry.lane_id,
                    "path": str(entry.path),
                    "branch_name": entry.branch_name,
                    "head": entry.head,
                    "dirty": bool(entry.dirty),
                }
                for entry in worktrees
            ]
        except Exception as exc:
            detail["worktrees"] = []
            detail["worktrees_error"] = str(exc)
    if dead_owners:
        listed = ", ".join(
            f"{item['mcp_pid']} ({item['path']})" for item in dead_owners
        )
        return DiagnosticCheck(
            name="runtime_hygiene",
            status="warn",
            summary=f"{len(dead_owners)} stale owner manifest(s): {listed}",
            detail=detail,
            remediation="agy-opencode disable",
        )
    return DiagnosticCheck(
        name="runtime_hygiene",
        status="pass",
        summary=f"Runtime registry is clean ({len(manifests)} owner manifest(s))",
        detail=detail,
    )


def _nearest_existing_parent(path: Path) -> Path | None:
    current = path
    while True:
        try:
            if current.exists():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _log_file_stats(log_dir: Path) -> tuple[int, int]:
    if not log_dir.is_dir():
        return 0, 0
    try:
        entries = list(log_dir.glob("*.log*"))
    except OSError:
        return 0, 0
    count = 0
    total = 0
    for candidate in entries:
        try:
            if candidate.name.endswith(".lock"):
                continue
            if candidate.is_symlink() or not candidate.is_file():
                continue
            size = candidate.stat().st_size
        except OSError:
            continue
        count += 1
        total += size
    return count, total


def _recent_error_lines(server_log: Path, *, max_lines: int = 1000) -> int:
    try:
        text = server_log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    lines = text.splitlines()[-max_lines:]
    return sum(1 for line in lines if _ERROR_TOKEN_RE.search(line))


def _resolve_archive_dir(config: ServerConfig) -> str:
    raw = (config.archive_dir or ".agents").strip() or ".agents"
    if Path(raw).is_absolute():
        return raw
    return raw.strip("/\\") or ".agents"


def _archive_stats(root: Path, archive_dir: str) -> tuple[int, int]:
    candidate = Path(archive_dir)
    base = candidate if candidate.is_absolute() else Path(root) / archive_dir
    directories = (base / "opencode" / "sessions", base / "discovery")
    count = 0
    total = 0
    for directory in directories:
        try:
            if not directory.is_dir():
                continue
            files = list(directory.glob("*.md"))
        except OSError:
            continue
        for candidate in files:
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                size = candidate.stat().st_size
            except OSError:
                continue
            count += 1
            total += size
    return count, total


def _check_logs_and_archives(
    config: ServerConfig,
    repo_root: Path | None,
) -> DiagnosticCheck:
    log_dir = Path(config.log_dir)
    detail: dict[str, Any] = {
        "log_dir": str(log_dir),
        "server_log": str(log_dir / SERVER_LOG_FILENAME),
        "daemon_log": str(log_dir / DAEMON_LOG_FILENAME),
        "log_max_total_bytes": config.log_max_total_bytes,
    }
    warnings: list[str] = []
    remediations: list[str] = []
    exists = log_dir.exists()
    detail["log_dir_exists"] = exists
    if exists and not log_dir.is_dir():
        detail["log_file_count"] = 0
        detail["log_total_bytes"] = 0
        detail["recent_error_lines"] = 0
        return DiagnosticCheck(
            name="logs_and_archives",
            status="fail",
            summary=f"Log path exists but is not a directory: {log_dir}",
            detail=detail,
            remediation="Remove or rename the conflicting file and rerun diagnostics.",
        )
    if not exists:
        parent = _nearest_existing_parent(log_dir.parent)
        writable = bool(parent is not None and os.access(parent, os.W_OK))
        detail["nearest_existing_parent"] = str(parent) if parent is not None else None
        detail["parent_writable"] = writable
        if not writable:
            detail["log_file_count"] = 0
            detail["log_total_bytes"] = 0
            detail["recent_error_lines"] = 0
            return DiagnosticCheck(
                name="logs_and_archives",
                status="fail",
                summary=(
                    f"Log directory is missing and its parent is not writable: "
                    f"{parent if parent is not None else log_dir.parent}"
                ),
                detail=detail,
                remediation="Fix permissions on the parent directory or set DELEGATION_LOG_DIR.",
            )
    if exists and log_dir.is_dir():
        writable = bool(os.access(log_dir, os.W_OK))
        detail["log_dir_writable"] = writable
        if not writable:
            detail["log_file_count"] = 0
            detail["log_total_bytes"] = 0
            detail["recent_error_lines"] = 0
            return DiagnosticCheck(
                name="logs_and_archives",
                status="fail",
                summary=f"Log directory is not writable: {log_dir}",
                detail=detail,
                remediation="Fix permissions on the log directory or set DELEGATION_LOG_DIR.",
            )
    file_count, total_bytes = _log_file_stats(log_dir)
    detail["log_file_count"] = file_count
    detail["log_total_bytes"] = total_bytes
    detail["recent_error_lines"] = _recent_error_lines(
        log_dir / SERVER_LOG_FILENAME
    )
    log_cap = config.log_max_total_bytes
    if log_cap > 0 and total_bytes * 10 > log_cap * 9:
        warnings.append(
            f"log usage {total_bytes} bytes is above 90% of cap {log_cap}"
        )
        remediations.append(
            "Logs are approaching DELEGATION_LOG_MAX_TOTAL_BYTES; old rotated "
            "logs are pruned automatically, or lower the cap."
        )
    if repo_root is not None:
        try:
            canonical = resolve_canonical_repo_root_sync(repo_root)
        except Exception:
            canonical = repo_root
        archive_dir = _resolve_archive_dir(config)
        archive_count, archive_bytes = _archive_stats(canonical, archive_dir)
        detail["canonical_repo_root"] = str(canonical)
        detail["archive_file_count"] = archive_count
        detail["archive_total_bytes"] = archive_bytes
        detail["archive_max_total_bytes"] = config.archive_max_total_bytes
        detail["archive_max_age_days"] = config.archive_max_age_days
        archive_cap = config.archive_max_total_bytes
        if archive_cap > 0 and archive_bytes * 10 > archive_cap * 9:
            warnings.append(
                f"archive usage {archive_bytes} bytes is above 90% of cap {archive_cap}"
            )
            remediations.append(
                "Archives are approaching DELEGATION_ARCHIVE_MAX_TOTAL_BYTES; "
                "old archives are pruned automatically, or lower the cap."
            )
    if warnings:
        return DiagnosticCheck(
            name="logs_and_archives",
            status="warn",
            summary="; ".join(warnings),
            detail=detail,
            remediation="\n".join(remediations) if remediations else None,
        )
    return DiagnosticCheck(
        name="logs_and_archives",
        status="pass",
        summary=(
            f"{file_count} log file(s), {total_bytes} bytes"
            if exists
            else f"Log directory not created yet (parent writable); {file_count} log file(s)"
        ),
        detail=detail,
    )


def _default_daemon_factory(config: ServerConfig, target: Path) -> Any:
    from .daemon.manager import DaemonManager

    return DaemonManager(config, canonical_root=target)


def _jsonable_info(info: Any) -> Any:
    if is_dataclass(info) and not isinstance(info, type):
        try:
            return asdict(info)
        except Exception:
            return {"repr": str(info)}
    if isinstance(info, dict):
        return dict(info)
    return {"repr": str(info)}


async def _invoke_ensure_running(dm: Any, target: Path) -> Any:
    ensure = dm.ensure_running
    try:
        params = list(inspect.signature(ensure).parameters.values())
    except (TypeError, ValueError):
        params = None
    if params is None:
        maybe = ensure(target)
    else:
        positional = [
            p
            for p in params
            if p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        keyword_only = [
            p for p in params if p.kind == inspect.Parameter.KEYWORD_ONLY
        ]
        var_positional = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in params
        )
        var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        if positional or var_positional:
            maybe = ensure(target)
        elif keyword_only or var_keyword:
            maybe = ensure(directory=target)
        else:
            maybe = ensure()
    if inspect.isawaitable(maybe):
        maybe = await maybe
    return maybe


def _call_with_directory(method: Callable[..., Any], target: Path) -> Any:
    """Route live HTTP probes to `target` when the client method accepts `directory`."""
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return method()
    if "directory" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return method(directory=target)
    return method()


def _invoke_client_factory(factory: Callable[..., Any], info: Any, dm: Any) -> Any:
    try:
        params = list(inspect.signature(factory).parameters.values())
    except (TypeError, ValueError):
        return factory(info)
    requires_dm = False
    for param in params:
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        name = param.name.lower()
        if name in {"daemon", "dm", "manager", "daemon_manager"}:
            requires_dm = True
    value = dm if requires_dm else info
    if not params:
        return factory()
    positional = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if positional:
        return factory(value)
    keyword = params[0]
    return factory(**{keyword.name: value})


async def _live_opencode_probe_async(
    config: ServerConfig,
    directory: Path,
    repo_root: Path | None,
    daemon_factory: Callable[[ServerConfig, Path], Any] | None,
    client_factory: Callable[[Any], Any] | None,
) -> DiagnosticCheck:
    from .daemon.http_client import OpenCodeClient, extract_model_identity

    temp_dir: Path | None = None
    temp_created = False
    dm: Any = None
    client: Any = None
    detail: dict[str, Any] = {
        "temp_dir_created": False,
        "temp_dir": None,
        "temp_dir_cleaned": True,
    }
    result = DiagnosticCheck(
        name="live_opencode_probe",
        status="fail",
        summary="Live OpenCode probe did not complete",
        detail=detail,
    )
    try:
        if repo_root is not None:
            target = repo_root
        else:
            temp_dir = Path(tempfile.mkdtemp(prefix="agy-opencode-doctor-"))
            temp_created = True
            target = temp_dir
            init_kwargs: dict[str, Any] = {
                "cwd": str(target),
                "stdin": subprocess.DEVNULL,
                "capture_output": True,
                "timeout": 15,
            }
            if os.name == "nt":
                init_kwargs["creationflags"] = getattr(
                    subprocess, "CREATE_NO_WINDOW", 0
                )
            try:
                subprocess.run(["git", "init"], **init_kwargs)
            except Exception:
                pass
        detail["temp_dir_created"] = temp_created
        detail["temp_dir"] = str(temp_dir) if temp_dir is not None else None
        detail["target_directory"] = str(target)
        factory = daemon_factory or _default_daemon_factory
        dm = factory(config, target)
        if inspect.isawaitable(dm):
            dm = await dm
        maybe_info = await _invoke_ensure_running(dm, target)
        detail["daemon_info"] = _jsonable_info(maybe_info)
        if client_factory is not None:
            client = _invoke_client_factory(client_factory, maybe_info, dm)
        else:
            client = OpenCodeClient(dm)
        if inspect.isawaitable(client):
            client = await client
        get_info_result = _call_with_directory(client.get_info, target)
        if inspect.isawaitable(get_info_result):
            get_info_result = await get_info_result
        if isinstance(get_info_result, dict):
            detail["server_info"] = dict(get_info_result)
        list_models_result = _call_with_directory(client.list_models, target)
        if inspect.isawaitable(list_models_result):
            list_models_result = await list_models_result
        model_entries = (
            [entry for entry in list_models_result if isinstance(entry, dict)]
            if isinstance(list_models_result, list)
            else []
        )
        target_provider, target_model = _resolve_effective_default_model(config)
        target_ref = f"{target_provider}/{target_model}"
        found = any(
            extract_model_identity(entry) == (target_provider, target_model)
            for entry in model_entries
        )
        available: list[str] = []
        for entry in model_entries:
            provider, model_id = extract_model_identity(entry)
            qualified = f"{provider}/{model_id}" if provider else model_id
            if qualified:
                available.append(qualified)
        available = sorted(set(available))
        detail["model"] = target_ref
        detail["model_found"] = found
        detail["model_count"] = len(model_entries)
        detail["available_models"] = available
        if found:
            result = DiagnosticCheck(
                name="live_opencode_probe",
                status="pass",
                summary=f"Live OpenCode daemon advertises {target_ref}",
                detail=detail,
            )
        else:
            result = DiagnosticCheck(
                name="live_opencode_probe",
                status="warn",
                summary=f"Live OpenCode daemon did not advertise {target_ref}",
                detail=detail,
                remediation=(
                    "Verify provider auth or choose an advertised model with "
                    "`agy-opencode config set-default <provider>/<model>`."
                ),
            )
    except Exception as exc:
        detail["error"] = str(exc)
        detail["error_type"] = type(exc).__name__
        result = DiagnosticCheck(
            name="live_opencode_probe",
            status="fail",
            summary=f"Live OpenCode probe failed: {exc}",
            detail=detail,
            remediation=(
                "Check the OpenCode installation and daemon logs, then retry."
            ),
        )
    finally:
        try:
            if client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    maybe_close = close()
                    if inspect.isawaitable(maybe_close):
                        await maybe_close
        except Exception as exc:
            detail["client_close_error"] = str(exc)
        try:
            if dm is not None:
                stop = getattr(dm, "stop", None)
                if callable(stop):
                    maybe_stop = stop()
                    if inspect.isawaitable(maybe_stop):
                        await maybe_stop
        except Exception as exc:
            detail["stop_error"] = str(exc)
        if temp_created and temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        detail["temp_dir_cleaned"] = (
            True if temp_dir is None else not temp_dir.exists()
        )
    return result


def _run_default_live_probe(
    config: ServerConfig,
    directory: Path,
    repo_root: Path | None,
    daemon_factory: Callable[[ServerConfig, Path], Any] | None,
    client_factory: Callable[[Any], Any] | None,
) -> DiagnosticCheck:
    return _run_coroutine(
        _live_opencode_probe_async(
            config,
            directory,
            repo_root,
            daemon_factory,
            client_factory,
        )
    )


def _execute_check(name: str, fn: Callable[[], DiagnosticCheck]) -> DiagnosticCheck:
    try:
        check = fn()
        if not isinstance(check, DiagnosticCheck):
            raise TypeError(
                f"check returned {type(check).__name__}, expected DiagnosticCheck"
            )
        return check
    except Exception as exc:
        return DiagnosticCheck(
            name=name,
            status="fail",
            summary=f"Check crashed: {type(exc).__name__}: {exc}",
            detail={"error": str(exc), "error_type": type(exc).__name__},
        )


def _platform_info() -> dict[str, Any]:
    try:
        system = platform.system()
    except Exception:
        system = ""
    try:
        release = platform.release()
    except Exception:
        release = ""
    try:
        machine = platform.machine()
    except Exception:
        machine = ""
    try:
        platform_str = platform.platform()
    except Exception:
        platform_str = ""
    try:
        python_version = platform.python_version()
    except Exception:
        python_version = ".".join(str(p) for p in sys.version_info[:3])
    return {
        "system": system,
        "release": release,
        "machine": machine,
        "platform": platform_str,
        "python_version": python_version,
        "python_executable": sys.executable,
        "package_version": __version__,
    }


def run_doctor(
    config: ServerConfig,
    *,
    directory: Path | None = None,
    live: bool = False,
    mcp_config_path: Path | None = None,
    plugin_dir: Path | None = None,
    skill_dir: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    git_version_probe: Callable[[], str | None] | None = None,
    opencode_detector: Callable[..., Any] | None = None,
    opencode_version_probe: Callable[[str | Path], str | None] | None = None,
    pid_alive: Callable[[int], bool] | None = None,
    live_probe: Callable[..., DiagnosticCheck] | None = None,
    daemon_factory: Callable[..., Any] | None = None,
    client_factory: Callable[..., Any] | None = None,
    python_version: tuple[int, int, int] | None = None,
) -> DoctorReport:
    try:
        target_directory = (
            Path(directory).expanduser() if directory is not None else Path.cwd()
        )
    except Exception:
        target_directory = Path.cwd()
    explicit_directory = directory is not None
    repo_root = _safe_repo_root(target_directory)
    resolved_mcp_config = (
        Path(mcp_config_path) if mcp_config_path is not None else default_mcp_config_path()
    )
    resolved_plugin_dir = (
        Path(plugin_dir) if plugin_dir is not None else default_plugin_dir()
    )
    resolved_skill_dir = (
        Path(skill_dir) if skill_dir is not None else default_skill_dir()
    )
    if opencode_detector is None or opencode_version_probe is None:
        from .harness.runtime import detect_existing_opencode, probe_opencode_version
    detector = opencode_detector or detect_existing_opencode
    version_probe = opencode_version_probe or probe_opencode_version
    alive_fn = pid_alive or _default_pid_alive

    specs: list[tuple[str, Callable[[], DiagnosticCheck]]] = [
        (
            "python_runtime",
            lambda: _check_python_runtime(config, python_version),
        ),
        (
            "git_environment",
            lambda: _check_git_environment(
                config,
                repo_root,
                which,
                git_version_probe,
                target_directory=target_directory,
                explicit_directory=explicit_directory,
            ),
        ),
        (
            "mcp_config",
            lambda: _check_mcp_config(config, resolved_mcp_config, which),
        ),
        (
            "plugin_and_skill",
            lambda: _check_plugin_and_skill(resolved_plugin_dir, resolved_skill_dir),
        ),
        (
            "state_and_settings",
            lambda: _check_state_and_settings(config),
        ),
        (
            "opencode_binary",
            lambda: _check_opencode_binary(config, detector, version_probe),
        ),
        (
            "runtime_hygiene",
            lambda: _check_runtime_hygiene(config, repo_root, alive_fn),
        ),
        (
            "logs_and_archives",
            lambda: _check_logs_and_archives(config, repo_root),
        ),
    ]
    checks: list[DiagnosticCheck] = []
    for name, fn in specs:
        checks.append(_execute_check(name, fn))
    if not live:
        checks.append(
            DiagnosticCheck(
                name="live_opencode_probe",
                status="skip",
                summary="Live OpenCode probe skipped (enable live mode to run)",
                detail={"live": False},
            )
        )
    else:
        if live_probe is not None:
            live_check = _execute_check(
                "live_opencode_probe",
                lambda: _call_with_supported_kwargs(
                    live_probe,
                    {
                        "config": config,
                        "directory": target_directory,
                        "repo_root": repo_root,
                    },
                ),
            )
        else:
            live_check = _execute_check(
                "live_opencode_probe",
                lambda: _run_default_live_probe(
                    config,
                    target_directory,
                    repo_root,
                    daemon_factory,
                    client_factory,
                ),
            )
        if live_check.name != "live_opencode_probe":
            live_check = DiagnosticCheck(
                name="live_opencode_probe",
                status=live_check.status,
                summary=live_check.summary,
                detail=dict(live_check.detail),
                remediation=live_check.remediation,
            )
        checks.append(live_check)
    checked_at = datetime.now(timezone.utc).isoformat()
    ok = not any(check.status == "fail" for check in checks)
    return DoctorReport(
        checked_at=checked_at,
        ok=ok,
        checks=tuple(checks),
        platform_info=_platform_info(),
    )


def _tail_log_text(path: Path, max_lines: int) -> str:
    limit = max(0, int(max_lines))
    if limit <= 0:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()[-limit:]
    return "\n".join(_sanitize(line) for line in lines)


def _redact_mcp_entry(entry: dict[str, Any]) -> dict[str, Any]:
    try:
        cleaned = json.loads(json.dumps(entry))
    except (TypeError, ValueError):
        cleaned = dict(entry)
    if not isinstance(cleaned, dict):
        cleaned = {}
    env = cleaned.get("env")
    if isinstance(env, dict):
        redacted_env: dict[str, Any] = {}
        for key, value in env.items():
            upper = str(key).upper()
            if any(token in upper for token in _SECRET_ENV_TOKENS):
                redacted_env[key] = "[REDACTED]"
            else:
                redacted_env[key] = value
        cleaned["env"] = redacted_env
    return cleaned


def _bundle_mcp_config_entry(mcp_config_path: Path) -> str:
    path = Path(mcp_config_path)
    payload: dict[str, Any]
    if not path.is_file():
        payload = {
            "mcpServers": {},
            "note": f"MCP config not found: {path}",
        }
    else:
        data, error = _read_json_object(path)
        if error is not None or not isinstance(data, dict):
            payload = {
                "mcpServers": {},
                "note": f"MCP config could not be read: {error or 'not a JSON object'}",
            }
        else:
            servers = data.get("mcpServers")
            entry = (
                servers.get(MCP_SERVER_NAME) if isinstance(servers, dict) else None
            )
            if not isinstance(entry, dict):
                payload = {
                    "mcpServers": {},
                    "note": f"No '{MCP_SERVER_NAME}' entry found in {path}",
                }
            else:
                payload = {
                    "mcpServers": {
                        MCP_SERVER_NAME: _redact_mcp_entry(entry)
                    }
                }
    return _sanitize(json.dumps(payload, indent=2, sort_keys=True))


def _bundle_manifests(config: ServerConfig) -> str:
    items: list[dict[str, Any]] = []
    for _runtime_dir, path, manifest in _collect_manifests(config):
        entry: dict[str, Any] = {"path": str(path)}
        entry.update(manifest.to_dict())
        items.append(entry)
    return _sanitize(json.dumps(items, indent=2, sort_keys=True))


def export_diagnostic_bundle(
    report: DoctorReport,
    config: ServerConfig,
    output_path: Path,
    *,
    mcp_config_path: Path | None = None,
    max_log_lines: int = 500,
) -> Path:
    target = Path(output_path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    resolved_mcp_config = (
        Path(mcp_config_path)
        if mcp_config_path is not None
        else default_mcp_config_path()
    )
    log_dir = Path(config.log_dir)
    settings_path = Path(config.settings_file)
    state_path = Path(config.state_file)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "doctor.json",
            _sanitize(json.dumps(report.to_dict(), indent=2)),
        )
        archive.writestr(
            "server.log.txt",
            _tail_log_text(log_dir / SERVER_LOG_FILENAME, max_log_lines),
        )
        archive.writestr(
            "daemon.log.txt",
            _tail_log_text(log_dir / DAEMON_LOG_FILENAME, max_log_lines),
        )
        for name, path in (
            ("settings.json", settings_path),
            ("state.json", state_path),
        ):
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            archive.writestr(name, _sanitize(raw))
        archive.writestr(
            "mcp_config_entry.json",
            _bundle_mcp_config_entry(resolved_mcp_config),
        )
        archive.writestr("manifests.json", _bundle_manifests(config))
    return target


def read_log_tail(
    config: ServerConfig,
    *,
    source: Literal["server", "daemon", "all"] = "all",
    tail: int = 100,
) -> dict[str, Any]:
    if source not in ("server", "daemon", "all"):
        raise ValueError(
            f"Invalid log source {source!r}; expected 'server', 'daemon', or 'all'."
        )
    if isinstance(tail, bool) or not isinstance(tail, int) or tail < 0:
        raise ValueError("tail must be a non-negative integer.")
    log_dir = Path(config.log_dir)
    mapping = {
        "server": SERVER_LOG_FILENAME,
        "daemon": DAEMON_LOG_FILENAME,
    }
    selected = (
        ["server", "daemon"] if source == "all" else [source]
    )
    logs: dict[str, Any] = {}
    for name in selected:
        path = log_dir / mapping[name]
        exists = path.is_file()
        size_bytes = 0
        lines: list[str] = []
        if exists:
            try:
                size_bytes = path.stat().st_size
            except OSError:
                size_bytes = 0
            if tail > 0:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                lines = [_sanitize(line) for line in text.splitlines()[-tail:]]
        logs[name] = {
            "path": str(path),
            "exists": exists,
            "size_bytes": size_bytes,
            "lines": lines,
        }
    return {
        "log_dir": str(log_dir),
        "source": source,
        "tail": tail,
        "logs": logs,
    }


def format_report_text(report: DoctorReport) -> str:
    lines: list[str] = []
    for check in report.checks:
        lines.append(f"[{check.status.upper()}] {check.name}: {check.summary}")
        if check.status != "pass" and check.remediation:
            remediation_lines = check.remediation.splitlines()
            if remediation_lines:
                lines.append(f"    -> {remediation_lines[0]}")
                for continuation in remediation_lines[1:]:
                    lines.append(
                        f"       {continuation}" if continuation.strip() else ""
                    )
    lines.append("Overall: OK" if report.ok else "Overall: FAIL")
    return "\n".join(lines)


__all__ = [
    "DiagnosticCheck",
    "DoctorReport",
    "LEGACY_MCP_SERVER_NAME",
    "MCP_SERVER_NAME",
    "default_mcp_config_path",
    "default_plugin_dir",
    "default_skill_dir",
    "export_diagnostic_bundle",
    "format_report_text",
    "read_log_tail",
    "run_doctor",
]

